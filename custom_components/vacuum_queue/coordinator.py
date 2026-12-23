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
    CONF_HEAVY_PASSES,
    CONF_MATCH_VALUES,
    CONF_SEGMENT_IDS,
    DEFAULT_HEAVY_PASSES,
    DOCK_TRIP_GRACE_SECONDS,
    LOGGER,
    MAX_HEAVY_PASSES,
    RESEND_DEBOUNCE_SECONDS,
    VACUUM_RETURN_TO_BASE,
)
from .mapping import (
    DerivedMapping,
    async_derive_mapping,
    find_diagnostic_entities,
    find_task_sensor,
)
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


class _LazyState:
    """Format the queue snapshot only when a debug record is emitted."""

    __slots__ = ("_coordinator",)

    def __init__(self, coordinator: VacuumQueueCoordinator) -> None:
        self._coordinator = coordinator

    def __str__(self) -> str:
        coordinator = self._coordinator
        snapshot = coordinator._state.debug_snapshot()
        snapshot["heavy"] = coordinator._heavy_mode
        snapshot["resend_task"] = bool(
            coordinator._resend_task and not coordinator._resend_task.done()
        )
        snapshot["resend_failures"] = coordinator._resend_failures
        snapshot["task_sensor"] = (
            f"{coordinator._task_sensor}={coordinator._task_sensor_state()!r}"
            if coordinator._task_sensor
            else None
        )
        return " ".join(f"{key}={value!r}" for key, value in snapshot.items())


class _LazyRobotReport:
    """Format the vacuum's own report entities only when a record is emitted."""

    __slots__ = ("_coordinator",)

    def __init__(self, coordinator: VacuumQueueCoordinator) -> None:
        self._coordinator = coordinator

    def __str__(self) -> str:
        coordinator = self._coordinator
        hass = coordinator.hass
        parts: list[str] = []
        vacuum = hass.states.get(coordinator.vacuum_entity_id)
        if vacuum is not None:
            parts.append(f"fan_speed={vacuum.attributes.get('fan_speed')!r}")
        for key, entity_id in coordinator._diagnostic_entities.items():
            state = hass.states.get(entity_id)
            if state is None:
                continue
            unit = state.attributes.get("unit_of_measurement")
            value = f"{state.state} {unit}" if unit else state.state
            parts.append(f"{key}={value!r}")
        return " ".join(parts) or "no report entities"


