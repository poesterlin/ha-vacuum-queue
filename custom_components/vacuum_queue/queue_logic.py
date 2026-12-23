"""Pure queue state and transition logic.

This module deliberately has no Home Assistant imports.  Home Assistant state
changes are translated by the coordinator into the small methods below, making
the scheduling and completion rules deterministic and unit-testable.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Iterable, Mapping

# Vacuum activities that mean the current run is over.  These are transition
# states: receiving the same activity again must not repeat a queue flush.
HOME_ACTIVITIES = frozenset(
    {"returning", "returning_to_dock", "docked", "charging"}
)

_TRACKER_EMPTY_STATES = frozenset({"unknown", "unavailable"})

# Activities that only mean "no telemetry", never a real transition.
_UNKNOWN_ACTIVITIES = frozenset({None, "unknown", "unavailable"})

# Stdlib logging only, so this module stays importable without Home Assistant.
# Under HA the name is ``custom_components.vacuum_queue.queue_logic``, which the
# integration's "Enable debug logging" toggle covers.
_LOGGER = logging.getLogger(__name__)


def normalize_activity(value: str | None) -> str | None:
    """Normalize a vacuum activity for comparisons."""
    if value is None:
        return None
    normalized = value.strip().casefold()
    return normalized or None


def normalize_tracker_state(value: str | None) -> str | None:
    """Normalize a tracker value, reserving HA's empty states."""
    if value is None:
        return None
    normalized = value.strip().casefold()
    if not normalized or normalized in _TRACKER_EMPTY_STATES:
        return None
    return normalized


@dataclass(frozen=True, slots=True)
class DispatchRequest:
    """An immutable command plan produced by :class:`QueueState`."""

    areas: tuple[str, ...]
    revision: int
    generation: int
    reason: str


@dataclass(frozen=True, slots=True)
class TrackerChange:
    """Result of applying a tracker observation."""

    old_area: str | None
    new_area: str | None
    completed_area: str | None = None
    resend_ready: bool = False
    run_exhausted: bool = False


