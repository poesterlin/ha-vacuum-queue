"""Fixtures for tests against a real Home Assistant core."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.vacuum_queue.const import DOMAIN
from helpers import TASK_SENSOR, TRACKER, VACUUM



@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Load integrations from custom_components.

    ``frontend`` needs the separate hass_frontend package, which these tests
    don't exercise; Lovelace resource registration is tested directly.
    """
    hass.config.components.add("frontend")



@pytest.fixture
async def areas(hass: HomeAssistant) -> dict[str, str]:
    """Create two areas and return name -> area ID."""
    registry = ar.async_get(hass)
    return {
        name: registry.async_create(name).id for name in ("Kitchen", "Küche Bad")
    }


@pytest.fixture
def vacuum_calls(hass: HomeAssistant) -> list[ServiceCall]:
    """Record vacuum service calls instead of talking to a device."""
    calls: list[ServiceCall] = []

    async def record(call: ServiceCall) -> None:
        calls.append(call)

    for service in ("clean_area", "return_to_base", "pause", "send_command"):
        hass.services.async_register("vacuum", service, record)
    return calls


@pytest.fixture
def room_config(areas: dict[str, str]) -> list[dict[str, Any]]:
    return [
        {
            "area_id": areas["Kitchen"],
            "name": "Kitchen",
            "match_values": ["kitchen"],
            "segment_ids": [16],
            "heavy_passes": 2,
        },
        {
            "area_id": areas["Küche Bad"],
            "name": "Küche Bad",
            "match_values": ["bath"],
            "segment_ids": [17],
            "heavy_passes": 3,
        },
    ]


@pytest.fixture
async def setup_frontend(hass: HomeAssistant) -> None:
    """Set up the integration's frontend dependencies in storage mode."""
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "lovelace", {})


@pytest.fixture
def roborock_task_sensor(hass: HomeAssistant) -> str:
    """Register the vacuum like Roborock does, with its "Cleaning" sensor."""
    roborock = MockConfigEntry(domain="roborock")
    roborock.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=roborock.entry_id, identifiers={("roborock", "duid")}
    )
    registry = er.async_get(hass)
    vacuum = registry.async_get_or_create(
        "vacuum", "roborock", "duid", device_id=device.id, suggested_object_id="robo"
    )
    sensor = registry.async_get_or_create(
        "binary_sensor",
        "roborock",
        "in_cleaning_duid",
        device_id=device.id,
        suggested_object_id="robo_cleaning",
        translation_key="in_cleaning",
    )
    assert (vacuum.entity_id, sensor.entity_id) == (VACUUM, TASK_SENSOR)
    hass.states.async_set(TASK_SENSOR, "off")
    return TASK_SENSOR


@pytest.fixture
async def roborock_entry(
    hass: HomeAssistant, roborock_task_sensor: str, entry_factory
) -> MockConfigEntry:
    """Set up one Vacuum Queue entry for a vacuum with a task sensor."""
    return await entry_factory()


@pytest.fixture
async def entry(entry_factory) -> MockConfigEntry:
    """Set up one Vacuum Queue entry."""
    return await entry_factory()


@pytest.fixture
def entry_factory(
    hass: HomeAssistant,
    room_config: list[dict[str, Any]],
    setup_frontend: None,
    vacuum_calls: list[ServiceCall],
):
    async def create() -> MockConfigEntry:
        return await _setup_entry(hass, room_config)

    return create


async def _setup_entry(
    hass: HomeAssistant, room_config: list[dict[str, Any]]
) -> MockConfigEntry:
    hass.states.async_set(VACUUM, "docked")
    hass.states.async_set(TRACKER, "unknown")
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=VACUUM,
        title=VACUUM,
        data={
            "vacuum_entity_id": VACUUM,
            "tracker_entity_id": TRACKER,
            "rooms": room_config,
        },
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry
