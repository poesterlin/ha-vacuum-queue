"""Coordinator adapter tests with a minimal Home Assistant service fake."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import types
import unittest
from dataclasses import dataclass, field
from unittest.mock import Mock
from pathlib import Path
from typing import Any

PACKAGE_NAME = "_vacuum_queue_adapter_test"
PACKAGE_PATH = (
    Path(__file__).parents[1] / "custom_components" / "vacuum_queue"
)
_HA_MODULE_NAMES = (
    "homeassistant",
    "homeassistant.core",
    "homeassistant.exceptions",
    "homeassistant.helpers",
    "homeassistant.helpers.area_registry",
    "homeassistant.helpers.event",
)
_ORIGINAL_HA_MODULES = {
    name: sys.modules.get(name) for name in _HA_MODULE_NAMES
}
sys.modules.setdefault(PACKAGE_NAME, types.ModuleType(PACKAGE_NAME))
sys.modules[PACKAGE_NAME].__path__ = [str(PACKAGE_PATH)]  # type: ignore[attr-defined]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


queue_logic = _load_module(
    f"{PACKAGE_NAME}.queue_logic", PACKAGE_PATH / "queue_logic.py"
)

const = types.ModuleType(f"{PACKAGE_NAME}.const")
const.CONF_AREA_ID = "area_id"
const.CONF_MATCH_VALUES = "match_values"
const.CONF_SEGMENT_IDS = "segment_ids"
const.CONF_HEAVY_PASSES = "heavy_passes"
const.DEFAULT_HEAVY_PASSES = 2
const.MAX_HEAVY_PASSES = 3
const.LOGGER = logging.getLogger("vacuum_queue_test")
const.RESEND_DEBOUNCE_SECONDS = 0.001
const.DOCK_TRIP_GRACE_SECONDS = 900
const.VACUUM_RETURN_TO_BASE = "return_to_base"
sys.modules[const.__name__] = const


class HomeAssistantError(Exception):
    """Local stand-in for Home Assistant's service exception."""


class Event:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data


class HomeAssistant:
    pass


def callback(function):
    return function


homeassistant = types.ModuleType("homeassistant")
homeassistant.__path__ = []  # type: ignore[attr-defined]
core = types.ModuleType("homeassistant.core")
core.Event = Event
core.HomeAssistant = HomeAssistant
core.callback = callback
exceptions = types.ModuleType("homeassistant.exceptions")
exceptions.HomeAssistantError = HomeAssistantError
helpers = types.ModuleType("homeassistant.helpers")
helpers.__path__ = []  # type: ignore[attr-defined]
area_registry = types.ModuleType("homeassistant.helpers.area_registry")
area_registry.EVENT_AREA_REGISTRY_UPDATED = "area_registry_updated"
event_helper = types.ModuleType("homeassistant.helpers.event")
event_helper.async_track_state_change_event = lambda *args: lambda: None
event_helper.async_track_entity_registry_updated_event = lambda *args: lambda: None
sys.modules.update(
    {
        "homeassistant": homeassistant,
        "homeassistant.core": core,
        "homeassistant.exceptions": exceptions,
        "homeassistant.helpers": helpers,
        "homeassistant.helpers.area_registry": area_registry,
        "homeassistant.helpers.event": event_helper,
    }
)

mapping = types.ModuleType(f"{PACKAGE_NAME}.mapping")


@dataclass
class DerivedMapping:
    value_to_area: dict[str, str] = field(default_factory=dict)
    area_to_segments: dict[str, list[str]] = field(default_factory=dict)


def async_derive_mapping(hass, entity_id):
    return DerivedMapping()


# Vacuum entity ID -> task sensor entity ID returned by the fake lookup.
TASK_SENSORS: dict[str, str] = {}


def find_task_sensor(hass, entity_id):
    return TASK_SENSORS.get(entity_id)


mapping.DerivedMapping = DerivedMapping
mapping.async_derive_mapping = async_derive_mapping
mapping.find_task_sensor = find_task_sensor
mapping.find_diagnostic_entities = lambda hass, entity_id: {}
sys.modules[mapping.__name__] = mapping

store = types.ModuleType(f"{PACKAGE_NAME}.store")


class VacuumQueueStore:
    instances: list[VacuumQueueStore] = []

    def __init__(self, hass, entry_id: str) -> None:
        self.saved: list[tuple[dict[str, float], list[str], bool]] = []
        self.__class__.instances.append(self)

    async def async_load(self) -> dict[str, Any]:
        return {}

    async def async_save(
        self,
        last_cleaned: dict[str, float],
        switches_on: list[str],
        heavy_mode: bool = False,
    ) -> None:
        self.saved.append((last_cleaned, switches_on, heavy_mode))


store.VacuumQueueStore = VacuumQueueStore
sys.modules[store.__name__] = store

try:
    coordinator_module = _load_module(
        f"{PACKAGE_NAME}.coordinator", PACKAGE_PATH / "coordinator.py"
    )
finally:
    for _name, _original in _ORIGINAL_HA_MODULES.items():
        if _original is None:
            sys.modules.pop(_name, None)
        else:
            sys.modules[_name] = _original
VacuumQueueCoordinator = coordinator_module.VacuumQueueCoordinator


class FakeState:
    def __init__(self, state: str) -> None:
        self.state = state