class QueueState:
    """Own queue selection, dispatch assignments, and run transitions.

    The tracker location and the location actually assigned by this queue are
    deliberately separate.  A room is completed only when the tracker leaves
    the room that was included in the most recent successful dispatch.
    """

    def __init__(
        self,
        room_ids: Iterable[str],
        *,
        selected: Iterable[str] = (),
        last_cleaned: Mapping[str, float] | None = None,
        observed_area: str | None = None,
        activity: str | None = None,
    ) -> None:
        self.room_ids = tuple(dict.fromkeys(room_ids))
        self._configured = frozenset(self.room_ids)
        self._selected: set[str] = set()
        self._last_cleaned: dict[str, float] = {}
        self._completed: set[str] = set()
        self._observed_area: str | None = None
        self._mapped_area: str | None = None
        self._in_flight_area: str | None = None
        self._issued_areas: tuple[str, ...] = ()
        self._run_active = False
        self._return_requested = False
        self._dock_trip = False
        self._task_dispatched = False
        self._batch_split = False
        # Heavy mode: planned passes per room, passes finished in this run,
        # and rooms that finished a pass but still owe another one.  Those
        # stay armed but wait for the vacuum to end its task before the
        # next pass round is dispatched (``app_segment_clean``'s ``repeat``
        # is ignored by some Roborock setups, so passes are separate runs).
        self._pass_plan: dict[str, int] = {}
        self._passes_done: dict[str, int] = {}
        self._repeat_pending: set[str] = set()
        self._resend_pending = False
        self._safe_boundary_id: int | None = None
        self._dispatch_generation = 0
        self._activity = normalize_activity(activity)
        self._revision = 0

        self.restore(selected, last_cleaned or {})
        self.observe(observed_area)

    def restore(
        self,
        selected: Iterable[str],
        last_cleaned: Mapping[str, float],
    ) -> None:
        """Restore persisted intent and ordering data, ignoring bad values."""
        if selected is None or isinstance(selected, (str, bytes)):
            selected = ()
        self._selected = {
            area_id
            for area_id in selected
            if isinstance(area_id, str) and area_id in self._configured
        }
        if not isinstance(last_cleaned, Mapping):
            last_cleaned = {}
        restored: dict[str, float] = {}
        for area_id, value in last_cleaned.items():
            if area_id not in self._configured:
                continue
            try:
                timestamp = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(timestamp):
                restored[area_id] = timestamp
        self._last_cleaned = restored

    @property
    def selected_areas(self) -> frozenset[str]:
        """Return rooms currently armed by the user."""
        return frozenset(self._selected)

    @property
    def completed_areas(self) -> frozenset[str]:
        """Return rooms completed naturally in the current run."""
        return frozenset(self._completed)

    @property
    def last_cleaned(self) -> dict[str, float]:
        """Return a copy of the least-recently-cleaned data."""
        return dict(self._last_cleaned)

    @property
    def observed_area(self) -> str | None:
        """Return the latest mapped tracker location."""
        return self._observed_area

    @property
    def in_flight_area(self) -> str | None:
        """Return the dispatched room currently believed to be in progress."""
        return self._in_flight_area

    @property
    def issued_areas(self) -> tuple[str, ...]:
        """Return rooms in the current effective device command."""
        return self._issued_areas

    @property
    def activity(self) -> str | None:
        """Return the normalized vacuum activity."""
        return self._activity

    @property
    def is_active(self) -> bool:
        """Whether the coordinator owns an active run."""
        return self._run_active

    @property
    def is_return_requested(self) -> bool:
        """Whether Home Assistant was explicitly asked to return to base."""
        return self._return_requested

    @property
    def is_dock_trip(self) -> bool:
        """Whether an active run is at the dock without having been sent home.

        Mop-washing, bin-emptying and recharge breaks report ``returning`` and
        ``docked`` like a finished run.  They keep the run and its rooms; the
        coordinator ends it with :meth:`finish_dock_trip` once the vacuum shows
        the task is over.
        """
        return self._dock_trip

    @property
    def is_batch_split(self) -> bool:
        """Whether the active dispatch only sent a leading heavy-pass batch."""
        return self._batch_split

    @property
    def repeat_pending_areas(self) -> frozenset[str]:
        """Rooms waiting for their next heavy-mode pass round."""
        return frozenset(self._repeat_pending)

    @property
    def has_next_batch(self) -> bool:
        """Whether armed rooms wait for the current vacuum task to finish.

        Rooms may owe another pass, have been added after dispatch, or
        be waiting behind a split batch.
        """
        if not self._run_active:
            return False
        if self._repeat_pending:
            return True
        if any(
            area_id in self._selected
            and area_id not in self._completed
            and self._passes_done.get(area_id, 0) + 1 < self._passes_for(area_id)
            for area_id in self._issued_areas
        ):
            # The room being cleaned now owes a pass after this one.
            return True
        # The tracker can exhaust the issued list before the task ends.
        # A newly prepared command still awaiting acceptance is not a task.
        return self._task_dispatched and bool(
            self._selected.difference(self._issued_areas)
        )

    def set_pass_plan(self, plan: Mapping[str, int]) -> bool:
        """Set the passes each room runs; returns whether rooms completed.

        Lowering the plan mid-run (heavy mode off) completes rooms that were
        only waiting for a pass they no longer need.
        """
        self._pass_plan = {
            area_id: max(1, int(passes))
            for area_id, passes in plan.items()
            if area_id in self._configured
        }
        done = [
            area_id
            for area_id in self._repeat_pending
            if self._passes_done.get(area_id, 0) >= self._passes_for(area_id)
        ]
        for area_id in done:
            self._repeat_pending.discard(area_id)
            self._completed.add(area_id)
            self._selected.discard(area_id)
        if done:
            _LOGGER.debug(
                "Pass plan lowered: %s need no further pass", sorted(done)
            )
            self._revision += 1
        return bool(done)

    @property
    def safe_boundary_id(self) -> int | None:
        """Return the latest confirmed room-boundary token, if any."""
        return self._safe_boundary_id

    @property
    def resend_pending(self) -> bool:
        """Whether a queue edit still needs a replacement command."""
        return self._resend_pending

    @property
    def revision(self) -> int:
        """Return the queue mutation revision used to reject stale commands."""
        return self._revision

    @property
    def skip_candidate(self) -> str | None:
        """Return the selected room an explicit skip would remove."""
        if not self._run_active:
            return None
        if self._in_flight_area in self._selected:
            return self._in_flight_area
        if self._observed_area in self._selected:
            return self._observed_area
        return None

    def skip_blocked_reason(self) -> str | None:
        """Explain why :attr:`skip_candidate` is ``None`` (for logs)."""
        if self.skip_candidate is not None:
            return None
        if not self._run_active:
            return "no active run (press Start first, or the run already ended)"
        if self._in_flight_area is None and self._observed_area is None:
            return "no dispatched room and the tracker reports no mapped room"
        return (
            f"neither the dispatched room {self._in_flight_area!r} nor the "
            f"observed room {self._observed_area!r} is still selected "
            f"(selected={sorted(self._selected)})"
        )

    def debug_snapshot(self) -> dict[str, object]:
        """Return the full internal state, for debug logging only."""
        return {
            "active": self._run_active,
            "return_requested": self._return_requested,
            "dock_trip": self._dock_trip,
            "batch_split": self._batch_split,
            "passes": {
                area_id: f"{self._passes_done.get(area_id, 0)}/"
                f"{self._passes_for(area_id)}"
                for area_id in sorted(self._selected | self._completed)
            },
            "repeat_pending": sorted(self._repeat_pending),
            "activity": self._activity,
            "observed": self._observed_area,
            "mapped": self._mapped_area,
            "in_flight": self._in_flight_area,
            "selected": sorted(self._selected),
            "completed": sorted(self._completed),
            "issued": list(self._issued_areas),
            "remaining": self.remaining_areas(preserve_in_flight=True),
            "skip_candidate": self.skip_candidate,
            "resend_pending": self._resend_pending,
            "boundary": self._safe_boundary_id,
            "revision": self._revision,
            "generation": self._dispatch_generation,
        }

    def remaining_areas(self, *, preserve_in_flight: bool = False) -> list[str]:
        """Return selected, incomplete rooms in queue order.

        A selected, mapped current room is always first.  If telemetry is
        unavailable, an already-dispatched in-flight room is the safest anchor.
        Replacement commands retain that room in the request rather than
        silently dropping it.
        """
        remaining = self._selected - self._completed - self._repeat_pending

        if not remaining:
            return []

        ordered = sorted(
            remaining,
            key=lambda area_id: (
                self._last_cleaned.get(area_id, float("-inf")),
                self._room_order(area_id),
            ),
        )
        anchor = self._in_flight_area if preserve_in_flight else None
        if anchor not in remaining:
            anchor = self._observed_area
        if anchor in remaining:
            ordered.remove(anchor)
            ordered.insert(0, anchor)
        return ordered

    def start(self) -> DispatchRequest:
        """Start a fresh run and produce its first dispatch plan."""
        self._revision += 1
        self._completed.clear()
        self._issued_areas = ()
        self._in_flight_area = None
        # A new run starts from the currently observed location, not from a
        # predecessor retained across a previous run or telemetry gap.
        self._mapped_area = self._observed_area
        self._return_requested = False
        self._dock_trip = False
        self._task_dispatched = False
        self._batch_split = False
        self._passes_done.clear()
        self._repeat_pending.clear()
        self._resend_pending = False
        self._safe_boundary_id = None
        self._dispatch_generation += 1
        self._run_active = bool(self._selected)
        areas = tuple(self.remaining_areas()) if self._run_active else ()
        return DispatchRequest(
            areas, self._revision, self._dispatch_generation, "start"
        )

    def prepare_dispatch(self, reason: str = "resend") -> DispatchRequest:
        """Plan a replacement without claiming that it was dispatched."""
        areas = (
            tuple(self.remaining_areas(preserve_in_flight=True))
            if self._run_active
            else ()
        )
        self._dispatch_generation += 1
        return DispatchRequest(
            areas, self._revision, self._dispatch_generation, reason
        )

    def dispatch_succeeded(
        self,
        request: DispatchRequest,
        *,
        issued_areas: Iterable[str] | None = None,
        batch_split: bool = False,
    ) -> None:
        """Record a successfully accepted native or fallback command."""
        if (
            request.generation != self._dispatch_generation
            or not self._run_active
            or not request.areas
        ):
            _LOGGER.debug(
                "Not recording accepted %s command %s: generation %s (current "
                "%s), run active=%s; a newer plan or run end superseded it",
                request.reason,
                list(request.areas),
                request.generation,
                self._dispatch_generation,
                self._run_active,
            )
            return

        self._issued_areas = (
            tuple(issued_areas)
            if issued_areas is not None
            else tuple(request.areas)
        )
        self._task_dispatched = True
        self._batch_split = bool(batch_split)
        self._dock_trip = False

        self._in_flight_area = self._next_issued_area()

        self._safe_boundary_id = None
        # A queue mutation can occur while the blocking service call is in
        # flight.  Re-derive pending state from the command that actually
        # reached the device, even if intent changed back to the old plan.
        self._resend_pending = not self._replacement_is_current()

    def dispatch_failed(self, request: DispatchRequest) -> None:
        """Recover state after a failed command without claiming a dispatch."""
        if request.generation != self._dispatch_generation:
            _LOGGER.debug(
                "Ignoring failure of superseded %s command (generation %s, "
                "current %s)",
                request.reason,
                request.generation,
                self._dispatch_generation,
            )
            return
        self._safe_boundary_id = None
        if request.reason == "start":
            _LOGGER.debug("Start command failed; the run is not active")
            self._run_active = False
            self._return_requested = False
            self._task_dispatched = False
            self._batch_split = False
            self._issued_areas = ()
            self._in_flight_area = None
            self._resend_pending = False
        elif self._run_active:
            self._resend_pending = bool(self._selected)

    def set_room(self, area_id: str, is_on: bool) -> bool:
        """Apply a switch change, returning whether persisted state changed."""
        if area_id not in self._configured:
            return False

        if is_on:
            changed = area_id not in self._selected or area_id in self._completed
            if not changed:
                return False
            self._selected.add(area_id)
            if area_id in self._completed:
                # Re-armed after it finished: clean it from scratch.
                self._passes_done.pop(area_id, None)
            self._completed.discard(area_id)
            if self._run_active:
                self._resend_pending = not self._replacement_is_current()
            self._revision += 1
            return True

        if self.skip_candidate == area_id:
            _LOGGER.debug("Refusing to deselect in-flight room %r", area_id)
            raise RuntimeError("the in-flight room must be skipped explicitly")

        changed = area_id in self._selected
        if not changed:
            return False
        self._selected.remove(area_id)
        self._completed.discard(area_id)
        self._repeat_pending.discard(area_id)
        self._passes_done.pop(area_id, None)
        # Keep queued areas in the effective command until a replacement is
        # accepted.  This lets add/remove toggles coalesce and makes pending
        # state reflect the command the device actually received.
        if self._run_active:
            self._resend_pending = not self._replacement_is_current()
        self._revision += 1
        return True

    def skip(
        self,
        area_id: str | None = None,
        *,
        completed_at: float | None = None,
    ) -> DispatchRequest | None:
        """Explicitly remove one known assignment and plan its replacement."""
        target = area_id or self.skip_candidate
        if target is None or target != self.skip_candidate:
            _LOGGER.debug(
                "Skip of %r rejected: skip candidate is %r (%s)",
                target,
                self.skip_candidate,
                self.skip_blocked_reason() or "a different room is current",
            )
            return None

        self._selected.discard(target)
        self._completed.discard(target)
        self._repeat_pending.discard(target)
        self._passes_done.pop(target, None)
        self._last_cleaned[target] = (
            completed_at if completed_at is not None else time.time()
        )
        self._issued_areas = tuple(
            issued for issued in self._issued_areas if issued != target
        )
        if self._in_flight_area == target:
            self._in_flight_area = None
        self._resend_pending = True
        self._safe_boundary_id = None
        self._revision += 1
        # Skipping the last room ends this pass, not the whole run.
        if self._repeat_pending and not self.remaining_areas():
            return self.complete_issued_batch(completed_at=completed_at)
        return self.prepare_dispatch("skip")

    def observe(
        self, area_id: str | None, *, completed_at: float | None = None
    ) -> TrackerChange:
        """Apply a mapped tracker location and complete only assigned work."""
        new_area = area_id if area_id in self._configured else None
        old_mapped_area = self._mapped_area
        self._observed_area = new_area
        if new_area is None:
            # Keep the last mapped location internally.  This lets A ->
            # unavailable/unknown -> B complete A when telemetry recovers, but
            # an unknown report is not itself a safe replacement boundary.
            self._safe_boundary_id = None
            return TrackerChange(old_mapped_area, None)

        if self._run_active and self._dock_trip:
            # The way to and from the dock crosses rooms that were not
            # cleaned (or not finished); none of it is queue progress.
            _LOGGER.debug(
                "Tracker reports %r during a dock trip; not treated as progress",
                new_area,
            )
            return TrackerChange(old_mapped_area, new_area)

        self._mapped_area = new_area
        completed_area: str | None = None
        if not self._run_active:
            return TrackerChange(old_mapped_area, new_area)

        assigned_area = self._in_flight_area
        previous_assigned_area = assigned_area
        left_assigned_area = bool(
            assigned_area
            and assigned_area == old_mapped_area
            and old_mapped_area != new_area
        )
        if left_assigned_area and assigned_area is not None:
            completed_area = self._complete_room(
                assigned_area,
                completed_at=(
                    completed_at if completed_at is not None else time.time()
                ),
            )
            _LOGGER.debug(
                "Tracker %r -> %r left assigned room %r: %s",
                old_mapped_area,
                new_area,
                assigned_area,
                "completed"
                if completed_area
                else "not completed (no longer selected or not in flight)",
            )
        elif assigned_area is None and old_mapped_area != new_area:
            _LOGGER.debug(
                "Tracker %r -> %r with no dispatched room; nothing completes",
                old_mapped_area,
                new_area,
            )

        if completed_area is not None:
            # Advance along the dispatched order so driving through a queued
            # hallway on the way to an earlier room does not latch onto the
            # hallway and complete it upon leaving.
            self._in_flight_area = self._next_issued_area()
        elif (
            self._in_flight_area is None
            and new_area in self._issued_areas
            and new_area in self._selected
        ):
            self._in_flight_area = new_area

        assignment_changed = self._in_flight_area != previous_assigned_area
        if completed_area is not None:
            self._safe_boundary_id = (
                0 if self._safe_boundary_id is None else self._safe_boundary_id + 1
            )
        if completed_area is not None or assignment_changed:
            self._resend_pending = not self._replacement_is_current()

        return TrackerChange(
            old_mapped_area,
            new_area,
            completed_area,
            self._resend_pending
            and self._safe_boundary_id is not None
            and (completed_area is not None or assignment_changed),
            self._run_active
            and not self._selected
            and self._in_flight_area is None,
        )

    def acknowledge_dispatch_movement(
        self, area_id: str, new_area: str | None, *, completed_at: float
    ) -> str | None:
        """Complete a room that moved while its dispatch call was awaiting.

        State events can be delivered before a blocking ``clean_area`` call
        returns.  At that moment the command is not recorded yet, so normal
        completion cannot authorize the move.  Once the service call succeeds,
        the coordinator uses this narrow reconciliation path.
        """
        if (
            not self._run_active
            or area_id not in self._selected
            or area_id in self._completed
            or new_area not in self._configured
            or new_area not in self._issued_areas
            or new_area not in self._selected
            or new_area is None
            or area_id == new_area
        ):
            return None
        self._finish_pass(area_id)
        self._issued_areas = tuple(
            issued for issued in self._issued_areas if issued != area_id
        )
        self._in_flight_area = self._next_issued_area()
        self._last_cleaned[area_id] = completed_at
        self._safe_boundary_id = (
            0 if self._safe_boundary_id is None else self._safe_boundary_id + 1
        )
        self._revision += 1
        self._resend_pending = not self._replacement_is_current()
        return area_id

    def remap(self, area_id: str | None) -> bool:
        """Remap the same tracker report without inventing room movement."""
        new_area = area_id if area_id in self._configured else None
        if new_area == self._observed_area:
            return False
        self._observed_area = new_area
        self._mapped_area = new_area
        if new_area is None:
            self._safe_boundary_id = None
        if self._run_active:
            # A mapping edit is not physical movement; retain the old
            # assignment until a raw tracker transition proves advancement.
            self._resend_pending = not self._replacement_is_current()
        return True

    def initialize_activity(self, activity: str | None) -> None:
        """Set the activity snapshot without treating startup as a transition."""
        self._activity = normalize_activity(activity)

    def update_activity(self, activity: str | None) -> bool:
        """Apply a vacuum activity and return whether a home flush occurred."""
        new_activity = normalize_activity(activity)
        old_activity = self._activity
        self._activity = new_activity
        if new_activity == old_activity:
            return False
        if new_activity not in HOME_ACTIVITIES:
            # A return that ends in idle/paused/error (or is overridden by a
            # manual start) never reaches home; don't block Start forever.
            # Telemetry loss is not evidence that the return was abandoned.
            if new_activity not in _UNKNOWN_ACTIVITIES:
                self._return_requested = False
                if self._dock_trip:
                    self._end_dock_trip(resumed=new_activity == "cleaning")
            return False
        if self._run_active and not self._return_requested:
            # Not sent home by the queue: a mid-run trip to wash the mop,
            # empty the bin or recharge.  The vacuum resumes its own command.
            if not self._dock_trip:
                _LOGGER.debug(
                    "Activity %r -> %r during an active run without a return "
                    "request: dock trip, keeping rooms %s",
                    old_activity,
                    new_activity,
                    sorted(self._selected),
                )
                self._dock_trip = True
                self._safe_boundary_id = None
            return False
        if (
            not self._run_active
            and not self._return_requested
            and old_activity in _UNKNOWN_ACTIVITIES
        ):
            # Telemetry recovering (HA restart, vacuum reconnect) to a home
            # activity is not an arrival; keep the armed rooms.
            _LOGGER.debug(
                "Activity %r -> %r is telemetry recovery, not an arrival; "
                "keeping armed rooms %s",
                old_activity,
                new_activity,
                sorted(self._selected),
            )
            return False
        self.arrive_home()
        return True

    def complete_issued_batch(
        self, *, completed_at: float | None = None
    ) -> DispatchRequest | None:
        """Finish the vacuum's task and plan the next pass round or batch.

        Rooms still issued when the task ends finished their pass.  Rooms that
        owe another pass are armed again for the next round.
        """
        if not self.has_next_batch:
            return None
        timestamp = completed_at if completed_at is not None else time.time()
        for area_id in tuple(self._issued_areas):
            if (
                area_id in self._selected
                and area_id not in self._completed
                and area_id not in self._repeat_pending
            ):
                self._finish_pass(area_id)
                self._last_cleaned[area_id] = timestamp
        if self._repeat_pending:
            _LOGGER.debug(
                "Next pass round for %s (passes %s)",
                sorted(self._repeat_pending),
                {a: self._passes_done.get(a, 0) for a in sorted(self._repeat_pending)},
            )
        self._repeat_pending.clear()
        self._issued_areas = ()
        self._in_flight_area = None
        self._dock_trip = False
        self._task_dispatched = False
        self._batch_split = False
        self._safe_boundary_id = None
        self._resend_pending = True
        self._revision += 1
        return self.prepare_dispatch("next_batch")

    def finish_dock_trip(self, *, task_seen: bool = False) -> bool:
        """End a run whose dock trip turned out to be the end of the task."""
        if not self._dock_trip:
            return False
        # Returning can precede the last tracker transition. Only credit
        # the current assignment, and never an aborted start.
        if task_seen and self._in_flight_area is not None:
            self._complete_room(self._in_flight_area, completed_at=time.time())
        self.arrive_home()
        return True

    def _end_dock_trip(self, *, resumed: bool) -> None:
        self._dock_trip = False
        # Re-anchor completion: only a tracker report of the in-flight room
        # is trusted as the starting point after the trip.
        if self._observed_area is not None and (
            self._observed_area == self._in_flight_area
        ):
            self._mapped_area = self._observed_area
        else:
            self._mapped_area = None
        _LOGGER.debug(
            "Dock trip over (%s, activity %r); re-anchored at %r",
            "resumed cleaning" if resumed else "stopped away from the dock",
            self._activity,
            self._mapped_area,
        )

    def mark_retry_required(self) -> None:
        """Mark the current operation as failed but retryable."""
        if self._run_active:
            self._resend_pending = True
            self._safe_boundary_id = None

    def request_return(self) -> None:
        """Stop issuing queue commands after a return request succeeds."""
        if not self._run_active and not self._resend_pending:
            return
        self._revision += 1
        self._run_active = False
        self._return_requested = True
        self._dock_trip = False
        self._task_dispatched = False
        self._batch_split = False
        self._resend_pending = False
        self._safe_boundary_id = None
        self._dispatch_generation += 1
        self._completed.clear()
        self._repeat_pending.clear()
        self._passes_done.clear()
        self._issued_areas = ()
        self._in_flight_area = None

    def finish_run(self) -> None:
        """End a run locally before issuing the native return command."""
        self._revision += 1
        self._run_active = False
        self._return_requested = True
        self._dock_trip = False
        self._task_dispatched = False
        self._batch_split = False
        self._resend_pending = False
        self._safe_boundary_id = None
        self._dispatch_generation += 1
        self._completed.clear()
        self._repeat_pending.clear()
        self._passes_done.clear()
        self._issued_areas = ()
        self._in_flight_area = None

    def arrive_home(self) -> None:
        """Flush room intent when a home activity is observed."""
        _LOGGER.debug(
            "Home activity %r: flushing run (active=%s, return requested=%s) "
            "and clearing armed rooms %s",
            self._activity,
            self._run_active,
            self._return_requested,
            sorted(self._selected),
        )
        self._revision += 1
        self._dispatch_generation += 1
        self._safe_boundary_id = None
        self._observed_area = None
        self._mapped_area = None
        self._selected.clear()
        self._completed.clear()
        self._repeat_pending.clear()
        self._passes_done.clear()
        self._issued_areas = ()
        self._in_flight_area = None
        self._run_active = False
        self._return_requested = False
        self._dock_trip = False
        self._task_dispatched = False
        self._batch_split = False
        self._resend_pending = False

    def _complete_room(self, area_id: str, *, completed_at: float) -> str | None:
        if (
            area_id not in self._selected
            or area_id in self._completed
            or area_id in self._repeat_pending
            or self._in_flight_area != area_id
        ):
            return None
        self._finish_pass(area_id)
        self._issued_areas = tuple(
            issued for issued in self._issued_areas if issued != area_id
        )
        self._last_cleaned[area_id] = completed_at
        self._revision += 1
        return area_id

    def _passes_for(self, area_id: str) -> int:
        return self._pass_plan.get(area_id, 1)

    def _finish_pass(self, area_id: str) -> None:
        """Count one finished pass; complete the room or hold it for another."""
        done = self._passes_done.get(area_id, 0) + 1
        self._passes_done[area_id] = done
        if done < self._passes_for(area_id):
            self._repeat_pending.add(area_id)
            _LOGGER.debug(
                "Room %r finished pass %s of %s; another pass follows once "
                "the vacuum ends this task",
                area_id,
                done,
                self._passes_for(area_id),
            )
            return
        self._completed.add(area_id)
        self._selected.discard(area_id)

    def _next_issued_area(self) -> str | None:
        """Return the first room in the issued command that is still armed."""
        return next(
            (
                area_id
                for area_id in self._issued_areas
                if area_id in self._selected
            ),
            None,
        )

    def _replacement_is_current(self) -> bool:
        """Whether the unissued command tail already matches room intent."""
        desired = tuple(self.remaining_areas(preserve_in_flight=True))
        current = self._issued_areas
        if self._batch_split and current:
            return desired[: len(current)] == current
        return desired == current

    def _room_order(self, area_id: str) -> int:
        try:
            return self.room_ids.index(area_id)
        except ValueError:  # Defensive: configured filtering normally prevents it.
            return len(self.room_ids)
