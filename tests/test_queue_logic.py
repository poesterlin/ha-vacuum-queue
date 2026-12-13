"""State-machine tests for the Home Assistant-independent queue core."""

from __future__ import annotations

import importlib.util
import itertools
import sys
import unittest
from pathlib import Path

MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "vacuum_queue"
    / "queue_logic.py"
)
SPEC = importlib.util.spec_from_file_location("vacuum_queue_logic", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
queue_logic = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = queue_logic
SPEC.loader.exec_module(queue_logic)

HOME_ACTIVITIES = {"returning", "returning_to_dock", "docked", "charging"}
RETAINED_ACTIVITIES = {
    None,
    "",
    "cleaning",
    "idle",
    "paused",
    "stopped",
    "error",
    "complete",
    "unknown",
    "unavailable",
}


class QueueTestCase(unittest.TestCase):
    """Shared helpers for queue state tests."""

    def setUp(self) -> None:
        self.rooms = ("living_room", "kitchen", "hall", "bedroom")

    def state(
        self,
        selected: set[str] | None = None,
        *,
        current: str | None = None,
        last_cleaned: dict[str, float] | None = None,
        activity: str | None = None,
    ):
        return queue_logic.QueueState(
            self.rooms,
            selected=selected or set(),
            last_cleaned=last_cleaned or {},
            observed_area=current,
            activity=activity,
        )

    def started(
        self,
        selected: set[str],
        *,
        current: str | None = None,
        last_cleaned: dict[str, float] | None = None,
    ):
        state = self.state(
            selected,
            current=current,
            last_cleaned=last_cleaned,
        )
        request = state.start()
        state.dispatch_succeeded(request)
        return state, request


class NormalizationTests(unittest.TestCase):
    def test_normalize_activity(self) -> None:
        self.assertIsNone(queue_logic.normalize_activity(None))
        self.assertIsNone(queue_logic.normalize_activity("  "))
        self.assertEqual(
            queue_logic.normalize_activity(" RETURNING_TO_DOCK "),
            "returning_to_dock",
        )

    def test_normalize_tracker_state_reserves_empty_states(self) -> None:
        for value in (None, "", "  ", "unknown", " UNKNOWN ", "unavailable"):
            with self.subTest(value=value):
                self.assertIsNone(queue_logic.normalize_tracker_state(value))
        self.assertEqual(
            queue_logic.normalize_tracker_state("  Living_Room "),
            "living_room",
        )


class RestoreTests(QueueTestCase):
    def test_restore_filters_unknown_rooms_and_bad_timestamps(self) -> None:
        state = self.state(
            {"living_room", "not_configured"},
            last_cleaned={
                "living_room": "12.5",
                "kitchen": float("nan"),
                "hall": float("inf"),
                "bedroom": "not-a-number",
                "not_configured": 99,
            },
        )

        self.assertEqual(state.selected_areas, frozenset({"living_room"}))
        self.assertEqual(state.last_cleaned, {"living_room": 12.5})

    def test_startup_home_activity_does_not_flush_persisted_intent(self) -> None:
        state = self.state({"living_room", "kitchen"}, activity=None)
        state.initialize_activity(" DOCKED ")

        self.assertEqual(state.activity, "docked")
        self.assertEqual(
            state.selected_areas, frozenset({"living_room", "kitchen"})
        )


class PlanningTests(QueueTestCase):
    def test_selected_current_room_is_always_included_first(self) -> None:
        state, request = self.started(
            {"living_room", "kitchen", "hall"}, current="living_room"
        )

        self.assertEqual(request.areas, ("living_room", "kitchen", "hall"))
        self.assertEqual(state.in_flight_area, "living_room")
        self.assertIn("living_room", state.issued_areas)

    def test_only_current_room_is_a_valid_start(self) -> None:
        state, request = self.started({"living_room"}, current="living_room")

        self.assertEqual(request.areas, ("living_room",))
        self.assertTrue(state.is_active)
        self.assertEqual(state.in_flight_area, "living_room")

    def test_unavailable_current_room_uses_normal_lru_order(self) -> None:
        state, request = self.started(
            {"living_room", "kitchen", "hall"},
            current=None,
            last_cleaned={"living_room": 20, "kitchen": 10, "hall": 30},
        )

        self.assertEqual(request.areas, ("kitchen", "living_room", "hall"))
        self.assertEqual(state.in_flight_area, "kitchen")

    def test_unselected_current_room_is_not_queued_or_completed(self) -> None:
        state, request = self.started(
            {"living_room", "kitchen"}, current="hall"
        )

        self.assertEqual(request.areas, ("living_room", "kitchen"))
        self.assertEqual(state.in_flight_area, "living_room")

        change = state.observe("living_room", completed_at=10)
        self.assertIsNone(change.completed_area)
        self.assertNotIn("hall", state.last_cleaned)
        self.assertEqual(state.in_flight_area, "living_room")

    def test_never_cleaned_rooms_precede_cleaned_rooms(self) -> None:
        state, request = self.started(
            {"living_room", "kitchen", "hall", "bedroom"},
            last_cleaned={
                "living_room": 30,
                "kitchen": 20,
                "hall": 10,
                "bedroom": 5,
            },
        )

        self.assertEqual(
            request.areas, ("bedroom", "hall", "kitchen", "living_room")
        )

    def test_lru_ties_use_configuration_order(self) -> None:
        state, request = self.started(
            {"hall", "living_room", "kitchen"},
            last_cleaned={"hall": 5, "living_room": 5, "kitchen": 5},
        )

        self.assertEqual(request.areas, ("living_room", "kitchen", "hall"))

    def test_current_first_property_for_every_selection_and_history(self) -> None:
        histories = (
            {},
            {"living_room": 1, "kitchen": 1, "hall": 1, "bedroom": 1},
            {"bedroom": 0, "hall": 1, "living_room": 2, "kitchen": 3},
        )
        for size in range(1, len(self.rooms) + 1):
            for selected_tuple in itertools.combinations(self.rooms, size):
                for history in histories:
                    for current in selected_tuple:
                        with self.subTest(
                            selected=selected_tuple, history=history, current=current
                        ):
                            state = self.state(
                                set(selected_tuple),
                                current=current,
                                last_cleaned=history,
                            )
                            request = state.start()
                            self.assertEqual(request.areas[0], current)
                            self.assertIn(current, request.areas)

    def test_empty_start_is_inactive(self) -> None:
        state = self.state()
        request = state.start()

        self.assertEqual(request.areas, ())
        self.assertFalse(state.is_active)

    def test_unknown_room_toggle_is_ignored(self) -> None:
        state = self.state()
        self.assertFalse(state.set_room("not_configured", True))
        self.assertEqual(state.selected_areas, frozenset())


class CompletionTests(QueueTestCase):
    def test_leaving_dispatched_room_completes_it_once(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen", "hall"}, current="living_room"
        )

        first = state.observe("kitchen", completed_at=100)
        second = state.observe("hall", completed_at=200)

        self.assertEqual(first.completed_area, "living_room")
        self.assertEqual(second.completed_area, "kitchen")
        self.assertEqual(state.in_flight_area, "hall")
        self.assertEqual(state.selected_areas, frozenset({"hall"}))
        self.assertEqual(
            state.completed_areas, frozenset({"living_room", "kitchen"})
        )
        self.assertEqual(
            state.last_cleaned, {"living_room": 100, "kitchen": 200}
        )

    def test_room_not_in_successful_dispatch_is_not_completed(self) -> None:
        state = self.state(
            {"living_room", "kitchen"}, current="living_room"
        )
        request = state.start()
        # Simulate a failed/unfinished native command: a plan exists, but no
        # successful dispatch was recorded.
        self.assertEqual(request.areas, ("living_room", "kitchen"))

        state.observe("kitchen", completed_at=100)

        self.assertEqual(state.selected_areas, frozenset({"living_room", "kitchen"}))
        self.assertEqual(state.completed_areas, frozenset())
        self.assertEqual(state.last_cleaned, {})

    def test_same_room_updates_do_not_complete_or_advance(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")

        change = state.observe("living_room", completed_at=100)

        self.assertIsNone(change.completed_area)
        self.assertEqual(state.in_flight_area, "living_room")
        self.assertEqual(state.selected_areas, frozenset({"living_room", "kitchen"}))
        self.assertEqual(state.last_cleaned, {})

    def test_unknown_gap_does_not_complete_until_mapping_recovers(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")

        unavailable = state.observe(None)
        unknown = state.observe(None)
        self.assertIsNone(unavailable.completed_area)
        self.assertIsNone(unknown.completed_area)
        self.assertIsNone(state.observed_area)
        self.assertEqual(state.in_flight_area, "living_room")
        self.assertIn("living_room", state.selected_areas)

        recovered = state.observe("kitchen", completed_at=123)
        self.assertEqual(recovered.completed_area, "living_room")
        self.assertEqual(state.last_cleaned["living_room"], 123)

    def test_leaving_room_via_later_queued_hallway_advances_in_issued_order(
        self,
    ) -> None:
        state, _ = self.started(
            {"living_room", "kitchen", "hall", "bedroom"},
            current="living_room",
        )

        # Driving into the queued hallway on the way from living_room to
        # kitchen completes living_room and targets kitchen next without
        # latching onto hall (which would falsely complete hall on arrival).
        change = state.observe("hall", completed_at=50)

        self.assertEqual(change.completed_area, "living_room")
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertEqual(
            state.selected_areas, frozenset({"kitchen", "hall", "bedroom"})
        )
        self.assertIn("kitchen", state.issued_areas)

        arrived = state.observe("kitchen", completed_at=60)
        self.assertIsNone(arrived.completed_area)
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertEqual(
            state.selected_areas, frozenset({"kitchen", "hall", "bedroom"})
        )

    def test_transiting_queued_hallway_from_dock_does_not_complete_rooms(
        self,
    ) -> None:
        # Docked in bedroom (unselected); kitchen then hall are queued.
        # Crossing hall on the way to kitchen must not complete kitchen or hall.
        state, request = self.started(
            {"kitchen", "hall"}, current="bedroom"
        )
        self.assertEqual(request.areas, ("kitchen", "hall"))
        self.assertEqual(state.in_flight_area, "kitchen")

        transit = state.observe("hall", completed_at=100)
        self.assertIsNone(transit.completed_area)
        self.assertFalse(transit.run_exhausted)
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertEqual(state.selected_areas, frozenset({"kitchen", "hall"}))

        arrived = state.observe("kitchen", completed_at=130)
        self.assertIsNone(arrived.completed_area)
        self.assertFalse(arrived.run_exhausted)
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertEqual(state.selected_areas, frozenset({"kitchen", "hall"}))

        done_kitchen = state.observe("hall", completed_at=400)
        self.assertEqual(done_kitchen.completed_area, "kitchen")
        self.assertFalse(done_kitchen.run_exhausted)
        self.assertEqual(state.in_flight_area, "hall")
        self.assertEqual(state.selected_areas, frozenset({"hall"}))

        done_hall = state.observe("bedroom", completed_at=700)
        self.assertEqual(done_hall.completed_area, "hall")
        self.assertTrue(done_hall.run_exhausted)
        self.assertEqual(state.selected_areas, frozenset())
        self.assertEqual(state.last_cleaned, {"kitchen": 400, "hall": 700})

    def test_central_hallway_survived_across_multiple_room_transitions(
        self,
    ) -> None:
        # Three rooms where hall connects every room; hall is last in order.
        state, request = self.started(
            {"living_room", "kitchen", "hall"}, current="bedroom"
        )
        self.assertEqual(request.areas, ("living_room", "kitchen", "hall"))

        for area, ts in (
            ("hall", 10),
            ("living_room", 20),
            ("hall", 100),  # completes living_room; next target is kitchen
            ("kitchen", 110),
            ("hall", 200),  # completes kitchen; next target is hall
        ):
            state.observe(area, completed_at=ts)

        self.assertEqual(state.selected_areas, frozenset({"hall"}))
        self.assertEqual(state.in_flight_area, "hall")
        self.assertEqual(
            state.last_cleaned, {"living_room": 100, "kitchen": 200}
        )

        final = state.observe("bedroom", completed_at=300)
        self.assertEqual(final.completed_area, "hall")
        self.assertTrue(final.run_exhausted)
        self.assertEqual(state.last_cleaned["hall"], 300)

    def test_unselected_location_never_gets_clean_timestamp(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="hall")

        # Driving straight into kitchen without entering living_room does not
        # falsely complete living_room.
        self.assertIsNone(state.observe("kitchen", completed_at=50).completed_area)
        self.assertEqual(
            state.selected_areas, frozenset({"living_room", "kitchen"})
        )

        # Visiting living_room then kitchen then returning to hall completes
        # both queued rooms and never records hall.
        state.observe("living_room", completed_at=100)
        state.observe("kitchen", completed_at=200)
        state.observe("hall", completed_at=300)

        self.assertNotIn("hall", state.last_cleaned)
        self.assertEqual(
            state.last_cleaned, {"living_room": 200, "kitchen": 300}
        )
        self.assertEqual(state.selected_areas, frozenset())

    def test_inactive_tracker_changes_only_update_observation(self) -> None:
        state = self.state({"living_room"}, current="living_room")
        change = state.observe("kitchen", completed_at=100)

        self.assertIsNone(change.completed_area)
        self.assertEqual(state.observed_area, "kitchen")
        self.assertEqual(state.selected_areas, frozenset({"living_room"}))
        self.assertEqual(state.last_cleaned, {})


class QueueMutationTests(QueueTestCase):
    def test_adding_unissued_room_sets_pending_and_replans_after_boundary(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen"}, current="living_room"
        )

        self.assertTrue(state.set_room("bedroom", True))
        self.assertTrue(state.resend_pending)
        # Living room is already in flight and must remain in every replacement
        # command; the new room is appended.
        self.assertEqual(
            state.prepare_dispatch().areas,
            ("living_room", "kitchen", "bedroom"),
        )

        change = state.observe("kitchen", completed_at=100)
        self.assertTrue(change.resend_ready)
        # Kitchen is now in flight and remains first in the replacement.
        self.assertEqual(state.prepare_dispatch().areas, ("kitchen", "bedroom"))

        request = state.prepare_dispatch()
        state.dispatch_succeeded(request)
        self.assertFalse(state.resend_pending)
        self.assertEqual(state.issued_areas, ("kitchen", "bedroom"))
        self.assertEqual(state.in_flight_area, "kitchen")

        state.observe("bedroom", completed_at=200)
        self.assertEqual(state.last_cleaned["kitchen"], 200)

    def test_selecting_room_already_in_effective_command_is_noop(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")

        self.assertFalse(state.set_room("kitchen", True))
        self.assertFalse(state.resend_pending)

    def test_removing_queued_issued_room_marks_pending(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen", "hall"}, current="living_room"
        )

        self.assertTrue(state.set_room("kitchen", False))
        self.assertTrue(state.resend_pending)
        # The old device command stays visible until a replacement succeeds.
        self.assertIn("kitchen", state.issued_areas)
        self.assertEqual(state.prepare_dispatch().areas, ("living_room", "hall"))

    def test_adding_then_removing_unissued_room_needs_no_resend(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        self.assertTrue(state.set_room("hall", True))
        self.assertTrue(state.resend_pending)

        self.assertTrue(state.set_room("hall", False))
        self.assertFalse(state.resend_pending)
        self.assertEqual(state.prepare_dispatch().areas, ("living_room", "kitchen"))

    def test_explicit_skip_records_completion_for_lru(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen", "hall"}, current="living_room"
        )

        request = state.skip(completed_at=50)
        self.assertIsNotNone(request)
        assert request is not None
        self.assertEqual(request.areas, ("kitchen", "hall"))
        self.assertNotIn("living_room", state.selected_areas)
        self.assertEqual(state.last_cleaned["living_room"], 50)

        state.dispatch_succeeded(request)
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertFalse(state.resend_pending)

    def test_skip_prefers_dispatched_room_when_tracker_is_stale(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen", "hall"}, current="living_room"
        )
        # Moving into hall completes living_room and keeps kitchen next in
        # flight while the vacuum is crossing hall.
        state.observe("hall", completed_at=100)
        self.assertEqual(state.in_flight_area, "kitchen")

        request = state.skip()
        self.assertIsNotNone(request)
        assert request is not None
        self.assertEqual(request.areas, ("hall",))
        self.assertNotIn("kitchen", state.selected_areas)
        self.assertEqual(state.last_cleaned["living_room"], 100)

    def test_set_room_rejects_implicit_current_removal(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        with self.assertRaises(RuntimeError):
            state.set_room("living_room", False)

    def test_reenabling_completed_room_makes_it_eligible_again(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        state.observe("kitchen", completed_at=100)

        self.assertTrue(state.set_room("living_room", True))
        self.assertIn("living_room", state.selected_areas)
        self.assertNotIn("living_room", state.completed_areas)
        self.assertTrue(state.resend_pending)
        self.assertEqual(
            state.prepare_dispatch().areas, ("kitchen", "living_room")
        )

    def test_stale_dispatch_cannot_clear_new_pending_revision(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        state.set_room("hall", True)
        stale_request = state.prepare_dispatch()
        state.set_room("bedroom", True)

        state.dispatch_succeeded(stale_request)

        self.assertTrue(state.resend_pending)
        self.assertNotIn("bedroom", state.issued_areas)

    def test_exact_dispatch_revision_clears_pending(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        state.set_room("hall", True)
        request = state.prepare_dispatch()
        state.dispatch_succeeded(request)

        self.assertFalse(state.resend_pending)

    def test_start_dispatch_failure_keeps_selection_but_not_claim(self) -> None:
        state = self.state({"living_room"}, current="living_room")
        request = state.start()
        state.dispatch_failed(request)

        self.assertFalse(state.is_active)
        self.assertEqual(state.selected_areas, frozenset({"living_room"}))
        self.assertEqual(state.issued_areas, ())
        self.assertIsNone(state.in_flight_area)

    def test_replacement_failure_keeps_run_and_retry_intent(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        request = state.skip()
        assert request is not None
        state.dispatch_failed(request)

        self.assertTrue(state.is_active)
        self.assertTrue(state.resend_pending)
        self.assertEqual(state.selected_areas, frozenset({"kitchen"}))
        self.assertIsNone(state.in_flight_area)

    def test_split_batch_keeps_later_rooms_without_interrupting_current_batch(
        self,
    ) -> None:
        state = self.state(
            {"living_room", "kitchen", "hall"}, current="living_room"
        )
        request = state.start()
        self.assertEqual(request.areas, ("living_room", "kitchen", "hall"))
        state.dispatch_succeeded(
            request, issued_areas=("living_room", "kitchen"), batch_split=True
        )

        self.assertFalse(state.resend_pending)
        self.assertTrue(state.has_next_batch)

        # Completing the first room in a 2-room batch must not trigger a
        # replacement while the second room of the same batch is still running.
        step = state.observe("kitchen", completed_at=100)
        self.assertEqual(step.completed_area, "living_room")
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertFalse(state.resend_pending)
        self.assertFalse(step.resend_ready)

        # Completing the batch plans the remaining room(s).
        next_req = state.complete_issued_batch(completed_at=200)
        self.assertIsNotNone(next_req)
        assert next_req is not None
        self.assertEqual(next_req.areas, ("hall",))
        self.assertEqual(state.selected_areas, frozenset({"hall"}))
        self.assertEqual(state.last_cleaned["kitchen"], 200)
        self.assertFalse(state.has_next_batch)


class PassTests(QueueTestCase):
    def heavy(self, selected: set[str], plan: dict[str, int], **kwargs):
        state = self.state(selected, **kwargs)
        state.set_pass_plan(plan)
        request = state.start()
        state.dispatch_succeeded(request)
        return state, request

    def test_finished_pass_keeps_room_armed_without_a_resend(self) -> None:
        state, request = self.heavy(
            {"living_room", "kitchen"},
            {"living_room": 2, "kitchen": 1},
            current="living_room",
        )
        self.assertEqual(request.areas, ("living_room", "kitchen"))

        step = state.observe("kitchen", completed_at=100)
        self.assertEqual(step.completed_area, "living_room")
        self.assertIn("living_room", state.selected_areas)
        self.assertEqual(state.repeat_pending_areas, frozenset({"living_room"}))
        self.assertEqual(state.remaining_areas(), ["kitchen"])
        self.assertFalse(state.resend_pending)
        self.assertFalse(step.run_exhausted)
        self.assertTrue(state.has_next_batch)

        next_req = state.complete_issued_batch(completed_at=200)
        assert next_req is not None
        self.assertEqual(next_req.areas, ("living_room",))
        self.assertEqual(state.selected_areas, frozenset({"living_room"}))
        self.assertEqual(state.repeat_pending_areas, frozenset())
        state.dispatch_succeeded(next_req)
        self.assertFalse(state.has_next_batch)

    def test_room_still_in_its_first_pass_owes_another(self) -> None:
        state, _ = self.heavy({"kitchen"}, {"kitchen": 2}, current="hall")
        self.assertTrue(state.has_next_batch)
        next_req = state.complete_issued_batch(completed_at=100)
        assert next_req is not None
        self.assertEqual(next_req.areas, ("kitchen",))
        self.assertEqual(state.last_cleaned["kitchen"], 100)

    def test_switching_off_or_skipping_drops_pending_passes(self) -> None:
        state, _ = self.heavy(
            {"living_room", "kitchen", "hall"},
            {"living_room": 2, "kitchen": 2, "hall": 1},
            current="living_room",
        )
        state.observe("kitchen", completed_at=100)
        self.assertIn("living_room", state.repeat_pending_areas)
        self.assertTrue(state.set_room("living_room", False))
        self.assertEqual(state.repeat_pending_areas, frozenset())

        state.skip("kitchen", completed_at=110)
        self.assertNotIn("kitchen", state.selected_areas)
        self.assertEqual(state.remaining_areas(), ["hall"])

    def test_rearming_a_completed_room_starts_its_passes_over(self) -> None:
        state, _ = self.heavy(
            {"living_room", "kitchen"},
            {"living_room": 1, "kitchen": 1},
            current="living_room",
        )
        state.observe("kitchen", completed_at=100)
        self.assertIn("living_room", state.completed_areas)
        state.set_pass_plan({"living_room": 2, "kitchen": 1})
        self.assertTrue(state.set_room("living_room", True))
        self.assertEqual(state.debug_snapshot()["passes"]["living_room"], "0/2")

    def test_lowering_the_plan_completes_waiting_rooms(self) -> None:
        state, _ = self.heavy(
            {"living_room", "kitchen"},
            {"living_room": 2, "kitchen": 1},
            current="living_room",
        )
        state.observe("kitchen", completed_at=100)
        self.assertTrue(state.set_pass_plan({"living_room": 1, "kitchen": 1}))
        self.assertNotIn("living_room", state.selected_areas)
        self.assertFalse(state.has_next_batch)

    def test_home_flush_clears_pass_state(self) -> None:
        state, _ = self.heavy({"kitchen"}, {"kitchen": 2}, current="hall")
        state.observe("kitchen")
        state.observe("hall")
        state.request_return()
        state.update_activity("docked")
        self.assertEqual(state.repeat_pending_areas, frozenset())
        self.assertEqual(state.debug_snapshot()["passes"], {})


class ActivityTests(QueueTestCase):
    def test_home_transition_during_run_is_a_dock_trip(self) -> None:
        # Mop washing, bin emptying and recharging report returning/docked
        # mid-run; the vacuum resumes its own command afterwards.
        for activity in HOME_ACTIVITIES:
            with self.subTest(activity=activity):
                state, _ = self.started(
                    {"living_room", "kitchen"}, current="living_room"
                )
                state.update_activity("cleaning")
                self.assertFalse(state.update_activity(activity))
                self.assertTrue(state.is_dock_trip)
                self.assertTrue(state.is_active)
                self.assertEqual(
                    state.selected_areas, frozenset({"living_room", "kitchen"})
                )
                self.assertEqual(state.skip_candidate, "living_room")

    def test_finished_dock_trip_flushes_and_ends_run(self) -> None:
        for activity in HOME_ACTIVITIES:
            with self.subTest(activity=activity):
                state, _ = self.started(
                    {"living_room", "kitchen"}, current="living_room"
                )
                state.update_activity(activity)
                self.assertTrue(state.finish_dock_trip())
                self.assertFalse(state.is_dock_trip)
                self.assertEqual(state.selected_areas, frozenset())
                self.assertFalse(state.is_active)
                self.assertFalse(state.resend_pending)
                self.assertEqual(state.issued_areas, ())
                self.assertFalse(state.finish_dock_trip())

    def test_dock_trip_path_does_not_complete_rooms(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen", "hall"}, current="living_room"
        )
        state.update_activity("cleaning")
        state.update_activity("returning")
        # On the way to the dock: through a later queued room, then the dock.
        for area in ("kitchen", "bedroom", None):
            change = state.observe(area, completed_at=10)
            self.assertIsNone(change.completed_area)
            self.assertFalse(change.run_exhausted)
        state.update_activity("docked")
        state.update_activity("cleaning")
        self.assertFalse(state.is_dock_trip)
        # Driving back crosses the dock room before reaching the room again.
        self.assertIsNone(state.observe("bedroom", completed_at=11).completed_area)
        self.assertIsNone(
            state.observe("living_room", completed_at=12).completed_area
        )
        self.assertEqual(state.in_flight_area, "living_room")
        self.assertEqual(
            state.observe("kitchen", completed_at=13).completed_area,
            "living_room",
        )
        self.assertEqual(state.in_flight_area, "kitchen")

    def test_dock_trip_resume_through_later_queued_room_keeps_assignment(
        self,
    ) -> None:
        state, _ = self.started(
            {"kitchen", "hall"}, current="kitchen"
        )
        state.update_activity("cleaning")
        state.update_activity("returning")
        state.observe("hall", completed_at=10)
        state.observe("bedroom", completed_at=11)
        state.update_activity("docked")
        state.update_activity("cleaning")
        # Driving back from the dock through hall to resume kitchen must not
        # complete kitchen or latch onto hall.
        self.assertIsNone(state.observe("hall", completed_at=12).completed_area)
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertIsNone(
            state.observe("kitchen", completed_at=13).completed_area
        )
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertEqual(state.selected_areas, frozenset({"kitchen", "hall"}))
        self.assertEqual(
            state.observe("hall", completed_at=20).completed_area, "kitchen"
        )
        self.assertEqual(state.in_flight_area, "hall")

    def test_dock_trip_resumed_in_same_room_keeps_anchor(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        state.update_activity("cleaning")
        state.update_activity("returning")
        state.update_activity("cleaning")
        # The tracker never left the room, so leaving it now completes it.
        self.assertEqual(
            state.observe("kitchen", completed_at=5).completed_area, "living_room"
        )

    def test_dock_trip_ends_when_vacuum_stops_elsewhere(self) -> None:
        state, _ = self.started({"living_room"}, current="living_room")
        state.update_activity("returning")
        self.assertFalse(state.update_activity("idle"))
        self.assertFalse(state.is_dock_trip)
        self.assertTrue(state.is_active)

    def test_dock_trip_survives_telemetry_loss(self) -> None:
        state, _ = self.started({"living_room"}, current="living_room")
        state.update_activity("returning")
        state.update_activity("unavailable")
        self.assertTrue(state.is_dock_trip)
        self.assertFalse(state.update_activity("docked"))
        self.assertTrue(state.is_dock_trip)
        self.assertEqual(state.selected_areas, frozenset({"living_room"}))

    def test_explicit_return_during_dock_trip_flushes(self) -> None:
        state, _ = self.started({"living_room"}, current="living_room")
        state.update_activity("returning")
        state.request_return()
        self.assertFalse(state.is_dock_trip)
        state.update_activity("cleaning")
        self.assertTrue(state.update_activity("returning"))
        self.assertEqual(state.selected_areas, frozenset())

    def test_start_clears_dock_trip(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        state.update_activity("docked")
        request = state.start()
        self.assertFalse(state.is_dock_trip)
        self.assertEqual(request.areas, ("living_room", "kitchen"))

    def test_telemetry_recovery_to_home_keeps_armed_rooms(self) -> None:
        for previous in (None, "unknown", "unavailable"):
            with self.subTest(previous=previous):
                state = self.state({"living_room"}, activity=previous)
                self.assertFalse(state.update_activity("docked"))
                self.assertEqual(
                    state.selected_areas, frozenset({"living_room"})
                )

    def test_arrival_without_run_still_flushes_armed_rooms(self) -> None:
        state = self.state({"living_room"}, activity="idle")
        self.assertTrue(state.update_activity("docked"))
        self.assertEqual(state.selected_areas, frozenset())

    def test_repeated_home_activity_does_not_flush_twice(self) -> None:
        state = self.state({"living_room"}, activity="docked")
        state.set_room("kitchen", True)
        first = state.update_activity("docked")
        second = state.update_activity(" DOCKED ")

        self.assertFalse(first)
        self.assertFalse(second)
        self.assertEqual(
            state.selected_areas, frozenset({"living_room", "kitchen"})
        )

    def test_non_home_activities_retain_run(self) -> None:
        for activity in RETAINED_ACTIVITIES - {None, ""}:
            with self.subTest(activity=activity):
                state, _ = self.started({"living_room"}, current="living_room")
                self.assertFalse(state.update_activity(activity))
                self.assertTrue(state.is_active)
                self.assertEqual(state.selected_areas, frozenset({"living_room"}))

    def test_explicit_return_stops_dispatch_but_waits_for_home(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        state.set_room("hall", True)
        self.assertTrue(state.resend_pending)

        state.request_return()

        self.assertFalse(state.is_active)
        self.assertTrue(state.is_return_requested)
        self.assertFalse(state.resend_pending)
        self.assertEqual(
            state.selected_areas, frozenset({"living_room", "kitchen", "hall"})
        )

        state.update_activity("returning")
        self.assertEqual(state.selected_areas, frozenset())

    def test_abandoned_return_unblocks_start_and_keeps_rooms(self) -> None:
        for activity in ("idle", "paused", "error", "cleaning"):
            with self.subTest(activity=activity):
                state, _ = self.started({"living_room"}, current="living_room")
                state.update_activity("cleaning")
                state.request_return()

                self.assertFalse(state.update_activity(activity))
                if activity == "cleaning":
                    # Unchanged activity is not a transition.
                    self.assertTrue(state.is_return_requested)
                else:
                    self.assertFalse(state.is_return_requested)
                self.assertEqual(
                    state.selected_areas, frozenset({"living_room"})
                )

    def test_telemetry_loss_does_not_cancel_return(self) -> None:
        state, _ = self.started({"living_room"}, current="living_room")
        state.update_activity("cleaning")
        state.request_return()
        for activity in ("unavailable", "unknown", None):
            state.update_activity(activity)
            self.assertTrue(state.is_return_requested)
        state.update_activity("returning")
        self.assertFalse(state.is_return_requested)
        self.assertEqual(state.selected_areas, frozenset())

    def test_finish_run_then_home_clears_execution_state(self) -> None:
        state, _ = self.started({"living_room"}, current="living_room")
        state.finish_run()

        self.assertFalse(state.is_active)
        self.assertTrue(state.is_return_requested)
        self.assertIsNone(state.in_flight_area)
        self.assertEqual(state.issued_areas, ())

        state.arrive_home()
        self.assertFalse(state.is_return_requested)
        self.assertEqual(state.selected_areas, frozenset())


class RecoveryAndConcurrencyTests(QueueTestCase):
    def test_stale_success_never_assigns_removed_observed_room(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen"}, current="living_room"
        )
        request = state.prepare_dispatch()
        state.set_room("kitchen", False)
        state.observe("kitchen", completed_at=10)

        state.dispatch_succeeded(request)

        self.assertTrue(
            state.in_flight_area is None
            or state.in_flight_area in state.selected_areas
        )
        self.assertEqual(state.last_cleaned["living_room"], 10)

    def test_stale_success_after_add_remove_marks_reconciliation(self) -> None:
        state, _ = self.started({"living_room", "kitchen"}, current="living_room")
        state.set_room("bedroom", True)
        stale_request = state.prepare_dispatch()
        state.set_room("bedroom", False)

        state.dispatch_succeeded(stale_request)

        # The command really reached the device, so record it and immediately
        # notice that replacement is required to remove the stale room.
        self.assertIn("bedroom", state.issued_areas)
        self.assertTrue(state.resend_pending)

    def test_stale_start_failure_does_not_abort_newer_start(self) -> None:
        state = self.state({"living_room", "kitchen"}, current="living_room")
        first = state.start()
        second = state.start()

        state.dispatch_failed(first)

        self.assertTrue(state.is_active)
        self.assertIsNone(state.in_flight_area)
        state.dispatch_succeeded(second)
        self.assertEqual(state.in_flight_area, "living_room")

    def test_repeated_unselected_location_keeps_assignment(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen"}, current="hall"
        )
        state.set_room("bedroom", True)
        request = state.prepare_dispatch()

        state.observe("hall")
        self.assertEqual(state.in_flight_area, "living_room")
        self.assertIn("living_room", request.areas)

        state.dispatch_succeeded(request)
        self.assertIn("living_room", state.issued_areas)

    def test_unknown_gap_to_unselected_location_keeps_assignment(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen"}, current="hall"
        )

        state.observe(None)
        recovered = state.observe("hall")

        self.assertIsNone(recovered.completed_area)
        self.assertEqual(state.in_flight_area, "living_room")
        self.assertIn("living_room", state.selected_areas)

    def test_movement_while_dispatching_is_acknowledged_after_success(
        self,
    ) -> None:
        state = self.state({"living_room", "kitchen"}, current="living_room")
        request = state.start()
        state.observe("kitchen", completed_at=10)

        self.assertNotIn("living_room", state.last_cleaned)
        state.dispatch_succeeded(request)
        completed = state.acknowledge_dispatch_movement(
            "living_room", state.observed_area, completed_at=11
        )

        self.assertEqual(completed, "living_room")
        self.assertEqual(state.last_cleaned["living_room"], 11)
        self.assertNotIn("living_room", state.selected_areas)
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertEqual(state.issued_areas, ("kitchen",))

    def test_entering_later_issued_room_does_not_reorder_in_flight(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen", "bedroom"}, current="living_room"
        )

        # Leaving living_room into an unselected hall advances in_flight to
        # kitchen; crossing bedroom does not hijack in_flight or trigger a
        # spurious replacement command.
        state.observe("hall", completed_at=10)
        self.assertEqual(state.in_flight_area, "kitchen")
        change = state.observe("bedroom", completed_at=20)

        self.assertIsNone(change.completed_area)
        self.assertEqual(state.in_flight_area, "kitchen")
        self.assertFalse(state.resend_pending)
        self.assertFalse(change.resend_ready)
        self.assertEqual(
            state.prepare_dispatch().areas, ("kitchen", "bedroom")
        )

    def test_dispatch_movement_to_unselected_room_is_not_acknowledged(
        self,
    ) -> None:
        state, _ = self.started(
            {"living_room", "kitchen"}, current="living_room"
        )

        completed = state.acknowledge_dispatch_movement(
            "living_room", "bedroom", completed_at=30
        )

        self.assertIsNone(completed)
        self.assertIn("living_room", state.selected_areas)
        self.assertEqual(state.in_flight_area, "living_room")
        self.assertEqual(state.last_cleaned, {})

    def test_fresh_start_ignores_pre_run_tracker_predecessor(self) -> None:
        state = self.state(
            {"kitchen", "hall"},
            current="kitchen",
            last_cleaned={"kitchen": 10},
        )
        state.observe(None)
        request = state.start()
        self.assertEqual(request.areas, ("hall", "kitchen"))
        state.dispatch_succeeded(request)

        # Observing kitchen before hall was ever entered must not complete hall
        # or reuse the pre-run kitchen predecessor.
        transit = state.observe("kitchen", completed_at=20)
        self.assertIsNone(transit.completed_area)
        self.assertEqual(state.in_flight_area, "hall")
        self.assertEqual(state.selected_areas, frozenset({"hall", "kitchen"}))

        state.observe("hall", completed_at=25)
        change = state.observe("kitchen", completed_at=30)

        self.assertEqual(change.completed_area, "hall")
        self.assertEqual(state.last_cleaned["hall"], 30)
        self.assertEqual(state.in_flight_area, "kitchen")

    def test_mapping_remap_does_not_complete_or_move_away(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen"}, current="living_room"
        )

        changed = state.remap("kitchen")

        self.assertTrue(changed)
        self.assertIsNone(state.last_cleaned.get("living_room"))
        self.assertIn("living_room", state.selected_areas)
        self.assertEqual(state.in_flight_area, "living_room")
        self.assertEqual(state.observed_area, "kitchen")

    def test_natural_exhaustion_is_reported(self) -> None:
        state, _ = self.started({"living_room"}, current="living_room")

        change = state.observe("hall", completed_at=100)

        self.assertEqual(change.completed_area, "living_room")
        self.assertTrue(change.run_exhausted)
        self.assertFalse(change.resend_ready)
        self.assertEqual(state.selected_areas, frozenset())

    def test_skip_rejects_stale_target_after_movement(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen"}, current="living_room"
        )

        self.assertIsNone(state.skip("kitchen", completed_at=50))
        self.assertIn("kitchen", state.selected_areas)
        self.assertNotIn("kitchen", state.last_cleaned)

    def test_in_flight_room_is_retained_in_every_replacement(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen", "hall"}, current="living_room"
        )
        state.observe(None)
        state.set_room("bedroom", True)

        self.assertEqual(
            state.prepare_dispatch().areas,
            ("living_room", "kitchen", "hall", "bedroom"),
        )

    def test_newly_selected_observed_room_cannot_overtake_assignment(self) -> None:
        state, _ = self.started(
            {"living_room", "kitchen"}, current="living_room"
        )
        state.observe(None)
        state.set_room("bedroom", True)

        self.assertEqual(state.in_flight_area, "living_room")
        self.assertEqual(
            state.prepare_dispatch().areas, ("living_room", "kitchen", "bedroom")
        )

    def test_restore_ignores_nested_and_non_string_selection_values(self) -> None:
        state = self.state()
        state.restore(
            [["living_room"], 42, None, "living_room", "not_configured"],
            {},
        )

        self.assertEqual(state.selected_areas, frozenset({"living_room"}))

    def test_restore_ignores_non_iterable_persisted_values(self) -> None:
        state = self.state()
        state.restore(None, None)  # type: ignore[arg-type]

        self.assertEqual(state.selected_areas, frozenset())
        self.assertEqual(state.last_cleaned, {})


class InvariantTests(QueueTestCase):
    def test_invariants_hold_across_representative_sequences(self) -> None:
        sequences = (
            ("living_room", "kitchen", "hall", "bedroom"),
            ("living_room", None, "kitchen", None, "hall"),
            ("hall", "living_room", "hall", "bedroom"),
        )
        for selected in ({"living_room", "kitchen"}, set(self.rooms)):
            for current in (None, "living_room", "hall"):
                for sequence in sequences:
                    with self.subTest(
                        selected=selected, current=current, sequence=sequence
                    ):
                        state = self.state(set(selected), current=current)
                        request = state.start()
                        state.dispatch_succeeded(request)
                        for index, area in enumerate(sequence):
                            state.observe(area, completed_at=float(index + 1))
                            self.assertFalse(
                                state.selected_areas & state.completed_areas
                            )
                            self.assertTrue(
                                set(state.issued_areas).issubset(state.selected_areas)
                            )
                            self.assertNotIn(
                                state.in_flight_area, state.completed_areas
                            )


if __name__ == "__main__":
    unittest.main()
