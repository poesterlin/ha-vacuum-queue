"""Home Assistant adapter for the pure vacuum queue state machine."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable, Iterable, Mapping
from functools import wraps
from typing import Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry
from homeassistant.helpers import event as event_helper

from .const import (
    CONF_AREA_ID,
    CONF_HEAVY_FAN_SPEED,
    CONF_HEAVY_PASSES,
    CONF_MATCH_VALUES,
    CONF_SEGMENT_IDS,
    DEFAULT_HEAVY_PASSES,
    LOGGER,
    MAX_HEAVY_PASSES,
    RESEND_DEBOUNCE_SECONDS,
    VACUUM_RETURN_TO_BASE,
)
from .mapping import DerivedMapping, async_derive_mapping
from .queue_logic import (
    HOME_ACTIVITIES,
    DispatchRequest,
    QueueState,
    TrackerChange,
    normalize_activity,
    normalize_tracker_state,
)
from .store import VacuumQueueStore

Listener = Callable[[], None]


def _fan_speed_value(value: str) -> str | int:
    """Return a raw fan speed, as an int for numeric values.

    Roborock-style payloads take a numeric speed, while other firmwares take a
    name.  Accepting both keeps the per-room field vendor-neutral.
    """
    return int(value) if value.isdigit() else value


def _tracked_action(method):
    """Retain an action task so config-entry unload can cancel it."""

    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        task = asyncio.current_task()
        self._action_tasks.add(task)
        try:
            return await method(self, *args, **kwargs)
        finally:
            self._action_tasks.discard(task)

    return wrapped


class VacuumQueueCoordinator:
    """Translate Home Assistant events into pure queue transitions."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        vacuum_entity_id: str,
        tracker_entity_id: str,
        rooms: Iterable[dict[str, Any]],
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.vacuum_entity_id = vacuum_entity_id
        self.tracker_entity_id = tracker_entity_id
        self.rooms = tuple(dict(room) for room in rooms)
        self._rooms_by_area = {
            room[CONF_AREA_ID]: room
            for room in self.rooms
            if isinstance(room.get(CONF_AREA_ID), str) and room[CONF_AREA_ID]
        }
        self._match_to_area: dict[str, str] = {}
        for room in self.rooms:
            area_id = room.get(CONF_AREA_ID)
            if not isinstance(area_id, str) or not area_id:
                continue
            for value in room.get(CONF_MATCH_VALUES) or ():
                if not isinstance(value, str):
                    continue
                key = value.strip().casefold()
                if key:
                    # Ambiguous duplicates resolve deterministically to the
                    # first configured room, matching derived mapping behavior.
                    self._match_to_area.setdefault(key, area_id)

        self._state = QueueState(self._rooms_by_area)
        self._store = VacuumQueueStore(hass, entry_id)
        self._derived = DerivedMapping()
        self._heavy_mode = False
        self._listeners: set[Listener] = set()
        self._unsubscribers: list[Callable[[], None]] = []
        self._operation_lock = asyncio.Lock()
        self._unloading = False
        self._action_tasks: set[asyncio.Task[Any]] = set()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._save_tasks: set[asyncio.Task[None]] = set()
        self._save_lock = asyncio.Lock()
        self._save_generation = 0
        self._resend_task: asyncio.Task[None] | None = None
        self._resend_boundary_id: int | None = None
        self._resend_failures = 0

    async def async_initialize(self) -> None:
        """Restore persisted queue state and begin observing HA state."""
        data = await self._store.async_load()
        if not isinstance(data, dict):
            LOGGER.warning("Ignoring malformed Vacuum Queue store data")
            data = {}

        selected = data.get("switches_on", [])
        if not isinstance(selected, (list, tuple, set)):
            LOGGER.warning("Ignoring malformed persisted room selection")
            selected = []
        last_cleaned = data.get("last_cleaned", {})
        if not isinstance(last_cleaned, Mapping):
            LOGGER.warning("Ignoring malformed persisted cleaning history")
            last_cleaned = {}
        self._state.restore(selected, last_cleaned)
        self._heavy_mode = data.get("heavy_mode") is True

        self._rebuild_derived()
        tracker_state = self.hass.states.get(self.tracker_entity_id)
        self._apply_tracker_state(
            tracker_state.state if tracker_state else None,
            completed_at=time.time(),
        )
        vacuum_state = self.hass.states.get(self.vacuum_entity_id)
        if vacuum_state:
            self._state.initialize_activity(vacuum_state.state)

        self._unsubscribers.extend(
            (
                event_helper.async_track_state_change_event(
                    self.hass,
                    [self.tracker_entity_id],
                    self._async_tracker_changed,
                ),
                event_helper.async_track_state_change_event(
                    self.hass,
                    [self.vacuum_entity_id],
                    self._async_vacuum_changed,
                ),
                event_helper.async_track_entity_registry_updated_event(
                    self.hass,
                    [self.vacuum_entity_id],
                    self._async_registry_updated,
                ),
                self.hass.bus.async_listen(
                    area_registry.EVENT_AREA_REGISTRY_UPDATED,
                    self._async_area_registry_changed,
                ),
            )
        )

    async def async_unload(self) -> None:
        """Stop listeners, drain work, and finish the last persistence write."""
        if self._unloading:
            return
        self._unloading = True
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        await self._async_cancel_resend()
        current_task = asyncio.current_task()
        pending_tasks = self._action_tasks | self._background_tasks
        action_tasks = tuple(
            task for task in pending_tasks if task is not current_task
        )
        for task in action_tasks:
            task.cancel()
        if action_tasks:
            await asyncio.gather(*action_tasks, return_exceptions=True)
        async with self._operation_lock:
            save_tasks = tuple(self._save_tasks)
            if save_tasks:
                await asyncio.gather(*save_tasks, return_exceptions=True)
            await self._async_save_now()

    @property
    def room_ids(self) -> tuple[str, ...]:
        """Return configured areas in configuration order."""
        return self._state.room_ids

    @property
    def is_active(self) -> bool:
        """Whether the coordinator owns an active cleaning run."""
        return self._state.is_active

    @property
    def current_area(self) -> str | None:
        """Return the actionable assignment, falling back to tracker location."""
        if self._state.is_active and self._state.in_flight_area:
            return self._state.in_flight_area
        return self._state.observed_area

    @property
    def is_return_pending(self) -> bool:
        """Whether a successful return request is awaiting a home state."""
        return self._state.is_return_requested

    @property
    def observed_area(self) -> str | None:
        """Return the latest mapped tracker location without queue semantics."""
        return self._state.observed_area

    @property
    def assigned_area(self) -> str | None:
        """Return the room the coordinator believes it dispatched."""
        return self._state.in_flight_area

    @property
    def can_skip(self) -> bool:
        """Whether Skip has a known coordinator assignment to remove."""
        return self._state.skip_candidate is not None

    def room_name(self, area_id: str) -> str:
        """Return a configured room name, falling back to the area ID."""
        room = self._rooms_by_area.get(area_id, {})
        return str(room.get("name") or area_id)

    def room_icon(self, area_id: str) -> str | None:
        """Return the configured HA area icon for a room."""
        area = area_registry.async_get(self.hass).async_get_area(area_id)
        return area.icon if area else None

    @property
    def heavy_mode(self) -> bool:
        """Whether selected rooms currently use their heavy profiles."""
        return self._heavy_mode

    def room_heavy_profile(self, area_id: str) -> tuple[int, str | None]:
        """Return the configured heavy pass count and raw fan speed of a room."""
        room = self._rooms_by_area.get(area_id, {})
        passes = room.get(CONF_HEAVY_PASSES)
        try:
            passes = int(passes)
        except (TypeError, ValueError):
            passes = DEFAULT_HEAVY_PASSES
        if not 1 <= passes <= MAX_HEAVY_PASSES:
            passes = DEFAULT_HEAVY_PASSES
        fan_speed = room.get(CONF_HEAVY_FAN_SPEED)
        if not isinstance(fan_speed, str) or not fan_speed.strip():
            return passes, None
        return passes, fan_speed.strip()

    @callback
    def _async_area_registry_changed(self, event: Event) -> None:
        """Refresh room entities when their area is updated."""
        if self._unloading:
            return
        area_id = event.data.get("area_id")
        if area_id is None or area_id in self._rooms_by_area:
            self._notify()

    def is_room_on(self, area_id: str) -> bool:
        """Return the switch state for one configured room."""
        return area_id in self._state.selected_areas

    @callback
    def async_add_listener(self, listener: Listener) -> Callable[[], None]:
        """Subscribe an entity to queue state changes."""
        self._listeners.add(listener)

        def remove() -> None:
            self._listeners.discard(listener)

        return remove

    @_tracked_action
    async def async_start(self) -> None:
        """Start a fresh run, prioritizing the vacuum's current room."""
        if self._unloading:
            return
        async with self._operation_lock:
            if self._unloading or self._state.is_return_requested:
                return
            if self._state.is_active:
                # A repeated Start never interrupts a tracked in-flight room.
                # With no assignment it can retry a failed replacement or a
                # return-to-base request that has no rooms left.
                if self._state.selected_areas and self._state.in_flight_area:
                    return
            await self._async_cancel_resend()
            if self._state.is_active:
                request = self._state.prepare_dispatch("start_retry")
            else:
                request = self._state.start()
            if not request.areas and not self._state.is_active:
                self._schedule_save()
                self._notify()
                return
            try:
                await self._execute_dispatch(request)
            finally:
                self._schedule_save()
                self._notify()

    @_tracked_action
    async def async_skip(self) -> None:
        """Skip the dispatched current room and continue with the queue."""
        if self._unloading or self._state.skip_candidate is None:
            return
        async with self._operation_lock:
            if self._unloading:
                return
            target = self._state.skip_candidate
            if target is None:
                return
            await self._pause()
            await self._async_cancel_resend()
            if self._state.skip_candidate != target:
                # Movement won the race while pause was in flight.  Restart
                # from the new current room instead of skipping the wrong one.
                if self._state.is_active:
                    try:
                        await self._execute_dispatch(self._state.start())
                    finally:
                        self._schedule_save()
                        self._notify()
                return
            request = self._state.skip(target, completed_at=time.time())
            if request is None:
                return
            try:
                await self._execute_dispatch(request)
            finally:
                self._schedule_save()
                self._notify()

    @_tracked_action
    async def async_return_home(self) -> None:
        """Request that the vacuum returns home and stop queue mutations."""
        if self._unloading:
            return
        async with self._operation_lock:
            if not self._unloading:
                await self._async_request_return()
                await self._async_cancel_resend()

    @_tracked_action
    async def async_set_heavy_mode(self, enabled: bool) -> None:
        """Run every selected room with its heavy or normal profile."""
        enabled = bool(enabled)
        if self._unloading or enabled == self._heavy_mode:
            return
        async with self._operation_lock:
            if self._unloading:
                return
            self._heavy_mode = enabled
            self._schedule_save()
            if self._state.mark_command_changed():
                # The room list is unchanged, so the queue state machine
                # cannot detect this edit; replace the running command once
                # the debounce window closes.
                self._schedule_resend(
                    retry=True, delay=RESEND_DEBOUNCE_SECONDS
                )
            self._notify()

    @_tracked_action
    async def handle_room_switch(self, area_id: str, is_on: bool) -> None:
        """Apply room intent and schedule a safe replacement when needed."""
        if self._unloading or area_id not in self._rooms_by_area:
            return
        async with self._operation_lock:
            if self._unloading:
                return
            request: DispatchRequest | None = None
            target = self._state.skip_candidate
            if not is_on and target == area_id:
                await self._pause()
                await self._async_cancel_resend()
                if self._state.skip_candidate == target:
                    request = self._state.skip(target, completed_at=time.time())
                    changed = True
                elif self._state.is_active:
                    request = self._state.start()
                    changed = True
                else:
                    changed = False
            else:
                changed = self._state.set_room(area_id, is_on)

            if changed:
                self._schedule_save()
                self._notify()

            if request is not None:
                try:
                    await self._execute_dispatch(request)
                finally:
                    self._schedule_save()
                    self._notify()
                return

            if (
                changed
                and self._state.is_active
                and self._state.resend_pending
                and self._state.safe_boundary_id is not None
            ):
                self._schedule_resend(self._state.safe_boundary_id)

    def _schedule_exhausted_return(self) -> None:
        """Finish an exhausted run without blocking a tracker callback."""
        if self._unloading or not self._state.is_active:
            return
        task = asyncio.create_task(
            self._async_finish_exhausted_run(),
            name=f"vacuum_queue_finish_{self.entry_id}",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _async_finish_exhausted_run(self) -> None:
        try:
            async with self._operation_lock:
                if (
                    self._unloading
                    or not self._state.is_active
                    or self._state.selected_areas
                ):
                    return
                await self._execute_dispatch(
                    self._state.prepare_dispatch("queue_complete")
                )
                self._schedule_save()
                self._notify()
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Failed to return home after queue exhaustion")

    async def _async_tracker_changed(self, event: Event) -> None:
        """Apply a tracker state change and complete only assigned rooms."""
        if self._unloading:
            return
        new_state = event.data.get("new_state")
        old_observed = self._state.observed_area
        change = self._apply_tracker_state(
            new_state.state if new_state else None,
            completed_at=time.time(),
        )
        if old_observed != self._state.observed_area:
            self._notify()
        if change.completed_area is not None:
            self._schedule_save()
        if self._state.observed_area is None:
            # A failed return-to-base call uses the same retry machinery but
            # must survive tracker telemetry loss; room replacement must not.
            if not (
                self._state.is_active
                and self._state.resend_pending
                and not self._state.selected_areas
                and self._state.in_flight_area is None
            ):
                await self._async_cancel_resend()
        elif change.resend_ready and self._is_cleaning():
            self._schedule_resend(change_resend_boundary=True)
        if change.run_exhausted and self._state.is_active:
            await self._async_cancel_resend()
            self._schedule_exhausted_return()

    async def _async_vacuum_changed(self, event: Event) -> None:
        """Handle activity transitions, including the home flush policy."""
        if self._unloading:
            return
        new_state = event.data.get("new_state")
        activity = normalize_activity(new_state.state if new_state else None)
        old_activity = self._state.activity
        arrived_home = self._state.update_activity(activity)
        if arrived_home:
            self._cancel_resend()
            self._resend_failures = 0
            self._schedule_save()
            self._notify()
            return
        if (
            activity != old_activity
            and activity == "cleaning"
            and self._state.is_active
            and self._state.resend_pending
            and (
                self._state.in_flight_area is None
                or self._state.safe_boundary_id is not None
            )
        ):
            self._schedule_resend(self._state.safe_boundary_id)

    @callback
    def _async_registry_updated(self, event: Event) -> None:
        """Re-derive mapping without treating remapping as tracker movement."""
        if self._unloading:
            return
        self._rebuild_derived()
        tracker_state = self.hass.states.get(self.tracker_entity_id)
        area_id = self._area_for_tracker_state(
            tracker_state.state if tracker_state else None
        )
        if self._state.remap(area_id):
            self._notify()
            if area_id is None:
                self._cancel_resend()
            elif self._state.resend_pending and self._is_cleaning():
                self._schedule_resend(self._state.safe_boundary_id)

    def _apply_tracker_state(
        self, state: str | None, *, completed_at: float
    ) -> TrackerChange:
        area_id = self._area_for_tracker_state(state)
        return self._state.observe(area_id, completed_at=completed_at)

    def _rebuild_derived(self) -> None:
        self._derived = async_derive_mapping(self.hass, self.vacuum_entity_id)

    def _area_for_tracker_state(self, state: str | None) -> str | None:
        key = normalize_tracker_state(state)
        if key is None:
            return None
        return self._match_to_area.get(key) or self._derived.value_to_area.get(key)

    async def _async_request_return(self) -> None:
        """Issue return-to-base and commit the local run transition on success."""
        await self.hass.services.async_call(
            "vacuum",
            VACUUM_RETURN_TO_BASE,
            {"entity_id": self.vacuum_entity_id},
            blocking=True,
        )
        self._state.request_return()
        # Some vacuums do not emit a state change when asked to return while
        # already docked/returning.  Do not leave stale armed rooms forever.
        if self._state.activity in HOME_ACTIVITIES:
            self._state.arrive_home()
        self._schedule_save()
        self._notify()

    async def _execute_dispatch(self, request: DispatchRequest) -> None:
        if not request.areas:
            if not self._state.is_active:
                return
            try:
                await self._async_request_return()
            except Exception:
                self._state.mark_retry_required()
                self._schedule_failed_retry()
                raise
            return
        observed_before_dispatch = self._state.observed_area
        try:
            await self._clean_areas(list(request.areas))
        except Exception:
            self._state.dispatch_failed(request)
            if self._resend_task is not asyncio.current_task():
                self._schedule_failed_retry()
            raise
        self._state.dispatch_succeeded(request)
        if (
            observed_before_dispatch in request.areas
            and self._state.observed_area is not None
            and self._state.observed_area != observed_before_dispatch
        ):
            self._state.acknowledge_dispatch_movement(
                observed_before_dispatch,
                self._state.observed_area,
                completed_at=time.time(),
            )
        self._resend_failures = 0
        if self._state.is_active and not self._state.selected_areas:
            try:
                await self._async_request_return()
            except Exception:
                self._state.mark_retry_required()
                self._schedule_failed_retry()
                raise

    async def _clean_areas(self, areas: list[str]) -> None:
        # ``vacuum.clean_area`` cannot express per-room passes or suction, so
        # heavy mode always uses the segment command.  Normal mode keeps the
        # native service as its fast path.
        if not self._heavy_mode:
            try:
                await self.hass.services.async_call(
                    "vacuum",
                    "clean_area",
                    {"entity_id": self.vacuum_entity_id, "cleaning_area_id": areas},
                    blocking=True,
                )
                return
            except HomeAssistantError as err:
                LOGGER.warning("clean_area failed for %s: %s", areas, err)

        segments_by_area: dict[str, list[str]] = {}
        for area_id in areas:
            room = self._rooms_by_area[area_id]
            configured_segments = room.get(CONF_SEGMENT_IDS)
            if configured_segments is None:
                configured_segments = []
            if isinstance(configured_segments, (str, bytes)) or not isinstance(
                configured_segments, (list, tuple, set)
            ):
                raise HomeAssistantError(
                    f"Invalid fallback segment IDs for {area_id}"
                )
            candidates = [
                *configured_segments,
                *self._derived.area_to_segments.get(area_id, []),
            ]
            if any(
                segment is None
                or isinstance(segment, (dict, list, tuple, set))
                for segment in candidates
            ):
                raise HomeAssistantError(
                    f"Invalid fallback segment IDs for {area_id}"
                )
            segments_by_area[area_id] = list(
                dict.fromkeys(
                    str(segment).strip()
                    for segment in candidates
                    if str(segment).strip()
                )
            )

        missing = [
            area_id for area_id, segments in segments_by_area.items() if not segments
        ]
        if missing:
            raise HomeAssistantError(
                "vacuum.clean_area failed and fallback segments are missing for "
                + ", ".join(missing)
                + (" (required in heavy mode)" if self._heavy_mode else "")
            )
        await self.hass.services.async_call(
            "vacuum",
            "send_command",
            {
                "entity_id": self.vacuum_entity_id,
                "command": "app_segment_clean",
                "params": self._segment_clean_params(areas, segments_by_area),
            },
            blocking=True,
        )

    def _segment_clean_params(
        self, areas: list[str], segments_by_area: Mapping[str, list[str]]
    ) -> list[dict[str, Any]]:
        """Build app_segment_clean entries grouped by consecutive profile.

        Normal mode produces exactly one entry, as before.  Heavy mode splits
        the rooms into runs of equal pass count and suction, so each room keeps
        its own profile while the command stays ordered.
        """
        params: list[dict[str, Any]] = []
        profile: tuple[int, str | None] | None = None
        for area_id in areas:
            passes, fan_speed = (
                self.room_heavy_profile(area_id) if self._heavy_mode else (1, None)
            )
            if profile != (passes, fan_speed):
                entry: dict[str, Any] = {"segments": [], "repeat": passes}
                if fan_speed is not None:
                    entry["fan_speed"] = _fan_speed_value(fan_speed)
                params.append(entry)
                profile = (passes, fan_speed)
            params[-1]["segments"].extend(segments_by_area[area_id])
        for entry in params:
            entry["segments"] = list(dict.fromkeys(entry["segments"]))
        return params

    async def _pause(self) -> None:
        await self.hass.services.async_call(
            "vacuum", "pause", {"entity_id": self.vacuum_entity_id}, blocking=True
        )

    def _is_cleaning(self) -> bool:
        return self._state.activity == "cleaning"

    def _cancel_resend(self) -> asyncio.Task[None] | None:
        task = self._resend_task
        self._resend_task = None
        self._resend_boundary_id = None
        if (
            task
            and not task.done()
            and task is not asyncio.current_task()
        ):
            task.cancel()
        return task

    async def _async_cancel_resend(self) -> None:
        task = self._cancel_resend()
        if task and task is not asyncio.current_task():
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _schedule_resend(
        self,
        boundary_id: int | None = None,
        *,
        change_resend_boundary: bool = False,
        retry: bool = False,
        delay: float = RESEND_DEBOUNCE_SECONDS,
    ) -> None:
        if self._unloading:
            return
        if change_resend_boundary:
            boundary_id = self._state.safe_boundary_id
        if not retry and boundary_id is None:
            return
        self._cancel_resend()
        self._resend_boundary_id = boundary_id
        self._resend_task = asyncio.create_task(
            self._async_delayed_resend(
                boundary_id, retry=retry, delay=delay
            ),
            name=f"vacuum_queue_resend_{self.entry_id}",
        )

    def _schedule_failed_retry(self) -> None:
        """Retry a failed paused replacement or exhausted-queue return."""
        if (
            not self._unloading
            and self._state.is_active
            and self._state.resend_pending
        ):
            delay = min(
                30.0,
                RESEND_DEBOUNCE_SECONDS * (2**self._resend_failures),
            )
            self._resend_failures += 1
            if self._resend_failures <= 3:
                self._schedule_resend(retry=True, delay=delay)

    async def _async_delayed_resend(
        self,
        boundary_id: int | None,
        *,
        retry: bool,
        delay: float,
    ) -> None:
        try:
            await asyncio.sleep(delay)
            async with self._operation_lock:
                if self._unloading or not (
                    self._state.is_active and self._state.resend_pending
                ):
                    return
                if self._state.activity in HOME_ACTIVITIES:
                    return
                if not retry:
                    if (
                        boundary_id is None
                        or self._state.safe_boundary_id != boundary_id
                        or not self._is_cleaning()
                    ):
                        return
                    await self._pause()
                    if (
                        self._state.safe_boundary_id != boundary_id
                        or self._state.observed_area is None
                    ):
                        return
                if self._unloading or self._state.activity in {
                    "error",
                    "unavailable",
                }:
                    return
                request = self._state.prepare_dispatch("retry" if retry else "resend")
                await self._execute_dispatch(request)
                self._resend_failures = 0
                self._schedule_save()
                self._notify()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Keep queue intent and retry a bounded number of times.  The
            # replacement request includes the in-flight room, so retrying is
            # safer than leaving the vacuum paused with only the old tail.
            LOGGER.exception("Failed to resend the Vacuum Queue command")
            if self._resend_task is asyncio.current_task():
                self._schedule_failed_retry()

    def _schedule_save(self) -> None:
        if self._unloading:
            return
        self._save_generation += 1
        task = asyncio.create_task(
            self._async_delayed_save(self._save_generation),
            name=f"vacuum_queue_save_{self.entry_id}",
        )
        self._save_tasks.add(task)
        task.add_done_callback(self._save_tasks.discard)

    async def _async_delayed_save(self, generation: int) -> None:
        try:
            await asyncio.sleep(0.2)
            async with self._save_lock:
                if generation != self._save_generation:
                    return
                await self._async_save_now()
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Failed to save Vacuum Queue state")

    async def _async_save_now(self) -> None:
        await self._store.async_save(
            self._state.last_cleaned,
            sorted(self._state.selected_areas),
            self._heavy_mode,
        )

    def _notify(self) -> None:
        if self._unloading:
            return
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception:
                LOGGER.exception("Vacuum Queue listener failed")
