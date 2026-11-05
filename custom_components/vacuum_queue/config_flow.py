"""Config and options flows for Vacuum Queue."""

from __future__ import annotations

import re
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import selector

from .const import (
    CONF_AREA_ID,
    CONF_HEAVY_PASSES,
    CONF_MATCH_VALUES,
    CONF_ROOMS,
    CONF_SEGMENT_IDS,
    CONF_TRACKER_ENTITY,
    CONF_VACUUM_ENTITY,
    DEFAULT_HEAVY_PASSES,
    DOMAIN,
    MAX_HEAVY_PASSES,
)
from .mapping import DerivedMapping, async_derive_mapping, slugify

_AREA_IDS = "area_ids"
_MATCH_PREFIX = "match_"
_SEGMENT_PREFIX = "segments_"


class _RoomInputError(ValueError):
    """A room form error, carrying the translation key to show."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def _heavy_passes(raw: Any) -> int:
    """Parse a heavy pass count, falling back to the default when unset."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_HEAVY_PASSES
    try:
        number = float(raw)
    except (TypeError, ValueError):
        raise _RoomInputError("invalid_passes") from None
    if not number.is_integer() or not 1 <= int(number) <= MAX_HEAVY_PASSES:
        raise _RoomInputError("invalid_passes")
    return int(number)


def _stored_passes(room: dict[str, Any]) -> int:
    """Return a stored heavy pass count without raising on legacy data."""
    raw = room.get(CONF_HEAVY_PASSES)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_HEAVY_PASSES
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_HEAVY_PASSES
    if not number.is_integer() or int(number) < 1:
        return DEFAULT_HEAVY_PASSES
    return min(int(number), MAX_HEAVY_PASSES)


def _default_match_values(
    name: str, derived: DerivedMapping | None = None, area_id: str | None = None
) -> list[str]:
    """Suggest derived tracker values plus the displayed and ASCII variants."""
    values: list[str] = []
    if derived is not None and area_id:
        values.extend(derived.values_by_area.get(area_id, []))
    values.extend([name.casefold().strip(), slugify(name)])
    return list(dict.fromkeys(value for value in values if value))


def _as_list(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in re.split(r"[,\n]", value) if item.strip()]
    return [str(item).strip() for item in value if str(item).strip()]


def _area_ids(value: Any) -> list[str]:
    return list(dict.fromkeys(_as_list(value)))


def _needs_mapping(derived: DerivedMapping, area_ids: list[str]) -> bool:
    """Whether the vacuum cannot derive matching and segments for every area."""
    return any(
        not derived.values_by_area.get(area_id)
        or not derived.area_to_segments.get(area_id)
        for area_id in area_ids
    )


def _default_rooms(
    hass: HomeAssistant,
    area_ids: list[str],
    existing: dict[str, dict[str, Any]] | None = None,
    derived: DerivedMapping | None = None,
) -> list[dict[str, Any]]:
    """Build one room entry per selected area, keeping stored values.

    ``match_values`` and ``segment_ids`` come from the entry when present and
    from the vacuum's own mapping otherwise.  The heavy profile always has a
    value so the heavy step never has to guess.
    """
    registry = ar.async_get(hass)
    rooms: list[dict[str, Any]] = []
    for area_id in area_ids:
        area = registry.async_get_area(area_id)
        name = area.name if area else area_id
        old = (existing or {}).get(area_id, {})
        matches = old.get(CONF_MATCH_VALUES) or (
            derived.values_by_area.get(area_id, []) if derived else []
        )
        segments = old.get(CONF_SEGMENT_IDS) or []
        rooms.append(
            {
                CONF_AREA_ID: area_id,
                "name": name,
                CONF_MATCH_VALUES: list(matches),
                CONF_SEGMENT_IDS: list(segments),
                CONF_HEAVY_PASSES: _stored_passes(old),
            }
        )
    return rooms


def _apply_mapping(rooms: list[dict[str, Any]], user_input: dict[str, Any]) -> None:
    """Apply the mapping form to rooms in place, preserving heavy profiles."""
    for room in rooms:
        area_id = room[CONF_AREA_ID]
        raw_matches = user_input.get(f"{_MATCH_PREFIX}{area_id}")
        if raw_matches is None:
            raw_matches = room.get(CONF_MATCH_VALUES)
        room[CONF_MATCH_VALUES] = _as_list(raw_matches)
        raw_segments = user_input.get(f"{_SEGMENT_PREFIX}{area_id}")
        if raw_segments is None:
            continue
        try:
            room[CONF_SEGMENT_IDS] = [int(value) for value in _as_list(raw_segments)]
        except ValueError:
            raise _RoomInputError("invalid_segments") from None