class FakeServices:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any], bool]] = []
        self.handlers: dict[tuple[str, str], Any] = {}

    def handle(self, domain: str, service: str, handler) -> None:
        self.handlers[(domain, service)] = handler

    def fail(self, domain: str, service: str, error: Exception) -> None:
        async def raise_error(*args, **kwargs):
            raise error

        self.handle(domain, service, raise_error)

    async def async_call(
        self, domain: str, service: str, data: dict[str, Any], blocking: bool
    ) -> None:
        self.calls.append((domain, service, data, blocking))
        handler = self.handlers.get((domain, service))
        if handler is not None:
            result = handler(domain, service, data, blocking)
            if asyncio.iscoroutine(result):
                await result


class FakeHass:
    def __init__(self) -> None:
        self.services = FakeServices()
        self.states: dict[str, FakeState] = {}


def rooms() -> list[dict[str, Any]]:
    return [
        {
            "area_id": "living_room",
            "name": "Living room",
            "match_values": ["living"],
            "segment_ids": [],
        },
        {
            "area_id": "kitchen",
            "name": "Kitchen",
            "match_values": ["kitchen"],
            "segment_ids": [],
        },
        {
            "area_id": "bedroom",
            "name": "Bedroom",
            "match_values": ["bedroom"],
            "segment_ids": [],
        },
    ]


class CoordinatorTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.hass = FakeHass()
        self.coordinators: list[Any] = []
        coordinator_module.RESEND_DEBOUNCE_SECONDS = 0.001
        coordinator_module.DOCK_TRIP_GRACE_SECONDS = 900
        coordinator_module.LOGGER.disabled = True
        TASK_SENSORS.clear()

    async def asyncTearDown(self) -> None:
        for coordinator in self.coordinators:
            await coordinator.async_unload()
        coordinator_module.LOGGER.disabled = False
        TASK_SENSORS.clear()

    def make_coordinator(
        self,
        *,
        selected: set[str] | None = None,
        current: str | None = None,
        activity: str = "docked",
        room_config: list[dict[str, Any]] | None = None,
    ):
        coordinator = VacuumQueueCoordinator(
            self.hass,
            "entry",
            "vacuum.test",
            "sensor.test",
            room_config or rooms(),
        )
        for area_id in selected or set():
            coordinator._state.set_room(area_id, True)
        coordinator._state.initialize_activity(activity)
        mapped_current = (
            coordinator._area_for_tracker_state(current) if current else None
        )
        if mapped_current is None and current in coordinator._rooms_by_area:
            mapped_current = current
        coordinator._state.observe(mapped_current)
        if current:
            self.hass.states["sensor.test"] = FakeState(current)
        self.coordinators.append(coordinator)
        return coordinator

    @staticmethod
    def service_names(coordinator: Any) -> list[str]:
        return [call[1] for call in coordinator.hass.services.calls]


class StartTests(CoordinatorTestCase):
    async def test_start_sends_selected_current_room_first(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen", "bedroom"},
            current="living_room",
        )

        await coordinator.async_start()

        self.assertEqual(
            coordinator.hass.services.calls,
            [
                (
                    "vacuum",
                    "clean_area",
                    {
                        "entity_id": "vacuum.test",
                        "cleaning_area_id": [
                            "living_room",
                            "kitchen",
                            "bedroom",
                        ],
                    },
                    True,
                )
            ],
        )
        self.assertEqual(coordinator.current_area, "living_room")
        self.assertTrue(coordinator.is_active)

    async def test_start_with_only_current_room_does_not_return(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room"}, current="living_room"
        )

        await coordinator.async_start()

        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        self.assertEqual(
            coordinator.hass.services.calls[0][2]["cleaning_area_id"],
            ["living_room"],
        )
        self.assertTrue(coordinator.is_active)

    async def test_empty_start_is_a_noop(self) -> None:
        coordinator = self.make_coordinator()

        await coordinator.async_start()

        self.assertEqual(self.service_names(coordinator), [])
        self.assertFalse(coordinator.is_active)

    async def test_repeated_start_does_not_interrupt_active_room(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )

        await coordinator.async_start()
        await coordinator.async_start()

        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        self.assertEqual(coordinator.assigned_area, "living_room")

    async def test_dispatch_failure_preserves_selection_and_deactivates(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )
        coordinator.hass.services.fail(
            "vacuum", "clean_area", HomeAssistantError("no segments")
        )

        with self.assertRaises(HomeAssistantError):
            await coordinator.async_start()

        self.assertFalse(coordinator.is_active)
        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertTrue(coordinator.is_room_on("kitchen"))


