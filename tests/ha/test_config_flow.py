"""Config and options flows against real HA."""

from __future__ import annotations

from typing import Any

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.vacuum_queue.const import DOMAIN
from custom_components.vacuum_queue.mapping import async_derive_mapping, slugify

from helpers import TRACKER, VACUUM


def _register_vacuum(
    hass: HomeAssistant, area_mapping: dict[str, list[str]], segments: list[dict]
) -> None:
    registry = er.async_get(hass)
    entry = registry.async_get_or_create(
        "vacuum", "test", "robo", suggested_object_id="robo"
    )
    assert entry.entity_id == VACUUM
    registry.async_update_entity_options(
        VACUUM,
        "vacuum",
        {"area_mapping": area_mapping, "last_seen_segments": segments},
    )


async def _start_user_flow(hass: HomeAssistant, area_ids: list[str]) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    return await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "vacuum_entity_id": VACUUM,
            "tracker_entity_id": TRACKER,
            "area_ids": area_ids,
        },
    )


def test_slugify() -> None:
    assert slugify("Küche Bad") == "kuche_bad"
    assert slugify("Straße") == "strasse"
    assert slugify("  Living Room #2 ") == "living_room_2"


async def test_derive_mapping(hass: HomeAssistant, areas: dict[str, str]) -> None:
    kitchen = areas["Kitchen"]
    _register_vacuum(
        hass,
        {kitchen: ["16", "18"]},
        [
            {"id": 16, "name": "Kitchen", "group": None},
            {"id": "18", "name": "Kitchen", "group": None},
            {"id": "99", "name": "Unmapped"},
        ],
    )
    derived = async_derive_mapping(hass, VACUUM)
    assert derived.area_to_segments == {kitchen: ["16", "18"]}
    assert derived.value_to_area == {"16": kitchen, "kitchen": kitchen, "18": kitchen}
    assert derived.covers([kitchen])
    assert not derived.covers([kitchen, areas["Küche Bad"]])
    assert async_derive_mapping(hass, "vacuum.missing").value_to_area == {}


async def test_user_flow_derived_skips_room_step(
    hass: HomeAssistant, areas: dict[str, str]
) -> None:
    kitchen = areas["Kitchen"]
    _register_vacuum(hass, {kitchen: ["16"]}, [{"id": "16", "name": "Kitchen"}])
    result = await _start_user_flow(hass, [kitchen])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == VACUUM
    [room] = result["data"]["rooms"]
    assert room["area_id"] == kitchen
    assert "16" in room["match_values"]


async def test_user_flow_manual_rooms(
    hass: HomeAssistant, areas: dict[str, str]
) -> None:
    kitchen, bath = areas["Kitchen"], areas["Küche Bad"]
    result = await _start_user_flow(hass, [kitchen, bath])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "rooms"

    user_input = {
        f"match_{kitchen}": "kitchen, küche",
        f"segments_{kitchen}": "16",
        f"match_{bath}": "bath",
        f"segments_{bath}": "abc",
    }
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_segments"}

    user_input[f"segments_{bath}"] = "17, 18"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    rooms = {room["area_id"]: room for room in result["data"]["rooms"]}
    assert rooms[kitchen]["match_values"] == ["kitchen", "küche"]
    assert rooms[bath]["segment_ids"] == [17, 18]
    # Heavy profile defaults: two passes, suction left alone.
    assert rooms[kitchen]["heavy_passes"] == 2
    assert rooms[kitchen]["heavy_fan_speed"] == ""


async def test_user_flow_heavy_profile_is_validated(
    hass: HomeAssistant, areas: dict[str, str]
) -> None:
    kitchen = areas["Kitchen"]
    result = await _start_user_flow(hass, [kitchen])
    assert result["step_id"] == "rooms"

    user_input = {
        f"match_{kitchen}": "kitchen",
        f"segments_{kitchen}": "16",
        f"passes_{kitchen}": "0",
    }
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_passes"}

    user_input[f"passes_{kitchen}"] = "3"
    user_input[f"fan_{kitchen}"] = " 104 "
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    [room] = result["data"]["rooms"]
    assert room["heavy_passes"] == 3
    assert room["heavy_fan_speed"] == "104"


async def test_user_flow_requires_rooms_and_rejects_duplicates(
    hass: HomeAssistant, areas: dict[str, str]
) -> None:
    result = await _start_user_flow(hass, [])
    assert result["errors"] == {"area_ids": "no_rooms"}

    MockConfigEntry(domain=DOMAIN, unique_id=VACUUM).add_to_hass(hass)
    result = await _start_user_flow(hass, [areas["Kitchen"]])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_options_flow_vacuum_change_updates_unique_id(
    hass: HomeAssistant, areas: dict[str, str], room_config: list[dict]
) -> None:
    other = MockConfigEntry(
        domain=DOMAIN,
        unique_id="vacuum.taken",
        data={"vacuum_entity_id": "vacuum.taken", "tracker_entity_id": TRACKER},
    )
    other.add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=VACUUM,
        title=VACUUM,
        data={
            "vacuum_entity_id": VACUUM,
            "tracker_entity_id": TRACKER,
            "rooms": room_config,
        },
    )
    entry.add_to_hass(hass)
    kitchen = areas["Kitchen"]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "vacuum_entity_id": "vacuum.taken",
            "tracker_entity_id": TRACKER,
            "area_ids": [kitchen],
        },
    )
    assert result["errors"] == {"vacuum_entity_id": "already_configured"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "vacuum_entity_id": "vacuum.new",
            "tracker_entity_id": TRACKER,
            "area_ids": [kitchen],
        },
    )
    assert result["step_id"] == "rooms"
    # Existing match values are kept as defaults.
    defaults = {
        str(key): key.default() for key in result["data_schema"].schema
    }
    assert defaults[f"match_{kitchen}"] == "kitchen"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {f"match_{kitchen}": "kitchen"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.unique_id == "vacuum.new"
    assert entry.title == "vacuum.new"
    assert entry.options["vacuum_entity_id"] == "vacuum.new"
