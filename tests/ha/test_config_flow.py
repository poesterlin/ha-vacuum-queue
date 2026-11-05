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
    # Initial setup stores the heavy default and leaves profiles to options.
    assert rooms[kitchen]["heavy_passes"] == 2
    assert "heavy_fan_speed" not in rooms[kitchen]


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
    # Heavy mode is always the second page, even before the mapping form.
    assert result["step_id"] == "heavy"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {}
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


def _stack_entry(rooms: list[dict[str, Any]]) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=VACUUM,
        title=VACUUM,
        data={
            "vacuum_entity_id": VACUUM,
            "tracker_entity_id": TRACKER,
            "rooms": rooms,
        },
    )


async def test_options_flow_second_page_is_heavy_only(
    hass: HomeAssistant, areas: dict[str, str]
) -> None:
    kitchen, bath = areas["Kitchen"], areas["Küche Bad"]
    # A vacuum with its own area mapping needs no manual room fields.
    _register_vacuum(
        hass,
        {kitchen: ["16"], bath: ["17"]},
        [
            {"id": "16", "name": "Kitchen"},
            {"id": "17", "name": "Küche Bad"},
        ],
    )
    entry = _stack_entry(
        [
            {
                "area_id": kitchen,
                "name": "Kitchen",
                "match_values": ["kitchen"],
                "segment_ids": [],
                "heavy_passes": 3,
            },
            {
                "area_id": bath,
                "name": "Küche Bad",
                "match_values": ["bath"],
                "segment_ids": [],
                "heavy_passes": 2,
            },
        ]
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "vacuum_entity_id": VACUUM,
            "tracker_entity_id": TRACKER,
            "area_ids": [kitchen, bath],
        },
    )
    assert result["step_id"] == "heavy"
    schema = result["data_schema"].schema
    assert {str(key) for key in schema} == {"Kitchen", "Küche Bad"}
    defaults = {str(key): key.default() for key in schema}
    assert defaults["Kitchen"] == "3"
    assert defaults["Küche Bad"] == "2"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"Kitchen": "0"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "heavy"
    assert result["errors"] == {"base": "invalid_passes"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"Kitchen": "3", "Küche Bad": "1"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    profiles = {
        room["area_id"]: room["heavy_passes"]
        for room in entry.options["rooms"]
    }
    assert profiles == {kitchen: 3, bath: 1}
    # Mapping fields never appeared, and the derived segments are still used.
    assert all(room["segment_ids"] == [] for room in entry.options["rooms"])


async def test_options_flow_maps_after_heavy_when_needed(
    hass: HomeAssistant, areas: dict[str, str]
) -> None:
    kitchen = areas["Kitchen"]
    entry = _stack_entry(
        [
            {
                "area_id": kitchen,
                "name": "Kitchen",
                "match_values": [],
                "segment_ids": [],
                "heavy_passes": 2,
            }
        ]
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "vacuum_entity_id": VACUUM,
            "tracker_entity_id": TRACKER,
            "area_ids": [kitchen],
        },
    )
    assert result["step_id"] == "heavy"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"Kitchen": "3"}
    )
    assert result["step_id"] == "rooms"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            f"match_{kitchen}": "kitchen",
            f"segments_{kitchen}": "16, 18",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    [room] = entry.options["rooms"]
    assert room["heavy_passes"] == 3
    assert room["segment_ids"] == [16, 18]
