"""Diagnostics dump for troubleshooting without a packet capture."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import COORDINATOR, CONF_HOST_MAC, DOMAIN
from .coordinator import IezuCoordinator


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Return diagnostics for one controller entry.

    Nothing secret is included: the MAC and the LAN address are the same values
    the vendor mobile app shows, and they are needed to correlate a support
    request with a packet capture.
    """
    store = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    coordinator: IezuCoordinator | None = store.get(COORDINATOR) if isinstance(store, dict) else None
    if coordinator is None:
        return {"entry": {"title": entry.title, "data": dict(entry.data)}, "controller": None}

    return {
        "entry": {
            "title": entry.title,
            "version": entry.version,
            "unique_id": entry.unique_id,
            "data": {**entry.data, CONF_HOST_MAC: _redact(entry.data.get(CONF_HOST_MAC, ""))},
            "options": dict(entry.options),
        },
        "controller": coordinator.debug_data(),
        "protocol": {
            "host_port": 9002,
            "local_port": 8795,
            "note": "LAN/UDP path only - the vendor cloud (TCP 7000) is not used",
        },
    }


def _redact(mac_hex: str) -> str:
    if len(mac_hex) <= 4:
        return "*" * len(mac_hex)
    return f"{mac_hex[:4]}{'*' * (len(mac_hex) - 4)}"
