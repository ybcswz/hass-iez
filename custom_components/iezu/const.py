"""Constants for the Hitachi / Hisense i-EZ integration.

This module intentionally has no Home Assistant import so that
``protocol.py`` / ``transport.py`` / ``host.py`` stay usable from the
standalone CLI and the unit tests.
"""

from __future__ import annotations

DOMAIN = "iezu"

MANUFACTURER = "Hitachi / Hisense"
BRAND = "i-EZ"

# --------------------------------------------------------------------------- #
# config entry data
# --------------------------------------------------------------------------- #
CONF_HOST_IP = "host_ip"
CONF_HOST_MAC = "host_mac"  # 12 hex characters, as stored by the Android app
CONF_INDOOR_ADDRESSES = "indoor_addresses"
CONF_POLL_INTERVAL = "poll_interval"
CONF_CONTROL_SETTLE_DELAY = "control_settle_delay"

DEFAULT_POLL_INTERVAL = 60  # seconds between status polls
DEFAULT_CONTROL_SETTLE_DELAY = 45  # seconds to wait before re-reading after a command
DEFAULT_HEARTBEAT_INTERVAL = 15  # LAN keep-alive period used by the Android client
DEFAULT_HEARTBEAT_TIMEOUT = 20  # considered offline after this silence
DEFAULT_TIMEOUT = 8  # per-request reply timeout
DEFAULT_ANSWER_DRAIN = 2.0  # silence that ends a multi-frame status answer
DEFAULT_DISCOVERY_TIMEOUT = 10  # broadcast wait; the client resends 3 probes

# --------------------------------------------------------------------------- #
# hass.data layout
# --------------------------------------------------------------------------- #
DATA_TRANSPORT = "transport"
DATA_TRANSPORT_LOCK = "transport_lock"
# Per entry keys inside hass.data[DOMAIN][entry_id]
HOST = "host"
COORDINATOR = "coordinator"

# --------------------------------------------------------------------------- #
# misc
# --------------------------------------------------------------------------- #
# Warning byte of a status record, when non zero, carries a fault/alarm code.
# The Android client only shows a generic alert, so we surface it as a sensor.
ATTR_ADDRESS = "address"
ATTR_WARNING = "warning"
ATTR_RETURN_TEMPERATURE = "return_temperature"
ATTR_MAC = "mac"
ATTR_CHAT_ID = "chat_id"