class TrackerAndHomeTests(CoordinatorTestCase):
    async def test_tracker_movement_completes_dispatched_room(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )
        await coordinator.async_start()

        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("kitchen")})
        )

        self.assertFalse(coordinator.is_room_on("living_room"))
        self.assertTrue(coordinator.is_room_on("kitchen"))
        self.assertEqual(coordinator.assigned_area, "kitchen")
        self.assertIn("living_room", coordinator._state.last_cleaned)

    async def test_unavailable_tracker_notifies_without_completing(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )
        listener = Mock()
        coordinator.async_add_listener(listener)
        await coordinator.async_start()
        listener.reset_mock()

        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState(" UNAVAILABLE ")})
        )

        listener.assert_called_once()
        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertNotIn("living_room", coordinator._state.last_cleaned)
        self.assertEqual(coordinator.assigned_area, "living_room")

    async def test_natural_queue_exhaustion_requests_return(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room"}, current="living_room", activity="cleaning"
        )
        await coordinator.async_start()

        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("kitchen")})
        )
        if coordinator._background_tasks:
            await asyncio.gather(*tuple(coordinator._background_tasks))

        self.assertEqual(
            self.service_names(coordinator), ["clean_area", "return_to_base"]
        )
        self.assertTrue(coordinator.is_return_pending)
        self.assertEqual(coordinator._state.selected_areas, frozenset())

    async def test_transiting_queued_room_to_first_room_does_not_abort_run(
        self,
    ) -> None:
        # Docked in bedroom (unselected) with living_room then kitchen queued.
        # Crossing kitchen to reach living_room must not complete either room
        # or send return_to_base upon arriving in living_room.
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="bedroom",
            activity="docked",
        )
        await coordinator.async_start()
        await coordinator._async_vacuum_changed(
            Event({"new_state": FakeState("cleaning")})
        )

        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("kitchen")})
        )
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("living")})
        )
        if coordinator._background_tasks:
            await asyncio.gather(*tuple(coordinator._background_tasks))

        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        self.assertTrue(coordinator.is_active)
        self.assertFalse(coordinator.is_return_pending)
        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertTrue(coordinator.is_room_on("kitchen"))
        self.assertEqual(coordinator.assigned_area, "living_room")

        # Now actually leaving living_room for kitchen completes living_room.
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("kitchen")})
        )
        self.assertFalse(coordinator.is_room_on("living_room"))
        self.assertTrue(coordinator.is_room_on("kitchen"))
        self.assertEqual(coordinator.assigned_area, "kitchen")

        # Leaving kitchen for bedroom completes kitchen and returns home.
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("bedroom")})
        )
        if coordinator._background_tasks:
            await asyncio.gather(*tuple(coordinator._background_tasks))
        self.assertEqual(
            self.service_names(coordinator), ["clean_area", "return_to_base"]
        )
        self.assertEqual(coordinator._state.selected_areas, frozenset())

    async def test_each_home_activity_transition_flushes(self) -> None:
        for activity in queue_logic.HOME_ACTIVITIES:
            with self.subTest(activity=activity):
                coordinator = self.make_coordinator(
                    selected={"living_room", "kitchen"}, activity="cleaning"
                )
                await coordinator._async_vacuum_changed(
                    Event({"new_state": FakeState(activity)})
                )
                self.assertFalse(coordinator.is_active)
                self.assertEqual(coordinator._state.selected_areas, frozenset())

    async def started_dock_trip(self, *, sensor: str | None):
        if sensor is not None:
            TASK_SENSORS["vacuum.test"] = "binary_sensor.test_cleaning"
            self.hass.states["binary_sensor.test_cleaning"] = FakeState(sensor)
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living",
            activity="cleaning",
        )
        coordinator._refresh_task_sensor()
        await coordinator.async_start()
        await coordinator._async_vacuum_changed(
            Event({"new_state": FakeState("returning")})
        )
        return coordinator

    async def test_dock_trip_keeps_queue_while_task_sensor_on(self) -> None:
        coordinator = await self.started_dock_trip(sensor="on")

        self.assertTrue(coordinator.is_active)
        self.assertTrue(coordinator.is_dock_trip)
        self.assertTrue(coordinator.can_skip)
        self.assertTrue(coordinator.is_room_on("kitchen"))
        self.assertIsNone(coordinator._dock_timer)

        await coordinator._async_vacuum_changed(
            Event({"new_state": FakeState("docked")})
        )
        await coordinator._async_vacuum_changed(
            Event({"new_state": FakeState("cleaning")})
        )
        self.assertFalse(coordinator.is_dock_trip)
        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertEqual(self.service_names(coordinator), ["clean_area"])

    async def test_task_sensor_off_ends_dock_trip(self) -> None:
        coordinator = await self.started_dock_trip(sensor="on")

        self.hass.states["binary_sensor.test_cleaning"] = FakeState("off")
        coordinator._async_task_sensor_changed(
            Event(
                {
                    "old_state": FakeState("on"),
                    "new_state": FakeState("off"),
                }
            )
        )

        self.assertFalse(coordinator.is_active)
        self.assertFalse(coordinator.is_dock_trip)
        self.assertEqual(coordinator._state.selected_areas, frozenset())

    async def test_task_already_off_ends_run_on_return(self) -> None:
        coordinator = await self.started_dock_trip(sensor="off")

        self.assertFalse(coordinator.is_active)
        self.assertEqual(coordinator._state.selected_areas, frozenset())

    async def test_dock_trip_without_task_sensor_ends_after_grace(self) -> None:
        coordinator_module.DOCK_TRIP_GRACE_SECONDS = 0.01
        coordinator = await self.started_dock_trip(sensor=None)
        self.assertTrue(coordinator.is_dock_trip)
        self.assertTrue(coordinator.is_room_on("kitchen"))

        await asyncio.sleep(0.05)

        self.assertFalse(coordinator.is_active)
        self.assertEqual(coordinator._state.selected_areas, frozenset())

    async def test_resuming_before_grace_keeps_queue(self) -> None:
        coordinator_module.DOCK_TRIP_GRACE_SECONDS = 0.02
        coordinator = await self.started_dock_trip(sensor=None)
        await coordinator._async_vacuum_changed(
            Event({"new_state": FakeState("cleaning")})
        )

        await asyncio.sleep(0.05)

        self.assertTrue(coordinator.is_active)
        self.assertTrue(coordinator.is_room_on("kitchen"))

    async def test_start_during_unconfirmed_dock_trip_starts_fresh(self) -> None:
        coordinator = await self.started_dock_trip(sensor=None)

        await coordinator.async_start()

        self.assertEqual(
            self.service_names(coordinator), ["clean_area", "clean_area"]
        )
        self.assertFalse(coordinator.is_dock_trip)
        self.assertIsNone(coordinator._dock_timer)

    async def test_start_during_running_dock_trip_is_ignored(self) -> None:
        coordinator = await self.started_dock_trip(sensor="on")

        await coordinator.async_start()

        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        self.assertTrue(coordinator.is_dock_trip)

    async def test_repeated_home_activity_does_not_reflush(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room"}, activity="docked"
        )

        self.assertFalse(
            await coordinator._async_vacuum_changed(
                Event({"new_state": FakeState(" DOCKED ")})
            )
        )
        self.assertTrue(coordinator.is_room_on("living_room"))

    async def test_non_home_activity_retains_queue(self) -> None:
        for activity in ("cleaning", "idle", "paused", "error", "unavailable"):
            with self.subTest(activity=activity):
                coordinator = self.make_coordinator(
                    selected={"living_room"}, activity="cleaning"
                )
                await coordinator._async_vacuum_changed(
                    Event({"new_state": FakeState(activity)})
                )
                self.assertTrue(coordinator.is_room_on("living_room"))

    async def test_registry_remap_does_not_invent_movement(self) -> None:
        configured = rooms()
        configured[0]["match_values"] = []
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living",
            room_config=configured,
        )
        await coordinator.async_start()
        remapped = DerivedMapping(value_to_area={"living": "kitchen"})
        original_derive = coordinator_module.async_derive_mapping
        coordinator_module.async_derive_mapping = lambda hass, entity_id: remapped
        try:
            coordinator._async_registry_updated(Event({}))
        finally:
            coordinator_module.async_derive_mapping = original_derive

        self.assertNotIn("living_room", coordinator._state.last_cleaned)
        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertEqual(coordinator.observed_area, "kitchen")
        self.assertEqual(coordinator.assigned_area, "living_room")