def _heavy_labels(rooms: list[dict[str, Any]]) -> dict[str, str]:
    """Return a readable form label per area.

    Home Assistant cannot translate dynamic field names, so the heavy form
    uses the room name itself and only disambiguates duplicate names.
    """
    counts: dict[str, int] = {}
    for room in rooms:
        name = room["name"]
        counts[name] = counts.get(name, 0) + 1
    return {
        room[CONF_AREA_ID]: (
            room["name"]
            if counts[room["name"]] == 1
            else f"{room['name']} ({room[CONF_AREA_ID]})"
        )
        for room in rooms
    }


def _apply_heavy(rooms: list[dict[str, Any]], user_input: dict[str, Any]) -> None:
    """Apply the heavy-mode form to rooms in place, preserving the mapping."""
    labels = _heavy_labels(rooms)
    for room in rooms:
        label = labels[room[CONF_AREA_ID]]
        room[CONF_HEAVY_PASSES] = _heavy_passes(
            user_input.get(label, room.get(CONF_HEAVY_PASSES))
        )


def _mapping_schema(
    hass: HomeAssistant,
    rooms: list[dict[str, Any]],
    derived: DerivedMapping | None = None,
) -> vol.Schema:
    """Build the tracker match and fallback segment form."""
    registry = ar.async_get(hass)
    schema: dict[Any, Any] = {}
    for room in rooms:
        area_id = room[CONF_AREA_ID]
        area = registry.async_get_area(area_id)
        name = area.name if area else area_id
        default_matches = ", ".join(
            room.get(CONF_MATCH_VALUES)
            or _default_match_values(name, derived, area_id)
        )
        default_segments = ", ".join(
            str(segment_id) for segment_id in room.get(CONF_SEGMENT_IDS, [])
        )
        schema[vol.Required(f"{_MATCH_PREFIX}{area_id}", default=default_matches)] = str
        schema[
            vol.Optional(f"{_SEGMENT_PREFIX}{area_id}", default=default_segments)
        ] = str
    return vol.Schema(schema)


