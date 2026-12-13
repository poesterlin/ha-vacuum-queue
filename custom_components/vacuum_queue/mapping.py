"""Derivation of tracker-to-room mappings from the vacuum's segment config."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

_VACUUM_OPTIONS_KEY = "vacuum"
_AREA_MAPPING = "area_mapping"
_LAST_SEEN_SEGMENTS = "last_seen_segments"


def slugify(value: str) -> str:
    """Create a tracker-friendly variant of an area or segment name."""
    value = value.casefold().replace("ß", "ss")
    value = value.translate(str.maketrans({"ä": "a", "ö": "o", "ü": "u"}))
    value = unicodedata.normalize("NFKD", value)
    return re.sub(r"[^a-z0-9]+", "_", value).strip("_")


@dataclass(slots=True)
class DerivedMapping:
    """Tracker values and fallback segments reversed from the vacuum entity.

    ``values_by_area`` maps every area ID to the raw tracker states that
    identify it; ``value_to_area`` is their inverted lookup table;
    ``area_to_segments`` carries the vacuum's own segment IDs per area.
    """

    values_by_area: dict[str, list[str]] = field(default_factory=dict)
    value_to_area: dict[str, str] = field(default_factory=dict)
    area_to_segments: dict[str, list[str]] = field(default_factory=dict)

    def covers(self, area_ids: list[str]) -> bool:
        """Whether every given area has at least one derived tracker value."""
        return all(self.values_by_area.get(area_id) for area_id in area_ids)


def async_derive_mapping(
    hass: HomeAssistant, vacuum_entity_id: str
) -> DerivedMapping:
    """Reverse the vacuum's own area-to-segment mapping into tracker matches.

    Area-capable vacuums store the user's segment mapping on the vacuum
    entity's registry entry options under the ``vacuum`` key:
    ``area_mapping`` ({area ID: [segment IDs]}) and ``last_seen_segments``
    ([{id, name, group}]). Matching a tracker state against the segment
    identity (ID or name) resolves the room without any manual setup.
    """
    mapping = DerivedMapping()
    entry = er.async_get(hass).async_get(vacuum_entity_id)
    if entry is None:
        return mapping
    options: dict[str, Any] = entry.options.get(_VACUUM_OPTIONS_KEY, {})
    area_mapping: dict[str, list[str]] | None = options.get(_AREA_MAPPING)
    segments: list[dict[str, Any]] | None = options.get(_LAST_SEEN_SEGMENTS)
    if not area_mapping or not segments:
        return mapping
    segment_to_area = {
        str(segment_id): area_id
        for area_id, segment_ids in area_mapping.items()
        for segment_id in segment_ids or []
    }
    for segment in segments:
        segment_id = str(segment.get("id") or "").strip()
        area_id = segment_to_area.get(segment_id)
        if not segment_id or area_id is None:
            continue
        name = str(segment.get("name") or "").strip()
        candidates = (
            segment_id.casefold(),
            name.casefold(),
            slugify(name),
        )
        known = mapping.values_by_area.setdefault(area_id, [])
        for value in dict.fromkeys(value for value in candidates if value):
            if value not in mapping.value_to_area:
                mapping.value_to_area[value] = area_id
                known.append(value)
        room_segments = mapping.area_to_segments.setdefault(area_id, [])
        if segment_id not in room_segments:
            room_segments.append(segment_id)
    return mapping


# Roborock's diagnostic "Cleaning" binary sensor (``in_cleaning``) stays on
# while a started task is unfinished, including mop-wash, bin-empty and
# recharge trips to the dock, and turns off when the task is complete.
_TASK_SENSOR_KEY = "in_cleaning"


def find_task_sensor(hass: HomeAssistant, vacuum_entity_id: str) -> str | None:
    """Return the vacuum device's "task in progress" binary sensor, if any."""
    registry = er.async_get(hass)
    vacuum = registry.async_get(vacuum_entity_id)
    if vacuum is None or vacuum.device_id is None:
        return None
    for entry in er.async_entries_for_device(registry, vacuum.device_id):
        if entry.domain != "binary_sensor" or entry.disabled_by is not None:
            continue
        if entry.translation_key == _TASK_SENSOR_KEY or str(
            entry.unique_id
        ).startswith(f"{_TASK_SENSOR_KEY}_"):
            return entry.entity_id
    return None


# Roborock entities whose values tell what the robot actually did or how it is
# set up, logged at dispatch, on activity changes and when a run ends.  The
# vacuum's own segment/pass settings can override ``app_segment_clean``'s
# ``repeat`` (custom per-room mode, SmartPlan), which only these reveal.
_DIAGNOSTIC_KEYS = (
    ("sensor", "status"),
    ("sensor", "cleaning_time"),
    ("sensor", "cleaning_area"),
    ("sensor", "clean_percent"),
    ("select", "cleaning_mode"),
    ("select", "mop_mode"),
    ("select", "mop_intensity"),
    ("select", "water_flow"),
    ("select", "cleaning_route"),
)


def find_diagnostic_entities(
    hass: HomeAssistant, vacuum_entity_id: str
) -> dict[str, str]:
    """Return {translation key: entity ID} of the vacuum device's report entities."""
    registry = er.async_get(hass)
    vacuum = registry.async_get(vacuum_entity_id)
    if vacuum is None or vacuum.device_id is None:
        return {}
    wanted = set(_DIAGNOSTIC_KEYS)
    found: dict[str, str] = {}
    for entry in er.async_entries_for_device(registry, vacuum.device_id):
        if entry.disabled_by is not None:
            continue
        key = (entry.domain, entry.translation_key)
        if key in wanted and entry.translation_key not in found:
            found[entry.translation_key] = entry.entity_id
    return {
        name: found[name] for _, name in _DIAGNOSTIC_KEYS if name in found
    }