class MutationTests(CoordinatorTestCase):
    async def test_skip_pauses_then_sends_next_room(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )
        await coordinator.async_start()

        await coordinator.async_skip()

        self.assertEqual(
            self.service_names(coordinator), ["clean_area", "pause", "clean_area"]
        )
        self.assertEqual(
            coordinator.hass.services.calls[-1][2]["cleaning_area_id"], ["kitchen"]
        )
        self.assertFalse(coordinator.is_room_on("living_room"))
        self.assertIn("living_room", coordinator._state.last_cleaned)

    async def test_unknown_gap_cancels_pending_resend(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            activity="cleaning",
        )
        await coordinator.async_start()
        coordinator._state.set_room("bedroom", True)
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("kitchen")})
        )
        self.assertIsNotNone(coordinator._resend_task)

        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("unknown")})
        )
        await asyncio.sleep(0.01)

        self.assertEqual(
            self.service_names(coordinator), ["clean_area"]
        )
        self.assertIsNone(coordinator._resend_task)

    async def test_movement_during_blocking_dispatch_is_reconciled(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )

        async def move_while_cleaning(*args, **kwargs):
            await coordinator._async_tracker_changed(
                Event({"new_state": FakeState("kitchen")})
            )

        coordinator.hass.services.handle(
            "vacuum", "clean_area", move_while_cleaning
        )
        await coordinator.async_start()

        self.assertFalse(coordinator.is_room_on("living_room"))
        self.assertEqual(coordinator.assigned_area, "kitchen")
        self.assertIn("living_room", coordinator._state.last_cleaned)


