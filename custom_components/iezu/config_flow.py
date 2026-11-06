"""Config flow for the i-EZ integration.

Two ways to add a controller, mirroring how the Android app pairs one:

* **Scan the LAN** - broadcast AFN ``0x0F`` and take IP + MAC from the answer;
* **Enter it manually** - static IP plus the 12 hex character MAC (the number
  printed on the controller label / shown in the app's device list).

After that the flow logs in, enumerates the indoor units with AFN ``0x0E`` and
stores everything in the config entry.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from . import protocol
from .const import (
    CONF_CONTROL_SETTLE_DELAY,
    CONF_HOST_IP,
    CONF_HOST_MAC,
    CONF_INDOOR_ADDRESSES,
    CONF_POLL_INTERVAL,
    DEFAULT_CONTROL_SETTLE_DELAY,
    DEFAULT_DISCOVERY_TIMEOUT,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
)
from .host import IezuHost
from .transport import IezuTransport, IezuTransportError

MAC_RE = re.compile(r"^[0-9a-fA-F]{12}$")

# The scan description explains which UDP ports are involved, so the flow must
# not hardcode them in the translations.
PLACEHOLDERS = {
    "port": str(protocol.HOST_PORT),
    "local": str(protocol.LOCAL_PORT),
}

STEP_USER = "user"
STEP_SCAN = "scan"
STEP_MANUAL = "manual"
STEP_ADDRESSES = "addresses"


def _clean_mac(raw: str) -> str:
    return re.sub(r"[^0-9a-fA-F]", "", raw or "").upper()


def _mac_bytes(raw: str) -> bytes:
    return bytes.fromhex(_clean_mac(raw))


class IezuConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config or options flow for i-EZ."""

    VERSION = 1

    def __init__(self) -> None:
        self._host_ip: str | None = None
        self._host_mac: str | None = None
        self._discovered: dict[str, protocol.DiscoveredHost] = {}
        self._addresses: list[int] = []
        self._source_step: str = STEP_MANUAL
        self._address_error: str | None = None

    # ------------------------------------------------------------------ #
    # steps
    # ------------------------------------------------------------------ #
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return self.async_show_menu(step_id=STEP_USER, menu_options=[STEP_SCAN, STEP_MANUAL])

    async def async_step_scan(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        self._source_step = STEP_SCAN

        if user_input is not None:
            if user_input.get("rescan"):
                return await self._async_run_scan()
            host = self._discovered.get(user_input["host"])
            if host is None:
                errors["base"] = "no_hosts_found"
            else:
                self._host_ip = host.ip
                self._host_mac = host.mac_hex
                return await self._async_validate()

        if not self._discovered:
            return await self._async_run_scan()

        schema = vol.Schema(
            {
                vol.Required("host"): vol.In(
                    {h.mac_hex: f"{h.device_no}  @  {h.ip}  (MAC {h.mac_hex})" for h in self._discovered.values()}
                ),
                vol.Optional("rescan"): bool,
            }
        )
        return self.async_show_form(
            step_id=STEP_SCAN, data_schema=schema, errors=errors, description_placeholders=PLACEHOLDERS
        )

    async def _async_run_scan(self) -> FlowResult:
        """Broadcast to the LAN and remember what answered."""
        transport = await IezuTransport.async_get(self.hass)
        try:
            hosts = await transport.discover(DEFAULT_DISCOVERY_TIMEOUT)
        finally:
            await transport.async_release(self.hass)

        self._discovered = {host.mac_hex: host for host in hosts}
        if not self._discovered:
            return self.async_show_form(
                step_id=STEP_SCAN,
                data_schema=vol.Schema({vol.Optional("rescan"): bool}),
                errors={"base": "no_hosts_found"},
                description_placeholders=PLACEHOLDERS,
            )
        return await self.async_step_scan(None)

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        self._source_step = STEP_MANUAL

        if user_input is not None:
            mac = _clean_mac(user_input.get(CONF_HOST_MAC, ""))
            ip = user_input.get(CONF_HOST_IP, "").strip()
            if not MAC_RE.match(mac):
                errors[CONF_HOST_MAC] = "invalid_mac"
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                errors[CONF_HOST_IP] = "invalid_ip"
            if not errors:
                self._host_ip = ip
                self._host_mac = mac
                return await self._async_validate()

        return self.async_show_form(
            step_id=STEP_MANUAL,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST_IP, default=self._host_ip or ""): str,
                    vol.Required(CONF_HOST_MAC, default=self._host_mac or ""): str,
                }
            ),
            errors=errors,
        )

    async def async_step_addresses(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Fallback when AFN ``0x0E`` returned nothing usable."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                self._addresses = _parse_addresses(user_input[CONF_INDOOR_ADDRESSES])
            except (ValueError, KeyError):
                errors[CONF_INDOOR_ADDRESSES] = "invalid_addresses"
            else:
                return await self._async_create_entry()

        return self.async_show_form(
            step_id=STEP_ADDRESSES,
            data_schema=vol.Schema({vol.Required(CONF_INDOOR_ADDRESSES, default="1"): str}),
            errors=errors,
            description_placeholders={"error": self._address_error or "the bus may still be initialising"},
        )

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    async def _async_validate(self) -> FlowResult:
        """Reserve the unique id, log in and try to enumerate the indoor units."""
        await self.async_set_unique_id(self._host_mac)
        for entry in self._async_current_entries():
            if entry.unique_id == self._host_mac:
                # Same controller, possibly a new IP after a DHCP change.
                if entry.data.get(CONF_HOST_IP) != self._host_ip:
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, CONF_HOST_IP: self._host_ip}
                    )
                return self.async_abort(reason="already_configured")
        self._abort_if_unique_id_configured()

        addresses, failure = await self._async_enumerate_addresses()
        if failure is not None:
            # The controller did not answer at all: go back to the previous step.
            return await self._show_step_with_error({"base": failure})

        if addresses:
            self._addresses = addresses
            return await self._async_create_entry()

        # Reachable, but the bus enumeration came back empty (a controller that
        # has not finished its own handshake yet, per the Android app notes).
        self._address_error = None
        return await self.async_step_addresses(None)

    async def _show_step_with_error(self, errors: dict[str, str]) -> FlowResult:
        if self._source_step == STEP_SCAN:
            return self.async_show_form(
                step_id=STEP_SCAN,
                data_schema=vol.Schema(
                    {
                        vol.Required("host"): vol.In(
                            {
                                h.mac_hex: f"{h.device_no}  @  {h.ip}  (MAC {h.mac_hex})"
                                for h in self._discovered.values()
                            }
                        ),
                        vol.Optional("rescan"): bool,
                    }
                ),
                errors=errors,
                description_placeholders=PLACEHOLDERS,
            )
        return self.async_show_form(
            step_id=STEP_MANUAL,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST_IP, default=self._host_ip or ""): str,
                    vol.Required(CONF_HOST_MAC, default=self._host_mac or ""): str,
                }
            ),
            errors=errors,
        )

    async def _async_enumerate_addresses(self) -> tuple[list[int], str | None]:
        """Log in once and read the address table.

        Returns ``(addresses, fatal_error)``; a refused enumeration is not fatal
        and is reported through ``self._address_error`` instead so the user can
        still type the addresses by hand.
        """
        self._address_error = None
        transport = await IezuTransport.async_get(self.hass)
        host = IezuHost(transport, self._host_ip, _mac_bytes(self._host_mac))
        try:
            await host.async_start()
            if not host.available:
                return [], "cannot_connect"
            try:
                return await host.async_query_addresses(), None
            except protocol.IezuNackError as err:
                # The controller answered but refused the query, which the
                # Android client documents as "bus still initialising".
                self._address_error = f"negative answer {err.error_no}"
                return [], None
        except (IezuTransportError, protocol.IezuProtocolError):
            return [], "cannot_connect"
        finally:
            await host.async_stop()
            await transport.async_release(self.hass)

    async def _async_create_entry(self) -> FlowResult:
        return self.async_create_entry(
            title=f"i-EZ {self._host_mac}",
            data={
                CONF_HOST_IP: self._host_ip,
                CONF_HOST_MAC: self._host_mac,
                CONF_INDOOR_ADDRESSES: self._addresses,
                CONF_POLL_INTERVAL: DEFAULT_POLL_INTERVAL,
                CONF_CONTROL_SETTLE_DELAY: DEFAULT_CONTROL_SETTLE_DELAY,
            },
        )

    # ------------------------------------------------------------------ #
    # options flow
    # ------------------------------------------------------------------ #
    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> "IezuOptionsFlow":
        return IezuOptionsFlow(config_entry)


