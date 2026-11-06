"""The Hitachi / Hisense i-EZ integration.

Talks to the i-EZ / Hi-MIT air conditioning controller **directly in the LAN**
over UDP port 9002, exactly like the Android client does when the phone is on
the same Wi-Fi as the controller.

The vendor cloud path (TCP port 7000 plus the ``eliteall`` HTTP API) is
deliberately not implemented: it needs an account session that the mobile app
would fight with (the controller kicks duplicate logins), and it depends on a
2015 era self-hosted server.  Remote access should come from Home Assistant
itself (HA Cloud, VPN, Tailscale), not from the vendor cloud.
"""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from . import protocol
from .const import (
    CONF_CONTROL_SETTLE_DELAY,
    CONF_HOST_IP,
    CONF_HOST_MAC,
    CONF_INDOOR_ADDRESSES,
    CONF_POLL_INTERVAL,
    COORDINATOR,
    DATA_TRANSPORT,
    DEFAULT_CONTROL_SETTLE_DELAY,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    HOST,
)
from .coordinator import IezuCoordinator
from .host import IezuHost
from .transport import IezuTransport, IezuTransportError

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.CLIMATE, Platform.SENSOR, Platform.BINARY_SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_SYNC_TIME = "sync_time"
SERVICE_SEARCH_INDOOR = "search_indoor"


# --------------------------------------------------------------------------- #
# entry lifecycle
# --------------------------------------------------------------------------- #
async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the i-EZ component: register services, entries do the real work."""
    hass.data.setdefault(DOMAIN, {})
    _async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one i-EZ controller from a config entry."""
    transport = await IezuTransport.async_get(hass)

    host = IezuHost(
        transport,
        entry.data[CONF_HOST_IP],
        bytes.fromhex(entry.data[CONF_HOST_MAC]),
    )
    coordinator = IezuCoordinator(
        hass,
        entry,
        host,
        list(entry.data.get(CONF_INDOOR_ADDRESSES) or []),
        poll_interval=int(entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)),
        settle_delay=int(entry.data.get(CONF_CONTROL_SETTLE_DELAY, DEFAULT_CONTROL_SETTLE_DELAY)),
    )

    @callback
    def _on_status(statuses: list[protocol.AirStatus]) -> None:
        coordinator.async_handle_push(statuses)

    @callback
    def _on_availability(available: bool) -> None:
        if available:
            coordinator.async_set_updated_data(coordinator.data or {})
        else:
            coordinator.last_update_success = False
            coordinator.async_update_listeners()

    store = hass.data[DOMAIN].setdefault(entry.entry_id, {})
    store[DATA_TRANSPORT] = transport
    store[HOST] = host
    store[COORDINATOR] = coordinator

    try:
        # The controller pushes status frames when its own timer or scene runs;
        # consuming them keeps HA in step without hammering the bus.
        await host.async_start(_on_status, _on_availability)
        await coordinator.async_refresh()
        if not coordinator.last_update_success:
            # A controller that is still initialising its indoor unit bus after
            # a power cut must be retried instead of failing the entry for good.
            raise ConfigEntryNotReady(
                f"i-EZ {host.mac_hex} did not answer: {coordinator.last_update_exception}"
            )
    except Exception:
        await _async_cleanup(hass, entry, keep_store=False)
        raise

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    await _async_cleanup(hass, entry, keep_store=not unload_ok)
    return unload_ok


async def _async_cleanup(hass: HomeAssistant, entry: ConfigEntry, *, keep_store: bool) -> None:
    """Stop the session, hand the shared socket back, drop bookkeeping."""
    store = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not isinstance(store, dict):
        return

    host: IezuHost | None = store.get(HOST)
    coordinator: IezuCoordinator | None = store.get(COORDINATOR)
    transport: IezuTransport | None = store.get(DATA_TRANSPORT)

    if host is not None:
        await host.async_stop()
    if coordinator is not None:
        await coordinator.async_shutdown()
    # The transport reference counts itself, so port 8795 stays open while other
    # controllers are still configured.
    if transport is not None:
        await transport.async_release(hass)

    if not keep_store:
        hass.data[DOMAIN].pop(entry.entry_id, None)


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Re-load when options (poll interval, addresses) changed."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Forward compatibility hook for future entry format changes."""
    if entry.version > 1:
        _LOGGER.error("i-EZ entry %s comes from a newer version of this integration", entry.title)
        return False
    return True


# --------------------------------------------------------------------------- #
# services
# --------------------------------------------------------------------------- #
def _async_register_services(hass: HomeAssistant) -> None:
    """Register the maintenance services: clock sync and indoor unit rescan."""

    def _entry_hosts(host_selector: str | None) -> list[tuple[ConfigEntry, IezuHost]]:
        found: list[tuple[ConfigEntry, IezuHost]] = []
        for entry in hass.config_entries.async_entries(DOMAIN):
            store = hass.data.get(DOMAIN, {}).get(entry.entry_id)
            host = store.get(HOST) if isinstance(store, dict) else None
            if not isinstance(host, IezuHost):
                continue
            if host_selector:
                wanted = host_selector.strip().upper()
                if wanted not in (host.mac_hex, host.ip.upper()):
                    continue
            found.append((entry, host))
        return found

    async def _handle_sync_time(call) -> None:
        targets = _entry_hosts(call.data.get("host"))
        if not targets:
            _LOGGER.warning("i-EZ sync_time: no matching controller configured")
            return
        for _entry, host in targets:
            await host.async_sync_time()

    async def _handle_search_indoor(call) -> None:
        """Re-run AFN ``0x0E`` and adopt whatever the bus reports now."""
        for entry, host in _entry_hosts(call.data.get("host")):
            try:
                addresses = await host.async_query_addresses()
            except (IezuTransportError, protocol.IezuProtocolError) as err:
                _LOGGER.warning("i-EZ search_indoor on %s failed: %s", host.ip, err)
                continue
            current = list(entry.data.get(CONF_INDOOR_ADDRESSES) or [])
            if not addresses or addresses == current:
                _LOGGER.info("i-EZ %s: indoor unit list unchanged (%s)", host.ip, current)
                continue
            _LOGGER.info("i-EZ %s: found new indoor addresses %s (was %s)", host.ip, addresses, current)
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_INDOOR_ADDRESSES: sorted(addresses)}
            )
            # New entities have to be created, so the entry is reloaded.
            await hass.config_entries.async_reload(entry.entry_id)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SYNC_TIME,
        _handle_sync_time,
        vol.Schema({vol.Optional("host"): str}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEARCH_INDOOR,
        _handle_search_indoor,
        vol.Schema({vol.Optional("host"): str}),
    )