class FallbackTests(CoordinatorTestCase):
    async def test_fallback_requires_every_requested_room(self) -> None:
        configured = rooms()
        configured[0]["segment_ids"] = [1]
        configured[1]["segment_ids"] = []
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            room_config=configured,
        )
        coordinator.hass.services.fail(
            "vacuum", "clean_area", HomeAssistantError("unsupported")
        )

        with self.assertRaises(HomeAssistantError):
            await coordinator.async_start()

        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertTrue(coordinator.is_room_on("kitchen"))

    async def test_malformed_segment_string_fails_closed(self) -> None:
        configured = rooms()
        configured[0]["segment_ids"] = "12"
        configured[1]["segment_ids"] = [2]
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            room_config=configured,
        )
        coordinator.hass.services.fail(
            "vacuum", "clean_area", HomeAssistantError("unsupported")
        )

        with self.assertRaises(HomeAssistantError):
            await coordinator.async_start()

        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertTrue(coordinator.is_room_on("kitchen"))

    async def test_non_numeric_segment_fails_closed(self) -> None:
        configured = rooms()
        configured[0]["segment_ids"] = ["16a"]
        coordinator = self.make_coordinator(
            selected={"living_room"},
            current="living_room",
            room_config=configured,
        )
        coordinator.hass.services.fail(
            "vacuum", "clean_area", HomeAssistantError("unsupported")
        )

        with self.assertRaises(HomeAssistantError):
            await coordinator.async_start()

        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        self.assertTrue(coordinator.is_room_on("living_room"))

    async def test_map_prefixed_segment_ids_use_the_room_id(self) -> None:
        configured = rooms()
        configured[0]["segment_ids"] = ["0_3"]
        coordinator = self.make_coordinator(
            selected={"living_room"},
            current="living_room",
            room_config=configured,
        )
        coordinator.hass.services.fail(
            "vacuum", "clean_area", HomeAssistantError("unsupported")
        )

        await coordinator.async_start()

        self.assertEqual(
            coordinator.hass.services.calls[-1][2]["params"],
            [{"segments": [3], "repeat": 1}],
        )

    async def test_fallback_deduplicates_segments_in_room_order(self) -> None:
        configured = rooms()
        configured[0]["segment_ids"] = [1, 2]
        configured[1]["segment_ids"] = [2, 3]
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            room_config=configured,
        )
        coordinator.hass.services.fail(
            "vacuum", "clean_area", HomeAssistantError("unsupported")
        )

        await coordinator.async_start()

        self.assertEqual(
            self.service_names(coordinator), ["clean_area", "send_command"]
        )
        self.assertEqual(
            coordinator.hass.services.calls[-1][2],
            {
                "entity_id": "vacuum.test",
                "command": "app_segment_clean",
                "params": [{"segments": [1, 2, 3], "repeat": 1}],
            },
        )
        self.assertEqual(coordinator.assigned_area, "living_room")


    async def test_tracker_unknown_during_pause_cancels_replacement(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            activity="cleaning",
        )
        await coordinator.async_start()
        coordinator._state.set_room("bedroom", True)
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("kitchen")})
        )

        async def pause_then_lose_tracker(*args, **kwargs):
            await coordinator._async_tracker_changed(
                Event({"new_state": FakeState("unknown")})
            )

        coordinator.hass.services.handle("vacuum", "pause", pause_then_lose_tracker)
        task = coordinator._resend_task
        assert task is not None
        await asyncio.wait_for(task, timeout=0.2)

        self.assertEqual(self.service_names(coordinator), ["clean_area", "pause"])
        self.assertTrue(coordinator._state.resend_pending)

    async def test_safe_boundary_resends_paused_current_first(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            activity="cleaning",
        )
        await coordinator.async_start()
        coordinator._state.set_room("bedroom", True)
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("kitchen")})
        )
        task = coordinator._resend_task
        self.assertIsNotNone(task)
        assert task is not None

        await asyncio.wait_for(task, timeout=0.2)

        self.assertEqual(
            self.service_names(coordinator), ["clean_area", "pause", "clean_area"]
        )
        self.assertEqual(
            coordinator.hass.services.calls[-1][2]["cleaning_area_id"],
            ["kitchen", "bedroom"],
        )
        self.assertFalse(coordinator._state.resend_pending)

    async def test_noop_actions_do_not_cancel_pending_resend(self) -> None:
        for action in ("start", "switch"):
            with self.subTest(action=action):
                coordinator_module.RESEND_DEBOUNCE_SECONDS = 0.05
                coordinator = self.make_coordinator(
                    selected={"living_room", "kitchen"},
                    current="living_room",
                    activity="cleaning",
                )
                await coordinator.async_start()
                coordinator._state.set_room("bedroom", True)
                await coordinator._async_tracker_changed(
                    Event({"new_state": FakeState("kitchen")})
                )
                task = coordinator._resend_task
                self.assertIsNotNone(task)

                if action == "start":
                    await coordinator.async_start()
                else:
                    await coordinator.handle_room_switch("bedroom", True)

                self.assertIs(coordinator._resend_task, task)
                self.assertFalse(task.done())
                await coordinator._async_tracker_changed(
                    Event({"new_state": FakeState("unknown")})
                )
                await coordinator.async_unload()

    async def test_unselected_tracker_move_during_dispatch_is_not_completion(
        self,
    ) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )

        async def move_to_unselected_room(*args, **kwargs):
            await coordinator._async_tracker_changed(
                Event({"new_state": FakeState("bedroom")})
            )

        coordinator.hass.services.handle(
            "vacuum", "clean_area", move_to_unselected_room
        )
        await coordinator.async_start()

        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertNotIn("living_room", coordinator._state.last_cleaned)
        self.assertEqual(coordinator.assigned_area, "living_room")