def _segment_id(value: Any, area_id: str) -> int:
    """Return a Roborock room ID as an int.

    Current integrations report segment IDs as ``mapFlag_roomId`` (for example
    ``0_3``); ``app_segment_clean`` takes only the room ID and rejects both the
    prefixed string and map flags.  Plain numeric IDs keep working.
    """
    text = str(value).strip()
    room_id = text.rpartition("_")[2]
    if not room_id.isdigit():
        raise HomeAssistantError(f"Invalid segment ID {text!r} for {area_id}")
    return int(room_id)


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
        self._task_sensor: str | None = None
        self._diagnostic_entities: dict[str, str] = {}
        self._task_sensor_unsub: Callable[[], None] | None = None
        self._dock_timer: asyncio.Task[None] | None = None
        self._batch_task_seen = False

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
        self._apply_pass_plan()
        LOGGER.debug(
            "[%s] Restored store: switches_on=%s heavy_mode=%r last_cleaned=%s "
            "-> selected=%s",
            self.vacuum_entity_id,
            selected,
            data.get("heavy_mode"),
            dict(last_cleaned),
            sorted(self._state.selected_areas),
        )

        self._rebuild_derived()
        self._refresh_task_sensor()
        LOGGER.debug(
            "[%s] Rooms: %s; configured tracker values %s",
            self.vacuum_entity_id,
            {
                area_id: {
                    "segment_ids": room.get(CONF_SEGMENT_IDS),
                    "heavy_passes_raw": room.get(CONF_HEAVY_PASSES),
                    "heavy_passes": self.room_heavy_passes(area_id),
                }
                for area_id, room in self._rooms_by_area.items()
            },
            self._match_to_area,
        )
        tracker_state = self.hass.states.get(self.tracker_entity_id)
        self._apply_tracker_state(
            tracker_state.state if tracker_state else None,
            completed_at=time.time(),
        )
        vacuum_state = self.hass.states.get(self.vacuum_entity_id)
        if vacuum_state:
            self._state.initialize_activity(vacuum_state.state)
        LOGGER.debug(
            "[%s] Initialized: tracker %s=%r vacuum=%r; %s",
            self.vacuum_entity_id,
            self.tracker_entity_id,
            tracker_state.state if tracker_state else None,
            vacuum_state.state if vacuum_state else None,
            self._dbg,
        )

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
        LOGGER.debug("[%s] Unloading; %s", self.vacuum_entity_id, self._dbg)
        self._unloading = True
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        if self._task_sensor_unsub:
            self._task_sensor_unsub()
            self._task_sensor_unsub = None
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
    def _dbg(self) -> _LazyState:
        """Lazy state snapshot for ``LOGGER.debug(..., self._dbg)``."""
        return _LazyState(self)

    @property
    def _robot(self) -> _LazyRobotReport:
        """Lazy robot report (fan speed, status, time, area, mop settings)."""
        return _LazyRobotReport(self)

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
    def debug_attributes(self) -> dict[str, object]:
        """Queue internals exposed on the Skip button for troubleshooting."""
        return {
            "queued_areas": self._state.remaining_areas(preserve_in_flight=True),
            "issued_areas": list(self._state.issued_areas),
            "next_pass_areas": sorted(self._state.repeat_pending_areas),
            "vacuum_activity": self._state.activity,
            "resend_pending": self._state.resend_pending,
            "heavy_mode": self._heavy_mode,
            "dock_trip": self._state.is_dock_trip,
            "task_sensor": self._task_sensor,
        }

    @property
    def is_dock_trip(self) -> bool:
        """Whether the vacuum is at the dock mid-run (mop wash, recharge)."""
        return self._state.is_dock_trip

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

    def _apply_pass_plan(self) -> bool:
        """Give each room its heavy pass count in heavy mode, otherwise 1."""
        return self._state.set_pass_plan(
            {
                area_id: self.room_heavy_passes(area_id) if self._heavy_mode else 1
                for area_id in self._rooms_by_area
            }
        )

    def room_heavy_passes(self, area_id: str) -> int:
        """Return the configured heavy pass count of a room."""
        room = self._rooms_by_area.get(area_id, {})
        passes = room.get(CONF_HEAVY_PASSES)
        try:
            passes = int(passes)
        except (TypeError, ValueError):
            passes = DEFAULT_HEAVY_PASSES
        if passes < 1:
            return DEFAULT_HEAVY_PASSES
        # Older entries may store more passes than the firmware accepts.
        return min(passes, MAX_HEAVY_PASSES)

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
        LOGGER.debug("[%s] Start requested; %s", self.vacuum_entity_id, self._dbg)
        if self._unloading:
            return
        async with self._operation_lock:
            if self._unloading:
                return
            if self._state.is_return_requested:
                LOGGER.debug(
                    "[%s] Start ignored: a return home is pending until the "
                    "vacuum reports a home or other stopped activity",
                    self.vacuum_entity_id,
                )
                return
            fresh_after_dock = (
                self._state.is_dock_trip and self._task_in_progress() is not True
            )
            if fresh_after_dock:
                LOGGER.debug(
                    "[%s] Start during a dock trip whose task is not known to "
                    "be running: starting a fresh run",
                    self.vacuum_entity_id,
                )
                self._cancel_dock_timer()
            elif self._state.is_active:
                # A repeated Start never interrupts a tracked in-flight room.
                # With no assignment it can retry a failed replacement or a
                # return-to-base request that has no rooms left.
                if self._state.selected_areas and self._state.in_flight_area:
                    LOGGER.debug(
                        "[%s] Start ignored: run already active with %r in "
                        "flight",
                        self.vacuum_entity_id,
                        self._state.in_flight_area,
                    )
                    return
            await self._async_cancel_resend()
            if self._state.is_active and not fresh_after_dock:
                request = self._state.prepare_dispatch("start_retry")
            else:
                request = self._state.start()
            if not request.areas and not self._state.is_active:
                LOGGER.debug(
                    "[%s] Start did nothing: no rooms are armed",
                    self.vacuum_entity_id,
                )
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
        LOGGER.debug("[%s] Skip requested; %s", self.vacuum_entity_id, self._dbg)
        if self._unloading:
            return
        if self._state.skip_candidate is None:
            LOGGER.debug(
                "[%s] Skip ignored: %s",
                self.vacuum_entity_id,
                self._state.skip_blocked_reason(),
            )
            return
        async with self._operation_lock:
            if self._unloading:
                return
            target = self._state.skip_candidate
            if target is None:
                LOGGER.debug(
                    "[%s] Skip ignored after waiting for the queue lock: %s",
                    self.vacuum_entity_id,
                    self._state.skip_blocked_reason(),
                )
                return
            LOGGER.debug(
                "[%s] Skipping %r: pausing the vacuum first",
                self.vacuum_entity_id,
                target,
            )
            await self._pause()
            await self._async_cancel_resend()
            if self._state.skip_candidate != target:
                # Movement won the race while pause was in flight.  Restart
                # from the new current room instead of skipping the wrong one.
                LOGGER.debug(
                    "[%s] Skip target changed from %r to %r while pausing; "
                    "restarting from the current room instead; %s",
                    self.vacuum_entity_id,
                    target,
                    self._state.skip_candidate,
                    self._dbg,
                )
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
        LOGGER.debug(
            "[%s] Return home requested; %s", self.vacuum_entity_id, self._dbg
        )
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
        LOGGER.debug(
            "[%s] Heavy mode %s requested (currently %s)",
            self.vacuum_entity_id,
            "on" if enabled else "off",
            "on" if self._heavy_mode else "off",
        )
        if self._unloading or enabled == self._heavy_mode:
            return
        async with self._operation_lock:
            if self._unloading:
                return
            self._heavy_mode = enabled
            self._schedule_save()
            # Passes are separate commands, so the running command stays
            # valid; only the number of rounds still to come changes.
            self._apply_pass_plan()
            LOGGER.debug(
                "[%s] Heavy mode %s; pass plan updated%s; %s",
                self.vacuum_entity_id,
                "on" if enabled else "off",
                "" if self._state.is_active else " for the next Start",
                self._dbg,
            )
            self._notify()

    @_tracked_action
    async def handle_room_switch(self, area_id: str, is_on: bool) -> None:
        """Apply room intent and schedule a safe replacement when needed."""
        LOGGER.debug(
            "[%s] Room switch %r -> %s; %s",
            self.vacuum_entity_id,
            area_id,
            "on" if is_on else "off",
            self._dbg,
        )
        if self._unloading or area_id not in self._rooms_by_area:
            if area_id not in self._rooms_by_area:
                LOGGER.debug(
                    "[%s] Ignoring switch for unconfigured area %r",
                    self.vacuum_entity_id,
                    area_id,
                )
            return
        async with self._operation_lock:
            if self._unloading:
                return
            request: DispatchRequest | None = None
            target = self._state.skip_candidate
            if not is_on and target == area_id:
                LOGGER.debug(
                    "[%s] Turning off the current room %r acts as Skip",
                    self.vacuum_entity_id,
                    area_id,
                )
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
            elif changed and self._state.is_active and self._state.resend_pending:
                LOGGER.debug(
                    "[%s] Room change queued; the replacement command waits "
                    "for the tracker to report the next room boundary",
                    self.vacuum_entity_id,
                )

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
                LOGGER.debug(
                    "[%s] Queue exhausted; returning home", self.vacuum_entity_id
                )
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
        old_state = event.data.get("old_state")
        old_observed = self._state.observed_area
        change = self._apply_tracker_state(
            new_state.state if new_state else None,
            completed_at=time.time(),
        )
        LOGGER.debug(
            "[%s] Tracker %r -> %r (mapped %r -> %r) completed=%r "
            "resend_ready=%s exhausted=%s; %s",
            self.vacuum_entity_id,
            old_state.state if old_state else None,
            new_state.state if new_state else None,
            change.old_area,
            change.new_area,
            change.completed_area,
            change.resend_ready,
            change.run_exhausted,
            self._dbg,
        )
        if (
            new_state is not None
            and change.new_area is None
            and normalize_tracker_state(new_state.state) is not None
        ):
            LOGGER.debug(
                "[%s] Tracker value %r is not mapped to any room (known values: "
                "%s)",
                self.vacuum_entity_id,
                new_state.state,
                sorted({*self._match_to_area, *self._derived.value_to_area}),
            )
        if old_observed != self._state.observed_area:
            self._notify()
        if self._state.is_active and (
            change.completed_area is not None
            or (
                change.new_area is not None
                and change.new_area in self._state.issued_areas
            )
        ):
            self._batch_task_seen = True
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
        selected_before = sorted(self._state.selected_areas)
        dock_trip_before = self._state.is_dock_trip
        arrived_home = self._state.update_activity(activity)
        if activity != old_activity:
            LOGGER.debug(
                "[%s] Vacuum activity %r -> %r; home flush=%s; robot: %s",
                self.vacuum_entity_id,
                old_activity,
                activity,
                arrived_home,
                self._robot,
            )
        if arrived_home and selected_before:
            LOGGER.debug(
                "[%s] Cleared armed rooms %s because the vacuum went %r -> %r",
                self.vacuum_entity_id,
                selected_before,
                old_activity,
                activity,
            )
        if arrived_home:
            self._cancel_dock_timer()
            self._cancel_resend()
            self._resend_failures = 0
            self._batch_task_seen = False
            self._schedule_save()
            self._notify()
            return
        if self._state.is_dock_trip and not dock_trip_before:
            self._dock_trip_started()
            return
        if dock_trip_before and not self._state.is_dock_trip:
            self._cancel_dock_timer()
            self._notify()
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
        self._refresh_task_sensor()
        tracker_state = self.hass.states.get(self.tracker_entity_id)
        area_id = self._area_for_tracker_state(
            tracker_state.state if tracker_state else None
        )
        LOGGER.debug(
            "[%s] Vacuum registry entry updated; re-derived mapping %s, "
            "segments %s; tracker now maps to %r",
            self.vacuum_entity_id,
            self._derived.value_to_area,
            self._derived.area_to_segments,
            area_id,
        )
        if self._state.remap(area_id):
            self._notify()
            if area_id is None:
                self._cancel_resend()
            elif self._state.resend_pending and self._is_cleaning():
                self._schedule_resend(self._state.safe_boundary_id)

    def _refresh_task_sensor(self) -> None:
        """Find and follow the vacuum's task-in-progress sensor."""
        try:
            diagnostics = find_diagnostic_entities(self.hass, self.vacuum_entity_id)
        except Exception:  # Registry quirks must never block setup.
            LOGGER.debug("Report entity lookup failed", exc_info=True)
            diagnostics = {}
        if diagnostics != self._diagnostic_entities:
            self._diagnostic_entities = diagnostics
            LOGGER.debug(
                "[%s] Logging robot report entities %s",
                self.vacuum_entity_id,
                diagnostics,
            )
        try:
            sensor = find_task_sensor(self.hass, self.vacuum_entity_id)
        except Exception:  # Registry quirks must never block setup.
            LOGGER.debug("Task sensor lookup failed", exc_info=True)
            sensor = None
        if sensor == self._task_sensor and (
            sensor is None or self._task_sensor_unsub is not None
        ):
            return
        if self._task_sensor_unsub:
            self._task_sensor_unsub()
            self._task_sensor_unsub = None
        self._task_sensor = sensor
        if sensor is None:
            LOGGER.debug(
                "[%s] No task sensor (Roborock 'Cleaning' binary sensor) found; "
                "a dock trip ends the run after %ss at the dock",
                self.vacuum_entity_id,
                DOCK_TRIP_GRACE_SECONDS,
            )
            return
        LOGGER.debug(
            "[%s] Following task sensor %s (currently %r) for dock trips",
            self.vacuum_entity_id,
            sensor,
            self._task_sensor_state(),
        )
        self._task_sensor_unsub = event_helper.async_track_state_change_event(
            self.hass, [sensor], self._async_task_sensor_changed
        )

    def _task_sensor_state(self) -> str | None:
        if self._task_sensor is None:
            return None
        state = self.hass.states.get(self._task_sensor)
        return state.state if state else None

    def _task_in_progress(self) -> bool | None:
        """True/False from the task sensor, None when unknown or absent."""
        state = self._task_sensor_state()
        if state == "on":
            return True
        if state == "off":
            return False
        return None

    def _dock_trip_started(self) -> None:
        in_progress = self._task_in_progress()
        if in_progress is False:
            if self._state.has_next_batch and self._batch_task_seen:
                self._schedule_next_batch(
                    f"task sensor {self._task_sensor} is off"
                )
            else:
                self._finish_dock_trip(
                    f"task sensor {self._task_sensor} is off"
                )
            return
        if in_progress is None:
            if self._state.has_next_batch and not self._state.issued_areas:
                self._schedule_next_batch("batch completed before return")
                return
            LOGGER.debug(
                "[%s] Dock trip: task state unknown, ending the run if the "
                "vacuum is still at the dock in %ss",
                self.vacuum_entity_id,
                DOCK_TRIP_GRACE_SECONDS,
            )
            self._schedule_dock_timer()
        else:
            self._batch_task_seen = True
            LOGGER.debug(
                "[%s] Dock trip: %s reports the task still running; keeping "
                "the queue until it turns off",
                self.vacuum_entity_id,
                self._task_sensor,
            )
        self._notify()

    def _schedule_next_batch(self, reason: str) -> None:
        """Advance to the next heavy-mode pass batch without blocking events."""
        if self._unloading or not self._state.has_next_batch:
            return
        self._cancel_dock_timer()
        self._cancel_resend()
        LOGGER.debug(
            "[%s] Scheduling next heavy-mode pass round (%s); %s",
            self.vacuum_entity_id,
            reason,
            self._dbg,
        )
        task = asyncio.create_task(
            self._async_advance_batch(reason),
            name=f"vacuum_queue_next_batch_{self.entry_id}",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _async_advance_batch(self, reason: str) -> None:
        try:
            async with self._operation_lock:
                # Multiple sensor events can queue work for the same dock trip.
                # The first advancement consumes it while holding this lock.
                if self._unloading or not self._state.is_dock_trip:
                    return
                if not self._state.has_next_batch:
                    self._finish_dock_trip(reason)
                    return
                await self._async_cancel_resend()
                self._cancel_dock_timer()
                request = self._state.complete_issued_batch(
                    completed_at=time.time()
                )
                if request is None:
                    return
                LOGGER.debug(
                    "[%s] Advancing to next heavy-mode pass round (%s): %s; robot: %s; %s",
                    self.vacuum_entity_id,
                    reason,
                    list(request.areas),
                    self._robot,
                    self._dbg,
                )
                await self._execute_dispatch(request)
                self._schedule_save()
                self._notify()
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Failed to dispatch the next heavy-mode pass round")

    def _finish_dock_trip(self, reason: str) -> None:
        if not self._state.finish_dock_trip(task_seen=self._batch_task_seen):
            return
        LOGGER.debug(
            "[%s] Dock trip ended the run (%s); robot: %s; %s",
            self.vacuum_entity_id,
            reason,
            self._robot,
            self._dbg,
        )
        self._cancel_dock_timer()
        self._cancel_resend()
        self._resend_failures = 0
        self._batch_task_seen = False
        self._schedule_save()
        self._notify()

    def _schedule_dock_timer(self) -> None:
        if self._unloading or (self._dock_timer and not self._dock_timer.done()):
            return
        task = asyncio.create_task(
            self._async_dock_timer(),
            name=f"vacuum_queue_dock_trip_{self.entry_id}",
        )
        self._dock_timer = task
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _cancel_dock_timer(self) -> None:
        task, self._dock_timer = self._dock_timer, None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _async_dock_timer(self) -> None:
        await asyncio.sleep(DOCK_TRIP_GRACE_SECONDS)
        async with self._operation_lock:
            if (
                self._unloading
                or not self._state.is_dock_trip
                or self._state.activity not in HOME_ACTIVITIES
            ):
                return
            if self._task_in_progress() is True:
                LOGGER.debug(
                    "[%s] Dock trip grace expired but %s says the task is "
                    "running; keeping the queue",
                    self.vacuum_entity_id,
                    self._task_sensor,
                )
                return
            reason = f"still at the dock after {DOCK_TRIP_GRACE_SECONDS}s"
            if self._state.has_next_batch and self._batch_task_seen:
                self._schedule_next_batch(reason)
            else:
                self._finish_dock_trip(reason)

    @callback
    def _async_task_sensor_changed(self, event: Event) -> None:
        if self._unloading:
            return
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        LOGGER.debug(
            "[%s] Task sensor %s %r -> %r (dock trip=%s); robot: %s",
            self.vacuum_entity_id,
            self._task_sensor,
            old_state.state if old_state else None,
            new_state.state if new_state else None,
            self._state.is_dock_trip,
            self._robot,
        )
        in_progress = self._task_in_progress()
        if in_progress is True and self._state.is_active:
            self._batch_task_seen = True
        if not self._state.is_dock_trip:
            return
        if in_progress is False:
            if self._state.has_next_batch and self._batch_task_seen:
                self._schedule_next_batch(
                    f"task sensor {self._task_sensor} turned off"
                )
            else:
                self._finish_dock_trip(
                    f"task sensor {self._task_sensor} turned off"
                )
        elif in_progress is True:
            self._cancel_dock_timer()
        else:
            self._schedule_dock_timer()

    def _apply_tracker_state(
        self, state: str | None, *, completed_at: float
    ) -> TrackerChange:
        area_id = self._area_for_tracker_state(state)
        return self._state.observe(area_id, completed_at=completed_at)

    def _rebuild_derived(self) -> None:
        self._derived = async_derive_mapping(self.hass, self.vacuum_entity_id)
        LOGGER.debug(
            "[%s] Derived mapping: tracker values %s, segments %s",
            self.vacuum_entity_id,
            self._derived.value_to_area,
            self._derived.area_to_segments,
        )

    def _area_for_tracker_state(self, state: str | None) -> str | None:
        key = normalize_tracker_state(state)
        if key is None:
            return None
        return self._match_to_area.get(key) or self._derived.value_to_area.get(key)

    async def _async_request_return(self) -> None:
        """Issue return-to-base and commit the local run transition on success."""
        LOGGER.debug(
            "[%s] Calling vacuum.%s", self.vacuum_entity_id, VACUUM_RETURN_TO_BASE
        )
        await self.hass.services.async_call(
            "vacuum",
            VACUUM_RETURN_TO_BASE,
            {"entity_id": self.vacuum_entity_id},
            blocking=True,
        )
        self._state.request_return()
        self._batch_task_seen = False
        # Some vacuums do not emit a state change when asked to return while
        # already docked/returning.  Do not leave stale armed rooms forever.
        if self._state.activity in HOME_ACTIVITIES:
            self._state.arrive_home()
        self._schedule_save()
        self._notify()

    async def _execute_dispatch(self, request: DispatchRequest) -> None:
        LOGGER.debug(
            "[%s] Dispatch %s (generation %s): %s; %s",
            self.vacuum_entity_id,
            request.reason,
            request.generation,
            list(request.areas) or "no rooms left -> return home",
            self._dbg,
        )
        if not request.areas:
            if not self._state.is_active:
                return
            try:
                await self._async_request_return()
            except Exception as err:
                LOGGER.debug(
                    "[%s] Return-to-base failed (%s); will retry",
                    self.vacuum_entity_id,
                    err,
                )
                self._state.mark_retry_required()
                self._schedule_failed_retry()
                raise
            return
        observed_before_dispatch = self._state.observed_area
        try:
            dispatched = await self._clean_areas(list(request.areas))
        except Exception as err:
            LOGGER.debug(
                "[%s] Dispatch %s failed: %s: %s",
                self.vacuum_entity_id,
                request.reason,
                type(err).__name__,
                err,
            )
            self._state.dispatch_failed(request)
            if self._resend_task is not asyncio.current_task():
                self._schedule_failed_retry()
            raise
        batch_split = len(dispatched) < len(request.areas)
        self._state.dispatch_succeeded(
            request, issued_areas=dispatched, batch_split=batch_split
        )
        self._batch_task_seen = (
            self._task_in_progress() is True
            or self._state.observed_area in dispatched
        )
        if (
            observed_before_dispatch in dispatched
            and self._state.observed_area is not None
            and self._state.observed_area != observed_before_dispatch
        ):
            acknowledged = self._state.acknowledge_dispatch_movement(
                observed_before_dispatch,
                self._state.observed_area,
                completed_at=time.time(),
            )
            LOGGER.debug(
                "[%s] Tracker moved %r -> %r during the service call; "
                "completed %r",
                self.vacuum_entity_id,
                observed_before_dispatch,
                self._state.observed_area,
                acknowledged,
            )
        LOGGER.debug(
            "[%s] Dispatch %s accepted; robot: %s; %s",
            self.vacuum_entity_id,
            request.reason,
            self._robot,
            self._dbg,
        )
        self._resend_failures = 0
        if self._state.is_active and not self._state.selected_areas:
            try:
                await self._async_request_return()
            except Exception:
                self._state.mark_retry_required()
                self._schedule_failed_retry()
                raise

    async def _clean_areas(self, areas: list[str]) -> tuple[str, ...]:
        # Heavy mode runs each pass as its own command (see QueueState), so
        # every command is a single pass and the native service is the fast
        # path in both modes.
        LOGGER.debug(
            "[%s] Calling vacuum.clean_area cleaning_area_id=%s (heavy mode %s)",
            self.vacuum_entity_id,
            areas,
            "on" if self._heavy_mode else "off",
        )
        try:
            await self.hass.services.async_call(
                "vacuum",
                "clean_area",
                {"entity_id": self.vacuum_entity_id, "cleaning_area_id": areas},
                blocking=True,
            )
            return tuple(areas)
        except HomeAssistantError as err:
            LOGGER.warning("clean_area failed for %s: %s", areas, err)

        segments_by_area: dict[str, list[int]] = {}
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
                or isinstance(segment, (bool, dict, list, tuple, set))
                for segment in candidates
            ):
                raise HomeAssistantError(
                    f"Invalid fallback segment IDs for {area_id}"
                )
            segments_by_area[area_id] = list(
                dict.fromkeys(
                    _segment_id(segment, area_id)
                    for segment in candidates
                    if str(segment).strip()
                )
            )
            LOGGER.debug(
                "[%s] Segments for %r: configured %s + derived %s -> %s",
                self.vacuum_entity_id,
                area_id,
                configured_segments,
                self._derived.area_to_segments.get(area_id, []),
                segments_by_area[area_id],
            )

        missing = [
            area_id for area_id, segments in segments_by_area.items() if not segments
        ]
        if missing:
            raise HomeAssistantError(
                "vacuum.clean_area failed and fallback segments are missing for "
                + ", ".join(missing)
            )
        # Some Roborock setups ignore ``repeat`` (seen on a Qrevo Curv), so
        # passes are never folded into it.
        params = [
            {
                "segments": list(
                    dict.fromkeys(
                        seg for area_id in areas for seg in segments_by_area[area_id]
                    )
                ),
                "repeat": 1,
            }
        ]
        LOGGER.debug(
            "[%s] Calling vacuum.send_command app_segment_clean params=%s",
            self.vacuum_entity_id,
            params,
        )
        await self.hass.services.async_call(
            "vacuum",
            "send_command",
            {
                "entity_id": self.vacuum_entity_id,
                "command": "app_segment_clean",
                "params": params,
            },
            blocking=True,
        )
        return tuple(areas)

    async def _pause(self) -> None:
        LOGGER.debug("[%s] Calling vacuum.pause", self.vacuum_entity_id)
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
            LOGGER.debug(
                "[%s] Not scheduling a replacement: no confirmed room boundary",
                self.vacuum_entity_id,
            )
            return
        LOGGER.debug(
            "[%s] Scheduling %s in %ss (boundary %s)",
            self.vacuum_entity_id,
            "retry" if retry else "replacement",
            delay,
            boundary_id,
        )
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
            else:
                LOGGER.warning(
                    "Giving up on the Vacuum Queue command for %s after %s "
                    "failed attempts; press Start to retry",
                    self.vacuum_entity_id,
                    self._resend_failures - 1,
                )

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
                if self._unloading:
                    return
                if not (self._state.is_active and self._state.resend_pending):
                    LOGGER.debug(
                        "[%s] Delayed %s dropped: nothing pending; %s",
                        self.vacuum_entity_id,
                        "retry" if retry else "replacement",
                        self._dbg,
                    )
                    return
                if self._state.activity in HOME_ACTIVITIES and (
                    not retry or self._state.is_dock_trip
                ):
                    LOGGER.debug(
                        "[%s] Delayed %s dropped: vacuum is %r",
                        self.vacuum_entity_id,
                        "retry" if retry else "replacement",
                        self._state.activity,
                    )
                    return
                if not retry:
                    if (
                        boundary_id is None
                        or self._state.safe_boundary_id != boundary_id
                        or not self._is_cleaning()
                    ):
                        LOGGER.debug(
                            "[%s] Replacement dropped: boundary %s is now %s, "
                            "activity %r",
                            self.vacuum_entity_id,
                            boundary_id,
                            self._state.safe_boundary_id,
                            self._state.activity,
                        )
                        return
                    await self._pause()
                    if (
                        self._state.safe_boundary_id != boundary_id
                        or self._state.observed_area is None
                    ):
                        LOGGER.debug(
                            "[%s] Replacement dropped after pause: boundary "
                            "%s is now %s, observed %r",
                            self.vacuum_entity_id,
                            boundary_id,
                            self._state.safe_boundary_id,
                            self._state.observed_area,
                        )
                        return
                if self._unloading or self._state.activity in {
                    "error",
                    "unavailable",
                }:
                    LOGGER.debug(
                        "[%s] Delayed %s dropped: vacuum is %r",
                        self.vacuum_entity_id,
                        "retry" if retry else "replacement",
                        self._state.activity,
                    )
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
        LOGGER.debug(
            "[%s] Saving switches_on=%s heavy_mode=%s",
            self.vacuum_entity_id,
            sorted(self._state.selected_areas),
            self._heavy_mode,
        )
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