def _heavy_schema(rooms: list[dict[str, Any]]) -> vol.Schema:
    """Build the per-room heavy pass form."""
    labels = _heavy_labels(rooms)
    schema: dict[Any, Any] = {}
    for room in rooms:
        schema[
            vol.Optional(
                labels[room[CONF_AREA_ID]],
                default=str(room.get(CONF_HEAVY_PASSES, DEFAULT_HEAVY_PASSES)),
            )
        ] = str
    return vol.Schema(schema)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle initial configuration."""

    VERSION = 1

    def __init__(self) -> None:
        self._base: dict[str, Any] = {}
        self._area_ids: list[str] = []
        self._derived: DerivedMapping | None = None
        self._rooms: list[dict[str, Any]] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the vacuum, tracker, and cleanable areas."""
        if user_input is not None:
            self._area_ids = _area_ids(user_input.pop(_AREA_IDS, []))
            self._base = user_input
            if not self._area_ids:
                return self.async_show_form(
                    step_id="user",
                    data_schema=self._user_schema(),
                    errors={_AREA_IDS: "no_rooms"},
                )
            await self.async_set_unique_id(self._base[CONF_VACUUM_ENTITY])
            self._abort_if_unique_id_configured()
            self._derived = async_derive_mapping(
                self.hass, self._base[CONF_VACUUM_ENTITY]
            )
            self._rooms = _default_rooms(
                self.hass, self._area_ids, derived=self._derived
            )
            if not _needs_mapping(self._derived, self._area_ids):
                return self.async_create_entry(
                    title=self._base[CONF_VACUUM_ENTITY],
                    data={**self._base, CONF_ROOMS: self._rooms},
                )
            return await self.async_step_rooms()

        return self.async_show_form(step_id="user", data_schema=self._user_schema())

    async def async_step_rooms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Map tracker values to each selected area."""
        if user_input is not None:
            try:
                _apply_mapping(self._rooms, user_input)
            except _RoomInputError as err:
                return self.async_show_form(
                    step_id="rooms",
                    data_schema=_mapping_schema(
                        self.hass, self._rooms, self._derived
                    ),
                    errors={"base": err.key},
                )
            return self.async_create_entry(
                title=self._base[CONF_VACUUM_ENTITY],
                data={**self._base, CONF_ROOMS: self._rooms},
            )
        return self.async_show_form(
            step_id="rooms",
            data_schema=_mapping_schema(self.hass, self._rooms, self._derived),
        )

    @staticmethod
    def _user_schema() -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(CONF_VACUUM_ENTITY): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="vacuum")
                ),
                vol.Required(CONF_TRACKER_ENTITY): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
                vol.Required(_AREA_IDS): selector.AreaSelector(
                    selector.AreaSelectorConfig(multiple=True)
                ),
            }
        )

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> VacuumQueueOptionsFlow:
        """Return the options flow for an existing entry."""
        return VacuumQueueOptionsFlow()


class VacuumQueueOptionsFlow(config_entries.OptionsFlowWithReload):
    """Edit vacuum, tracker, rooms, and heavy profiles."""

    def __init__(self) -> None:
        self._base: dict[str, Any] = {}
        self._area_ids: list[str] = []
        self._rooms: list[dict[str, Any]] = []
        self._needs_mapping = False

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the current set of areas."""
        settings = {**self.config_entry.data, **self.config_entry.options}
        if user_input is not None:
            self._area_ids = _area_ids(user_input.pop(_AREA_IDS, []))
            self._base = user_input
            if not self._area_ids:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._schema(settings),
                    errors={_AREA_IDS: "no_rooms"},
                )
            if self._vacuum_taken(self._base[CONF_VACUUM_ENTITY]):
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._schema(settings),
                    errors={CONF_VACUUM_ENTITY: "already_configured"},
                )
            existing = {
                room[CONF_AREA_ID]: room for room in settings.get(CONF_ROOMS, [])
            }
            derived = async_derive_mapping(
                self.hass,
                self._base.get(CONF_VACUUM_ENTITY)
                or settings[CONF_VACUUM_ENTITY],
            )
            self._rooms = _default_rooms(
                self.hass, self._area_ids, existing, derived
            )
            self._needs_mapping = _needs_mapping(derived, self._area_ids)
            # The heavy profile is its own page; the mapping form only follows
            # when the vacuum cannot derive it.
            return await self.async_step_heavy()

        return self.async_show_form(
            step_id="init",
            data_schema=self._schema(settings),
        )

    async def async_step_heavy(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit each room's heavy pass count."""
        if user_input is not None:
            try:
                _apply_heavy(self._rooms, user_input)
            except _RoomInputError as err:
                return self.async_show_form(
                    step_id="heavy",
                    data_schema=_heavy_schema(self._rooms),
                    errors={"base": err.key},
                )
            if self._needs_mapping:
                return await self.async_step_rooms()
            return self._async_finish()

        return self.async_show_form(
            step_id="heavy",
            data_schema=_heavy_schema(self._rooms),
        )

    async def async_step_rooms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit tracker match values and fallback segments."""
        derived = async_derive_mapping(
            self.hass, self._base[CONF_VACUUM_ENTITY]
        )
        if user_input is not None:
            try:
                _apply_mapping(self._rooms, user_input)
            except _RoomInputError as err:
                return self.async_show_form(
                    step_id="rooms",
                    data_schema=_mapping_schema(self.hass, self._rooms, derived),
                    errors={"base": err.key},
                )
            return self._async_finish()
        return self.async_show_form(
            step_id="rooms",
            data_schema=_mapping_schema(self.hass, self._rooms, derived),
        )

    def _async_finish(self) -> ConfigFlowResult:
        """Store the edited entry, keeping its identity in sync."""
        vacuum_entity_id = self._base[CONF_VACUUM_ENTITY]
        if vacuum_entity_id != self.config_entry.unique_id:
            # Keep duplicate detection and the entry title in sync with
            # the vacuum this entry controls.
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                unique_id=vacuum_entity_id,
                title=vacuum_entity_id,
            )
        return self.async_create_entry(
            title="",
            data={**self._base, CONF_ROOMS: self._rooms},
        )

    def _vacuum_taken(self, vacuum_entity_id: str) -> bool:
        """Whether another entry already controls this vacuum."""
        return any(
            entry.entry_id != self.config_entry.entry_id
            and (
                entry.unique_id == vacuum_entity_id
                or {**entry.data, **entry.options}.get(CONF_VACUUM_ENTITY)
                == vacuum_entity_id
            )
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    @staticmethod
    def _schema(settings: dict[str, Any]) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(
                    CONF_VACUUM_ENTITY,
                    default=settings.get(CONF_VACUUM_ENTITY),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="vacuum")
                ),
                vol.Required(
                    CONF_TRACKER_ENTITY,
                    default=settings.get(CONF_TRACKER_ENTITY),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
                vol.Required(
                    _AREA_IDS,
                    default=[
                        room[CONF_AREA_ID] for room in settings.get(CONF_ROOMS, [])
                    ],
                ): selector.AreaSelector(selector.AreaSelectorConfig(multiple=True)),
            }
        )