class HeavyModeTests(CoordinatorTestCase):
    def heavy_rooms(self) -> list[dict[str, Any]]:
        configured = rooms()
        configured[0]["segment_ids"] = [16]  # living_room
        configured[0]["heavy_passes"] = 2
        configured[1]["segment_ids"] = [17]  # kitchen
        configured[1]["heavy_passes"] = 1
        configured[2]["segment_ids"] = [18]  # bedroom
        configured[2]["heavy_passes"] = 3
        return configured

    def with_task_sensor(self) -> None:
        TASK_SENSORS["vacuum.test"] = "binary_sensor.test_cleaning"
        self.hass.states["binary_sensor.test_cleaning"] = FakeState("off")

    async def set_activity(self, coordinator: Any, activity: str) -> None:
        await coordinator._async_vacuum_changed(
            Event({"new_state": FakeState(activity)})
        )

    async def set_task(self, coordinator: Any, value: str) -> None:
        old = self.hass.states["binary_sensor.test_cleaning"]
        self.hass.states["binary_sensor.test_cleaning"] = FakeState(value)
        coordinator._async_task_sensor_changed(
            Event({"old_state": old, "new_state": FakeState(value)})
        )
        if coordinator._background_tasks:
            await asyncio.gather(*tuple(coordinator._background_tasks))

    async def move(self, coordinator: Any, tracker_value: str) -> None:
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState(tracker_value)})
        )

    async def finish_task(self, coordinator: Any) -> None:
        """The vacuum ends its task: heads home, then the sensor turns off."""
        await self.set_activity(coordinator, "returning")
        await self.set_activity(coordinator, "docked")
        await self.set_task(coordinator, "off")

    async def begin_task(self, coordinator: Any) -> None:
        await self.set_activity(coordinator, "cleaning")
        await self.set_task(coordinator, "on")

    def area_calls(self, coordinator: Any) -> list[list[str]]:
        return [
            call[2]["cleaning_area_id"]
            for call in coordinator.hass.services.calls
            if call[1] == "clean_area"
        ]

    async def test_heavy_mode_sends_every_room_as_one_single_pass(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen", "bedroom"},
            current="living_room",
            room_config=self.heavy_rooms(),
        )
        await coordinator.async_set_heavy_mode(True)
        await coordinator.async_start()

        # The vacuum may ignore app_segment_clean's repeat, so the first
        # pass covers all rooms and later passes are separate commands.
        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        self.assertEqual(
            self.area_calls(coordinator), [["living_room", "kitchen", "bedroom"]]
        )
        self.assertTrue(coordinator._state.has_next_batch)
        self.assertTrue(coordinator.heavy_mode)

    async def test_single_room_runs_its_second_pass_after_the_task_ends(
        self,
    ) -> None:
        self.with_task_sensor()
        configured = self.heavy_rooms()
        configured[1]["heavy_passes"] = 2
        coordinator = self.make_coordinator(
            selected={"kitchen"}, current="bedroom", room_config=configured
        )
        coordinator._refresh_task_sensor()
        await coordinator.async_set_heavy_mode(True)
        await coordinator.async_start()
        await self.begin_task(coordinator)
        await self.move(coordinator, "kitchen")

        # Mid-pass mop wash: the task sensor stays on, nothing is resent.
        await self.set_activity(coordinator, "returning")
        await self.set_activity(coordinator, "docked")
        await self.set_activity(coordinator, "cleaning")
        self.assertEqual(len(coordinator.hass.services.calls), 1)

        # Pass 1 ends; leaving the room on the way home is not progress.
        await self.set_activity(coordinator, "returning")
        await self.move(coordinator, "bedroom")
        await self.set_activity(coordinator, "docked")
        self.assertTrue(coordinator.is_room_on("kitchen"))
        await self.set_task(coordinator, "off")

        self.assertEqual(self.area_calls(coordinator), [["kitchen"], ["kitchen"]])
        self.assertTrue(coordinator.is_active)
        self.assertTrue(coordinator.is_room_on("kitchen"))
        self.assertFalse(coordinator._state.has_next_batch)

        # Pass 2 ends: the run is over, no third command.
        await self.begin_task(coordinator)
        await self.move(coordinator, "kitchen")
        await self.finish_task(coordinator)
        self.assertFalse(coordinator.is_active)
        self.assertFalse(coordinator.is_room_on("kitchen"))
        self.assertEqual(len(coordinator.hass.services.calls), 2)

    async def test_pass_rounds_follow_each_rooms_pass_count(self) -> None:
        self.with_task_sensor()
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen", "bedroom"},
            current="bedroom",
            room_config=self.heavy_rooms(),
        )
        coordinator._refresh_task_sensor()
        await coordinator.async_set_heavy_mode(True)
        await coordinator.async_start()
        self.assertEqual(
            self.area_calls(coordinator), [["bedroom", "living_room", "kitchen"]]
        )

        # Round 1: rooms that owe passes stay armed, kitchen (1x) is done.
        await self.begin_task(coordinator)
        await self.move(coordinator, "living")
        await self.move(coordinator, "kitchen")
        self.assertTrue(coordinator.is_room_on("bedroom"))
        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertEqual(
            self.service_names(coordinator), ["clean_area"]
        )  # no pause/resend mid-task
        await self.finish_task(coordinator)
        self.assertFalse(coordinator.is_room_on("kitchen"))
        self.assertEqual(
            self.area_calls(coordinator)[-1], ["bedroom", "living_room"]
        )

        # Round 2: living_room (2x) is done, bedroom (3x) needs one more.
        await self.begin_task(coordinator)
        await self.move(coordinator, "bedroom")
        await self.move(coordinator, "living")
        await self.finish_task(coordinator)
        self.assertFalse(coordinator.is_room_on("living_room"))
        self.assertEqual(self.area_calls(coordinator)[-1], ["bedroom"])

        # Round 3 ends the run.
        await self.begin_task(coordinator)
        await self.move(coordinator, "bedroom")
        await self.finish_task(coordinator)
        self.assertFalse(coordinator.is_active)
        self.assertFalse(coordinator.is_room_on("bedroom"))
        self.assertEqual(len(coordinator.hass.services.calls), 3)

    async def test_heavy_mode_toggle_mid_run_only_changes_future_passes(
        self,
    ) -> None:
        self.with_task_sensor()
        configured = self.heavy_rooms()
        coordinator = self.make_coordinator(
            selected={"living_room"}, current="bedroom", room_config=configured
        )
        coordinator._refresh_task_sensor()
        await coordinator.async_start()
        await self.begin_task(coordinator)
        self.assertFalse(coordinator._state.has_next_batch)

        await coordinator.async_set_heavy_mode(True)
        self.assertIsNone(coordinator._resend_task)
        self.assertTrue(coordinator._state.has_next_batch)
        await coordinator.async_set_heavy_mode(False)
        self.assertFalse(coordinator._state.has_next_batch)
        await coordinator.async_set_heavy_mode(True)

        await self.finish_task(coordinator)
        self.assertEqual(
            self.area_calls(coordinator), [["living_room"], ["living_room"]]
        )

    async def test_disabling_heavy_mode_drops_pending_passes(self) -> None:
        self.with_task_sensor()
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            room_config=self.heavy_rooms(),
        )
        coordinator._refresh_task_sensor()
        await coordinator.async_set_heavy_mode(True)
        await coordinator.async_start()
        await self.begin_task(coordinator)
        await self.move(coordinator, "kitchen")
        self.assertTrue(coordinator.is_room_on("living_room"))

        await coordinator.async_set_heavy_mode(False)
        self.assertFalse(coordinator.is_room_on("living_room"))
        await self.finish_task(coordinator)
        self.assertFalse(coordinator.is_active)
        self.assertEqual(len(coordinator.hass.services.calls), 1)

    async def test_fallback_segments_use_a_single_pass(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            room_config=self.heavy_rooms(),
        )
        coordinator.hass.services.fail(
            "vacuum", "clean_area", HomeAssistantError("unsupported")
        )
        coordinator._derived.area_to_segments["living_room"] = ["0_3"]
        await coordinator.async_set_heavy_mode(True)
        await coordinator.async_start()

        self.assertEqual(
            coordinator.hass.services.calls[-1][2]["params"],
            [{"segments": [16, 3, 17], "repeat": 1}],
        )
        self.assertTrue(coordinator._state.has_next_batch)

    async def test_normal_mode_keeps_the_native_area_service(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            room_config=self.heavy_rooms(),
        )

        await coordinator.async_start()

        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        self.assertEqual(
            coordinator.hass.services.calls[-1][2]["cleaning_area_id"],
            ["living_room", "kitchen"],
        )
        self.assertFalse(coordinator._state.has_next_batch)

    async def test_no_task_sensor_runs_next_pass_after_dock_grace(self) -> None:
        coordinator_module.DOCK_TRIP_GRACE_SECONDS = 0
        coordinator = self.make_coordinator(
            selected={"living_room"},
            current="bedroom",
            room_config=self.heavy_rooms(),
        )
        await coordinator.async_set_heavy_mode(True)
        await coordinator.async_start()
        await self.set_activity(coordinator, "cleaning")
        await self.move(coordinator, "living")
        await self.set_activity(coordinator, "returning")
        await self.set_activity(coordinator, "docked")
        timer = coordinator._dock_timer
        self.assertIsNotNone(timer)
        await asyncio.wait_for(timer, timeout=0.5)
        if coordinator._background_tasks:
            await asyncio.gather(*tuple(coordinator._background_tasks))

        self.assertEqual(
            self.area_calls(coordinator), [["living_room"], ["living_room"]]
        )
        self.assertTrue(coordinator.is_active)

    async def test_heavy_mode_immediate_abort_without_starting_does_not_advance(
        self,
    ) -> None:
        self.with_task_sensor()
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="bedroom",
            activity="docked",
            room_config=self.heavy_rooms(),
        )
        coordinator._refresh_task_sensor()
        await coordinator.async_set_heavy_mode(True)
        await coordinator.async_start()
        await self.set_activity(coordinator, "cleaning")

        # Vacuum returns immediately while task sensor never turned on and
        # no room was ever entered: end the run instead of looping.
        await self.set_activity(coordinator, "returning")
        self.assertFalse(coordinator.is_active)
        self.assertEqual(len(coordinator.hass.services.calls), 1)

    async def start_tracked_run(self, current, *others, heavy=False):
        self.with_task_sensor()
        coordinator = self.make_coordinator(
            selected={current, *others}, current=current, room_config=self.heavy_rooms()
        )
        coordinator._refresh_task_sensor()
        await coordinator.async_set_heavy_mode(heavy)
        await coordinator.async_start()
        await self.begin_task(coordinator)
        return coordinator

    async def test_skip_last_room_starts_pending_pass(self) -> None:
        coordinator = await self.start_tracked_run("living_room", "kitchen", heavy=True)
        await self.move(coordinator, "kitchen")
        await coordinator.async_skip()
        self.assertEqual(self.area_calls(coordinator)[-1], ["living_room"])
        self.assertNotIn("return_to_base", self.service_names(coordinator))
        await self.finish_task(coordinator)
        self.assertFalse(coordinator.is_active)

    async def test_add_room_without_another_tracker_boundary(self) -> None:
        coordinator = await self.start_tracked_run("living_room")
        await coordinator.handle_room_switch("kitchen", True)
        await self.finish_task(coordinator)
        self.assertEqual(self.area_calls(coordinator), [["living_room"], ["kitchen"]])
        self.assertTrue(coordinator.is_room_on("kitchen"))

    async def test_dock_before_debounced_replacement_keeps_added_room(self) -> None:
        coordinator = await self.start_tracked_run("living_room")
        await coordinator.handle_room_switch("kitchen", True)
        await self.move(coordinator, "bedroom")
        await self.finish_task(coordinator)
        self.assertEqual(self.area_calls(coordinator), [["living_room"], ["kitchen"]])

    async def test_final_room_recorded_without_tracker_exit(self) -> None:
        coordinator = await self.start_tracked_run("kitchen")
        await self.finish_task(coordinator)
        self.assertIn("kitchen", coordinator._state.last_cleaned)
        self.assertFalse(coordinator.is_active)

    async def test_duplicate_task_end_only_advances_one_pass(self) -> None:
        coordinator = await self.start_tracked_run("bedroom", heavy=True)
        await self.set_activity(coordinator, "returning")
        off = FakeState("off")
        self.hass.states["binary_sensor.test_cleaning"] = off
        for old in ("on", "off"):
            coordinator._async_task_sensor_changed(
                Event({"old_state": FakeState(old), "new_state": off})
            )
        await asyncio.gather(*tuple(coordinator._background_tasks))
        self.assertEqual(self.area_calls(coordinator), [["bedroom"], ["bedroom"]])
        self.assertTrue(coordinator._state.has_next_batch)

    async def test_heavy_mode_is_persisted(self) -> None:
        coordinator = self.make_coordinator(selected={"living_room"})

        await coordinator.async_set_heavy_mode(True)
        await coordinator._async_save_now()

        self.assertTrue(coordinator._store.saved[-1][2])


