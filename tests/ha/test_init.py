"""Setup, services, entities, and frontend registration against real HA."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.vacuum_queue import CARD_PATH, CARD_URL
from custom_components.vacuum_queue.const import DOMAIN

from helpers import TASK_SENSOR, TRACKER, VACUUM


def _entity_ids(hass: HomeAssistant, entry: MockConfigEntry, domain: str) -> list[str]:
    return sorted(
        entity.entity_id
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if entity.domain == domain
    )


def _is_heavy_switch(hass: HomeAssistant, entity_id: str) -> bool:
    state = hass.states.get(entity_id)
    return bool(state and state.attributes.get("mode_switch"))


def _button(hass: HomeAssistant, entry: MockConfigEntry, action: str) -> str:
    return next(
        entity_id
        for entity_id in _entity_ids(hass, entry, "button")
        if entity_id.endswith(f"_{action}")
    )


def _room_switches(hass: HomeAssistant, entry: MockConfigEntry) -> list[str]:
    """Return room switches, excluding the heavy-mode switch."""
    return [
        entity_id
        for entity_id in _entity_ids(hass, entry, "switch")
        if not _is_heavy_switch(hass, entity_id)
    ]


def _heavy_switch(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    return next(
        entity_id
        for entity_id in _entity_ids(hass, entry, "switch")
        if _is_heavy_switch(hass, entity_id)
    )


async def test_setup_creates_entities_and_unloads(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    switches = _entity_ids(hass, entry, "switch")
    buttons = _entity_ids(hass, entry, "button")
    assert len(switches) == 3
    assert len(_room_switches(hass, entry)) == 2
    assert len(buttons) == 3
    for entity_id in switches:
        assert hass.states.get(entity_id).state == "off"
    heavy = _heavy_switch(hass, entry)
    assert hass.states.get(heavy).attributes["heavy_mode"] is False
    skip = next(b for b in buttons if b.endswith("skip"))
    assert hass.states.get(skip).attributes["queue_active"] is False

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_switches_persist_across_reload(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    room = _room_switches(hass, entry)[0]
    heavy = _heavy_switch(hass, entry)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": [room, heavy]}, blocking=True
    )
    assert hass.states.get(room).state == "on"
    assert hass.states.get(heavy).state == "on"

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(room).state == "on"
    assert hass.states.get(heavy).state == "on"


async def test_start_service_dispatches_and_home_flushes(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    vacuum_calls: list[ServiceCall],
    areas: dict[str, str],
) -> None:
    switches = _room_switches(hass, entry)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switches}, blocking=True
    )
    hass.states.async_set(TRACKER, "bath")
    await hass.async_block_till_done()

    await hass.services.async_call(
        DOMAIN, "start", {"vacuum_entity_id": VACUUM}, blocking=True
    )
    clean = [c for c in vacuum_calls if c.service == "clean_area"]
    assert len(clean) == 1
    # The tracker's current room goes first.
    assert clean[0].data["cleaning_area_id"][0] == areas["Küche Bad"]
    assert set(clean[0].data["cleaning_area_id"]) == set(areas.values())

    hass.states.async_set(VACUUM, "cleaning")
    await hass.async_block_till_done()
    # Without a task sensor, a return mid-run is a dock trip (mop wash,
    # recharge) and keeps the queue.
    hass.states.async_set(VACUUM, "returning")
    await hass.async_block_till_done()
    for entity_id in switches:
        assert hass.states.get(entity_id).state == "on"
    skip = _button(hass, entry, "skip")
    assert hass.states.get(skip).attributes["dock_trip"] is True
    assert hass.states.get(skip).attributes["task_sensor"] is None


async def test_roborock_dock_trip_waits_for_cleaning_sensor(
    hass: HomeAssistant,
    roborock_entry: MockConfigEntry,
    vacuum_calls: list[ServiceCall],
) -> None:
    entry = roborock_entry
    switches = _room_switches(hass, entry)
    skip = _button(hass, entry, "skip")
    assert hass.states.get(skip).attributes["task_sensor"] == TASK_SENSOR
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switches}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN, "start", {"vacuum_entity_id": VACUUM}, blocking=True
    )
    hass.states.async_set(TASK_SENSOR, "on")
    hass.states.async_set(VACUUM, "cleaning")
    await hass.async_block_till_done()

    # Going to wash the mop: Roborock reports returning, then docked.
    hass.states.async_set(VACUUM, "returning")
    hass.states.async_set(VACUUM, "docked")
    await hass.async_block_till_done()
    assert hass.states.get(skip).attributes["dock_trip"] is True
    assert all(hass.states.get(s).state == "on" for s in switches)

    hass.states.async_set(VACUUM, "cleaning")
    await hass.async_block_till_done()
    assert hass.states.get(skip).attributes["dock_trip"] is False
    assert hass.states.get(skip).attributes["queue_active"] is True

    # Task finished: the sensor turns off while heading home.
    hass.states.async_set(VACUUM, "returning")
    await hass.async_block_till_done()
    assert all(hass.states.get(s).state == "on" for s in switches)
    hass.states.async_set(TASK_SENSOR, "off")
    await hass.async_block_till_done()
    assert all(hass.states.get(s).state == "off" for s in switches)
    assert hass.states.get(skip).attributes["queue_active"] is False


async def test_heavy_mode_runs_each_pass_as_its_own_task(
    hass: HomeAssistant,
    roborock_entry: MockConfigEntry,
    room_config: list[dict[str, Any]],
    vacuum_calls: list[ServiceCall],
) -> None:
    entry = roborock_entry
    kitchen, bath = (room["area_id"] for room in room_config)  # 2x and 3x
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": _room_switches(hass, entry)},
        blocking=True,
    )
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": _heavy_switch(hass, entry)},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN, "start", {"vacuum_entity_id": VACUUM}, blocking=True
    )

    async def run_task(*rooms: str) -> None:
        hass.states.async_set(VACUUM, "cleaning")
        hass.states.async_set(TASK_SENSOR, "on")
        await hass.async_block_till_done()
        for tracker_value in rooms:
            hass.states.async_set(TRACKER, tracker_value)
            await hass.async_block_till_done()
        hass.states.async_set(VACUUM, "returning")
        await hass.async_block_till_done()
        hass.states.async_set(TRACKER, "library")  # the dock's room
        hass.states.async_set(VACUUM, "docked")
        await hass.async_block_till_done()
        hass.states.async_set(TASK_SENSOR, "off")
        await hass.async_block_till_done()

    # Some Roborock setups ignore app_segment_clean's repeat, so every pass is
    # a separate single-pass command sent once the vacuum ends its task.
    def area_calls() -> list[list[str]]:
        assert {c.service for c in vacuum_calls} == {"clean_area"}
        return [c.data["cleaning_area_id"] for c in vacuum_calls]

    assert area_calls() == [[kitchen, bath]]
    await run_task("kitchen", "bath")
    assert area_calls() == [[kitchen, bath], [kitchen, bath]]
    await run_task("kitchen", "bath")
    assert area_calls() == [[kitchen, bath], [kitchen, bath], [bath]]
    await run_task("bath")
    assert len(vacuum_calls) == 3
    assert all(
        hass.states.get(s).state == "off" for s in _room_switches(hass, entry)
    )
    assert hass.states.get(_button(hass, entry, "skip")).attributes[
        "queue_active"
    ] is False


async def test_service_for_unknown_vacuum_raises(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "start", {"vacuum_entity_id": "vacuum.other"}, blocking=True
        )


async def test_abandoned_return_unblocks_start(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    vacuum_calls: list[ServiceCall],
) -> None:
    switches = _room_switches(hass, entry)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switches}, blocking=True
    )
    hass.states.async_set(VACUUM, "cleaning")
    await hass.async_block_till_done()
    await hass.services.async_call(
        DOMAIN, "start", {"vacuum_entity_id": VACUUM}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN, "return_home", {"vacuum_entity_id": VACUUM}, blocking=True
    )
    skip = next(b for b in _entity_ids(hass, entry, "button") if b.endswith("skip"))
    assert hass.states.get(skip).attributes["return_pending"] is True

    # The vacuum gives up on the way home instead of docking.
    hass.states.async_set(VACUUM, "idle")
    await hass.async_block_till_done()
    vacuum_calls.clear()
    await hass.services.async_call(
        DOMAIN, "start", {"vacuum_entity_id": VACUUM}, blocking=True
    )
    assert [c.service for c in vacuum_calls] == ["clean_area"]


async def test_websocket_list(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client
) -> None:
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": f"{DOMAIN}/list"})
    msg = await client.receive_json()
    assert msg["success"]
    [queue] = msg["result"]
    assert queue["vacuum_entity_id"] == VACUUM
    assert queue["device_id"]
    assert len(queue["switches"]) == 3
    assert len(queue["buttons"]) == 3


async def _resource_urls(hass: HomeAssistant) -> list[str]:
    resources = hass.data["lovelace"].resources
    await resources.async_get_info()
    return [item["url"] for item in resources.async_items()]


@pytest.mark.parametrize("stored_url", [None, f"{CARD_PATH}?v=0.0.1", CARD_URL])
async def test_lovelace_resource_is_registered_once(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    room_config: list[dict[str, Any]],
    vacuum_calls: list[ServiceCall],
    stored_url: str | None,
) -> None:
    # Simulate a restart: the resource from a previous run is only on disk.
    items = [{"id": "other", "res_type": "module", "url": "/local/x.js"}]
    if stored_url:
        items.append({"id": "vq", "res_type": "module", "url": stored_url})
    hass_storage["lovelace_resources"] = {
        "version": 1,
        "minor_version": 1,
        "key": "lovelace_resources",
        "data": {"items": items},
    }
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "lovelace", {})
    hass.states.async_set(VACUUM, "docked")
    MockConfigEntry(
        domain=DOMAIN,
        unique_id=VACUUM,
        data={
            "vacuum_entity_id": VACUUM,
            "tracker_entity_id": TRACKER,
            "rooms": room_config,
        },
    ).add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    urls = await _resource_urls(hass)
    assert "/local/x.js" in urls
    assert [url for url in urls if url.startswith(CARD_PATH)] == [CARD_URL]


async def test_disabled_entity_does_not_receive_updates(
    hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    switches = _room_switches(hass, entry)
    er.async_get(hass).async_update_entity(
        switches[0], disabled_by=er.RegistryEntryDisabler.USER
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(switches[0]) is None

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switches[1]}, blocking=True
    )
    assert hass.states.get(switches[1]).state == "on"
    assert "listener failed" not in caplog.text


async def test_run_logs_robot_report(
    hass: HomeAssistant,
    roborock_task_sensor: str,
    entry_factory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Dispatch and run end log the robot's own time, area and modes."""
    registry = er.async_get(hass)
    device_id = registry.async_get(VACUUM).device_id
    report = {
        ("sensor", "cleaning_time"): ("robo_cleaning_time", "5.2", "min"),
        ("sensor", "cleaning_area"): ("robo_cleaning_area", "7.5", "m²"),
        ("select", "mop_mode"): ("robo_mop_mode", "custom", None),
    }
    for (domain, key), (object_id, value, unit) in report.items():
        created = registry.async_get_or_create(
            domain,
            "roborock",
            f"{key}_duid",
            device_id=device_id,
            suggested_object_id=object_id,
            translation_key=key,
        )
        hass.states.async_set(
            created.entity_id, value, {"unit_of_measurement": unit} if unit else {}
        )
    caplog.set_level("DEBUG", logger="custom_components.vacuum_queue")
    entry = await entry_factory()
    hass.states.async_set(VACUUM, "docked", {"fan_speed": "max"})
    await hass.async_block_till_done()

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": _room_switches(hass, entry)}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN, "start", {"vacuum_entity_id": VACUUM}, blocking=True
    )
    accepted = next(r for r in caplog.records if "accepted; robot:" in r.getMessage())
    assert (
        "robot: fan_speed='max' cleaning_time='5.2 min' "
        "cleaning_area='7.5 m²' mop_mode='custom';"
    ) in accepted.getMessage()

    hass.states.async_set(TASK_SENSOR, "on")
    hass.states.async_set(VACUUM, "cleaning", {"fan_speed": "max"})
    await hass.async_block_till_done()
    hass.states.async_set("sensor.robo_cleaning_time", "11.0", {"unit_of_measurement": "min"})
    hass.states.async_set(VACUUM, "returning", {"fan_speed": "max"})
    hass.states.async_set(VACUUM, "docked", {"fan_speed": "max"})
    hass.states.async_set(TASK_SENSOR, "off")
    await hass.async_block_till_done()
    ended = next(r for r in caplog.records if "ended the run" in r.getMessage())
    assert "cleaning_time='11.0 min'" in ended.getMessage()