class IezuOptionsFlow(config_entries.OptionsFlow):
    """Options: polling cadence and the post-command verification delay."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        data = self._config_entry.data
        options = self._config_entry.options

        if user_input is not None:
            try:
                addresses = _parse_addresses(user_input[CONF_INDOOR_ADDRESSES])
            except ValueError:
                errors[CONF_INDOOR_ADDRESSES] = "invalid_addresses"
            else:
                # Polling intervals live in the entry data because the
                # coordinator reads them once at setup; update both.
                new_data = {
                    **data,
                    CONF_INDOOR_ADDRESSES: addresses,
                    CONF_POLL_INTERVAL: int(user_input[CONF_POLL_INTERVAL]),
                    CONF_CONTROL_SETTLE_DELAY: int(user_input[CONF_CONTROL_SETTLE_DELAY]),
                }
                self.hass.config_entries.async_update_entry(self._config_entry, data=new_data)
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(self._config_entry.entry_id)
                )
                return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_INDOOR_ADDRESSES, default=_format_addresses(data.get(CONF_INDOOR_ADDRESSES, []))): str,
                    vol.Required(
                        CONF_POLL_INTERVAL, default=options.get(CONF_POLL_INTERVAL, data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL))
                    ): vol.All(vol.Coerce(int), vol.Range(min=10, max=3600)),
                    vol.Required(
                        CONF_CONTROL_SETTLE_DELAY,
                        default=options.get(
                            CONF_CONTROL_SETTLE_DELAY, data.get(CONF_CONTROL_SETTLE_DELAY, DEFAULT_CONTROL_SETTLE_DELAY)
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=600)),
                }
            ),
            errors=errors,
        )


def _parse_addresses(raw: str) -> list[int]:
    """Parse "1, 2, 5-7" into a de-duplicated, ordered address list."""
    addresses: list[int] = []
    for chunk in re.split(r"[,\s;]+", (raw or "").strip()):
        if not chunk:
            continue
        if "-" in chunk:
            start, _, stop = chunk.partition("-")
            low, high = int(start), int(stop)
            if low > high:
                low, high = high, low
            addresses.extend(range(low, high + 1))
        else:
            addresses.append(int(chunk))
    addresses = [a for a in addresses if 0 <= a <= 255]
    if not addresses:
        raise ValueError("no valid address")
    return sorted(dict.fromkeys(addresses))


def _format_addresses(addresses: list[int]) -> str:
    return ", ".join(str(a) for a in addresses)
