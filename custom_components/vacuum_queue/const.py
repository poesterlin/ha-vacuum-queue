"""Constants for Vacuum Queue."""

from __future__ import annotations

import logging
from typing import Final

from homeassistant.const import Platform

from .queue_logic import HOME_ACTIVITIES

DOMAIN: Final = "vacuum_queue"
LOGGER: Final = logging.getLogger(__package__)

PLATFORMS: Final = [Platform.BUTTON, Platform.SWITCH]

CONF_VACUUM_ENTITY: Final = "vacuum_entity_id"
CONF_TRACKER_ENTITY: Final = "tracker_entity_id"
CONF_ROOMS: Final = "rooms"
CONF_AREA_ID: Final = "area_id"
CONF_MATCH_VALUES: Final = "match_values"
CONF_SEGMENT_IDS: Final = "segment_ids"
CONF_HEAVY_PASSES: Final = "heavy_passes"

# A room without an explicit override still gets a sensible heavy profile.
# Roborock firmware accepts the same 1-3 repeats as its app's x1/x2/x3.
DEFAULT_HEAVY_PASSES: Final = 2
MAX_HEAVY_PASSES: Final = 3

SERVICE_START: Final = "start"
SERVICE_SKIP: Final = "skip"
SERVICE_RETURN_HOME: Final = "return_home"
VACUUM_RETURN_TO_BASE: Final = "return_to_base"

# Activities that count as "came home" and flush the queue (ADR-0008).
FLUSH_ACTIVITIES: Final[frozenset[str]] = HOME_ACTIVITIES

# Debounce window before a resend of the remaining queue is issued (ADR-0007).
RESEND_DEBOUNCE_SECONDS: Final = 2.0

# A vacuum at the dock mid-run (mop wash, recharge) keeps its queue.  Without a
# task sensor to say the run is over, it ends after this long at the dock.
DOCK_TRIP_GRACE_SECONDS: Final = 15 * 60

STORE_VERSION: Final = 1
