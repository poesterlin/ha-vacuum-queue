"""Room switch entities."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import VacuumQueueCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create one switch per configured room."""
    coordinator: VacuumQueueCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SwitchEntity] = [
        VacuumQueueRoomSwitch(coordinator, area_id, order)
        for order, area_id in enumerate(coordinator.room_ids)
    ]
    entities.append(VacuumQueueHeavyModeSwitch(coordinator))
    async_add_entities(entities)


class VacuumQueueRoomSwitch(SwitchEntity):
    """A switch that represents whether a room is queued."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, coordinator: VacuumQueueCoordinator, area_id: str, order: int = 0
    ) -> None:
        self._coordinator = coordinator
        self._area_id = area_id
        self._order = order
        self._attr_unique_id = f"{coordinator.entry_id}_{area_id}"
        self._attr_name = coordinator.room_name(area_id)
        self._attr_icon = self._room_icon()

    def _room_icon(self) -> str:
        """Return the configured area icon, with a room fallback."""
        return self._coordinator.room_icon(self._area_id) or "mdi:home-floor-1"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._coordinator.entry_id)},
            name=f"Vacuum Queue ({self._coordinator.vacuum_entity_id})",
            manufacturer="Vacuum Queue",
        )

    @property
    def is_on(self) -> bool:
        return self._coordinator.is_room_on(self._area_id)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Expose configuration order and room name to dashboards."""
        passes, fan_speed = self._coordinator.room_heavy_profile(self._area_id)
        return {
            "queue_order": self._order,
            "room_name": self._coordinator.room_name(self._area_id),
            "heavy_passes": passes,
            "heavy_fan_speed": fan_speed,
        }

    async def async_turn_on(self, **kwargs: object) -> None:
        await self._coordinator.handle_room_switch(self._area_id, True)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self._coordinator.handle_room_switch(self._area_id, False)

    @callback
    def _changed(self) -> None:
        self._attr_icon = self._room_icon()
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._coordinator.async_add_listener(self._changed))


class VacuumQueueHeavyModeSwitch(SwitchEntity):
    """A switch that runs selected rooms with their heavy profiles."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = "Heavy mode"
    _attr_icon = "mdi:weight-lifter"

    def __init__(self, coordinator: VacuumQueueCoordinator) -> None:
        self._coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry_id}_heavy_mode"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._coordinator.entry_id)},
            name=f"Vacuum Queue ({self._coordinator.vacuum_entity_id})",
            manufacturer="Vacuum Queue",
        )

    @property
    def is_on(self) -> bool:
        return self._coordinator.heavy_mode

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Let cards and dashboards tell this switch apart from room switches."""
        return {
            "mode_switch": True,
            "heavy_mode": self._coordinator.heavy_mode,
        }

    async def async_turn_on(self, **kwargs: object) -> None:
        await self._coordinator.async_set_heavy_mode(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self._coordinator.async_set_heavy_mode(False)

    @callback
    def _changed(self) -> None:
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._coordinator.async_add_listener(self._changed))