class AsyncLifecycleTests(CoordinatorTestCase):
    async def test_failed_pause_does_not_cancel_existing_resend(self) -> None:
        coordinator_module.RESEND_DEBOUNCE_SECONDS = 0.05
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"},
            current="living_room",
            activity="cleaning",
        )
        await coordinator.async_start()
        coordinator._state.set_room("bedroom", True)
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("kitchen")})
        )
        task = coordinator._resend_task
        assert task is not None
        coordinator.hass.services.fail(
            "vacuum", "pause", HomeAssistantError("pause failed")
        )

        with self.assertRaises(HomeAssistantError):
            await coordinator.async_skip()

        self.assertIs(coordinator._resend_task, task)
        self.assertFalse(task.done())
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("unknown")})
        )

    async def test_failed_skip_replacement_is_retried(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )
        clean_calls = 0

        async def fail_second_clean(*args, **kwargs):
            nonlocal clean_calls
            clean_calls += 1
            if clean_calls == 2:
                raise HomeAssistantError("temporary failure")

        coordinator.hass.services.handle("vacuum", "clean_area", fail_second_clean)
        await coordinator.async_start()
        coordinator._state.initialize_activity("paused")

        with self.assertRaises(HomeAssistantError):
            await coordinator.async_skip()
        await asyncio.sleep(0.01)

        self.assertEqual(clean_calls, 3)
        self.assertEqual(
            coordinator.hass.services.calls[-1][2]["cleaning_area_id"],
            ["kitchen"],
        )
        self.assertFalse(coordinator._state.resend_pending)

    async def test_exhausted_return_failure_is_retried_after_tracker_loss(
        self,
    ) -> None:
        coordinator_module.RESEND_DEBOUNCE_SECONDS = 0.02
        coordinator = self.make_coordinator(
            selected={"living_room"},
            current="living_room",
            activity="cleaning",
        )
        await coordinator.async_start()
        return_calls = 0

        async def fail_first_return(*args, **kwargs):
            nonlocal return_calls
            return_calls += 1
            if return_calls == 1:
                raise HomeAssistantError("temporary failure")

        coordinator.hass.services.handle(
            "vacuum", "return_to_base", fail_first_return
        )
        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("kitchen")})
        )
        for _ in range(20):
            if return_calls:
                break
            await asyncio.sleep(0.001)
        self.assertEqual(return_calls, 1)

        await coordinator._async_tracker_changed(
            Event({"new_state": FakeState("unknown")})
        )
        await asyncio.sleep(0.03)

        self.assertEqual(return_calls, 2)
        self.assertTrue(coordinator.is_return_pending)

    async def test_unload_cancels_blocked_action(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room"}, current="living_room"
        )
        entered = asyncio.Event()

        async def blocked_clean(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        coordinator.hass.services.handle("vacuum", "clean_area", blocked_clean)
        start_task = asyncio.create_task(coordinator.async_start())
        await entered.wait()

        await asyncio.wait_for(coordinator.async_unload(), timeout=0.2)

        with self.assertRaises(asyncio.CancelledError):
            await start_task
        self.assertEqual(self.service_names(coordinator), ["clean_area"])

    async def test_return_failure_leaves_run_retryable(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )
        await coordinator.async_start()
        coordinator.hass.services.fail(
            "vacuum", "return_to_base", HomeAssistantError("offline")
        )

        with self.assertRaises(HomeAssistantError):
            await coordinator.async_return_home()

        self.assertTrue(coordinator.is_active)
        self.assertTrue(coordinator.is_room_on("living_room"))
        self.assertTrue(coordinator.is_room_on("kitchen"))

    async def test_return_is_serialized_after_inflight_start(self) -> None:
        coordinator = self.make_coordinator(
            selected={"living_room", "kitchen"}, current="living_room"
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_clean(*args, **kwargs):
            entered.set()
            await release.wait()

        coordinator.hass.services.handle("vacuum", "clean_area", slow_clean)
        start_task = asyncio.create_task(coordinator.async_start())
        await entered.wait()
        return_task = asyncio.create_task(coordinator.async_return_home())
        await asyncio.sleep(0)

        self.assertEqual(self.service_names(coordinator), ["clean_area"])
        release.set()
        await asyncio.gather(start_task, return_task)

        self.assertEqual(
            self.service_names(coordinator), ["clean_area", "return_to_base"]
        )


if __name__ == "__main__":
    unittest.main()
