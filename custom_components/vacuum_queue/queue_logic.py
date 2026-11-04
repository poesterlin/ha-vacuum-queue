"""Pure queue state and transition logic.

This module deliberately has no Home Assistant imports.  Home Assistant state
changes are translated by the coordinator into the small methods below, making
the scheduling and completion rules deterministic and unit-testable.
"""

from __future__ import annotations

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

    def remaining_areas(self, *, preserve_in_flight: bool = False) -> list[str]:
        """Return selected, incomplete rooms in queue order.

        A selected, mapped current room is always first.  If telemetry is
        unavailable, an already-dispatched in-flight room is the safest anchor.
        Replacement commands retain that room in the request rather than
        silently dropping it.
        """
        remaining = self._selected - self._completed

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

    def dispatch_succeeded(self, request: DispatchRequest) -> None:
        """Record a successfully accepted native or fallback command."""
        if (
            request.generation != self._dispatch_generation
            or not self._run_active
            or not request.areas
        ):
            return

        self._issued_areas = tuple(request.areas)

        if (
            self._observed_area in self._issued_areas
            and self._observed_area in self._selected
        ):
            self._in_flight_area = self._observed_area
        else:
            self._in_flight_area = next(
                (
                    area_id
                    for area_id in request.areas
                    if area_id in self._selected
                ),
                None,
            )

        self._safe_boundary_id = None
        # A queue mutation can occur while the blocking service call is in
        # flight.  Re-derive pending state from the command that actually
        # reached the device, even if intent changed back to the old plan.
        self._resend_pending = not self._replacement_is_current()

    def dispatch_failed(self, request: DispatchRequest) -> None:
        """Recover state after a failed command without claiming a dispatch."""
        if request.generation != self._dispatch_generation:
            return
        self._safe_boundary_id = None
        if request.reason == "start":
            self._run_active = False
            self._return_requested = False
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
            self._completed.discard(area_id)
            if self._run_active:
                self._resend_pending = not self._replacement_is_current()
            self._revision += 1
            return True

        if self.skip_candidate == area_id:
            raise RuntimeError("the in-flight room must be skipped explicitly")

        changed = area_id in self._selected
        if not changed:
            return False
        self._selected.remove(area_id)
        self._completed.discard(area_id)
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
            return None

        self._selected.discard(target)
        self._completed.discard(target)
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

        self._mapped_area = new_area
        completed_area: str | None = None
        if not self._run_active:
            return TrackerChange(old_mapped_area, new_area)

        assigned_area = self._in_flight_area
        previous_assigned_area = assigned_area
        left_assigned_area = bool(
            assigned_area
            and (
                (
                    assigned_area == old_mapped_area
                    and old_mapped_area != new_area
                )
                or self._advanced_past(assigned_area, new_area)
            )
        )
        if left_assigned_area and assigned_area is not None:
            completed_area = self._complete_room(
                assigned_area,
                completed_at=(
                    completed_at if completed_at is not None else time.time()
                ),
            )

        if new_area in self._issued_areas and new_area in self._selected:
            self._in_flight_area = new_area
        elif completed_area is not None:
            # The old assignment was positively observed to be left.  If the
            # new location is not another issued room, there is no in-flight
            # assignment until a replacement succeeds.
            self._in_flight_area = None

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
        self._completed.add(area_id)
        self._selected.remove(area_id)
        self._issued_areas = tuple(
            issued for issued in self._issued_areas if issued != area_id
        )
        self._in_flight_area = new_area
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
            if new_activity not in (None, "unknown", "unavailable"):
                self._return_requested = False
            return False
        self.arrive_home()
        return True

    def mark_retry_required(self) -> None:
        """Mark the current operation as failed but retryable."""
        if self._run_active:
            self._resend_pending = True
            self._safe_boundary_id = None

    def mark_command_changed(self) -> bool:
        """Mark the issued command stale after a non-room change.

        Heavy mode alters the per-room command parameters without altering the
        room list, so room-list comparisons cannot detect it.  Returns whether
        an active run now needs a replacement command.
        """
        if not self._run_active or not self._selected:
            return False
        self._resend_pending = True
        self._safe_boundary_id = None
        return True

    def request_return(self) -> None:
        """Stop issuing queue commands after a return request succeeds."""
        if not self._run_active and not self._resend_pending:
            return
        self._revision += 1
        self._run_active = False
        self._return_requested = True
        self._resend_pending = False
        self._safe_boundary_id = None
        self._dispatch_generation += 1
        self._completed.clear()
        self._issued_areas = ()
        self._in_flight_area = None

    def finish_run(self) -> None:
        """End a run locally before issuing the native return command."""
        self._revision += 1
        self._run_active = False
        self._return_requested = True
        self._resend_pending = False
        self._safe_boundary_id = None
        self._dispatch_generation += 1
        self._completed.clear()
        self._issued_areas = ()
        self._in_flight_area = None

    def arrive_home(self) -> None:
        """Flush room intent when a home activity is observed."""
        self._revision += 1
        self._dispatch_generation += 1
        self._safe_boundary_id = None
        self._observed_area = None
        self._mapped_area = None
        self._selected.clear()
        self._completed.clear()
        self._issued_areas = ()
        self._in_flight_area = None
        self._run_active = False
        self._return_requested = False
        self._resend_pending = False

    def _complete_room(self, area_id: str, *, completed_at: float) -> str | None:
        if (
            area_id not in self._selected
            or area_id in self._completed
            or self._in_flight_area != area_id
        ):
            return None
        self._completed.add(area_id)
        self._selected.remove(area_id)
        self._issued_areas = tuple(
            issued for issued in self._issued_areas if issued != area_id
        )
        self._last_cleaned[area_id] = completed_at
        self._revision += 1
        return area_id

    def _advanced_past(self, assigned_area: str, new_area: str) -> bool:
        """Whether the tracker reached a later room in the issued command."""
        if (
            assigned_area not in self._issued_areas
            or new_area not in self._issued_areas
            or new_area not in self._selected
        ):
            return False
        return self._issued_areas.index(new_area) > self._issued_areas.index(
            assigned_area
        )

    def _replacement_is_current(self) -> bool:
        """Whether the unissued command tail already matches room intent."""
        desired = tuple(self.remaining_areas(preserve_in_flight=True))
        current = self._issued_areas
        return desired == current

    def _room_order(self, area_id: str) -> int:
        try:
            return self.room_ids.index(area_id)
        except ValueError:  # Defensive: configured filtering normally prevents it.
            return len(self.room_ids)
