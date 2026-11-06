"""Data update coordinator for one i-EZ controller.

Polling cadence follows what the reference client learned the hard way:

* after a command the physical unit can take **up to a minute** to reflect the
  new state (the buglist measures 1'15" for one unit, 4' for seventeen), and the
  controller does not always push anything at all;
* querying immediately after a command therefore reads the *old* state and the
  Android client explicitly avoids it - see the comments in
  ``AirConditionManager.controlScene``.

So we apply the command optimistically to the cache and only re-read after a
settle delay, on top of the normal poll interval.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import protocol
from .const import DEFAULT_CONTROL_SETTLE_DELAY, DEFAULT_POLL_INTERVAL
from .host import IezuHost
from .transport import IezuTransportError

_LOGGER = logging.getLogger(__name__)


class IezuCoordinator(DataUpdateCoordinator[dict[int, protocol.AirStatus]]):
    """Keeps the last known state of every indoor unit of one controller."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry,
        host: IezuHost,
        addresses: list[int],
        poll_interval: int = DEFAULT_POLL_INTERVAL,
        settle_delay: int = DEFAULT_CONTROL_SETTLE_DELAY,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"i-EZ {host.mac_hex}",
            update_interval=timedelta(seconds=poll_interval),
            config_entries=[entry],
        )
        self.host = host
        self.addresses = list(addresses)
        self.settle_delay = settle_delay
        self._pending_refresh = None

    # ------------------------------------------------------------------ #
    # polling
    # ------------------------------------------------------------------ #
    async def _async_update_data(self) -> dict[int, protocol.AirStatus]:
        try:
            statuses = await self.host.async_query_status(self.addresses)
        except protocol.IezuNackError as err:
            raise UpdateFailed(f"controller rejected the status query: {err}") from err
        except (IezuTransportError, protocol.IezuProtocolError) as err:
            raise UpdateFailed(f"controller {self.host.ip} unreachable: {err}") from err

        data = dict(self.data or {})
        for status in statuses:
            data[status.address] = status
        return data

    # ------------------------------------------------------------------ #
    # push handling (controller initiated AFN 0x06 frames)
    # ------------------------------------------------------------------ #
    def async_handle_push(self, statuses: list[protocol.AirStatus]) -> None:
        """Merge a pushed status frame into the cache and notify entities."""
        data = dict(self.data or {})
        for status in statuses:
            data[status.address] = status
        self.async_set_updated_data(data)
        _LOGGER.debug("i-EZ %s pushed state for %s", self.host.ip, [s.address for s in statuses])

    # ------------------------------------------------------------------ #
    # commands
    # ------------------------------------------------------------------ #
    async def async_control(
        self,
        addresses: list[int],
        *,
        on: bool,
        mode: protocol.Mode,
        fan: protocol.Fan,
        temperature: int,
        swing: int | None = None,
    ) -> None:
        """Send a command, cache it optimistically, then verify later."""
        await self.host.async_control(
            addresses, on=on, mode=mode, fan=fan, temperature=temperature, swing=swing
        )

        data = dict(self.data or {})
        for address in addresses:
            previous = data.get(address)
            data[address] = protocol.AirStatus(
                address=address,
                on=on,
                mode=mode,
                fan=fan,
                target_temperature=temperature,
                # The echo keeps the last measured room temperature; the real
                # value arrives with the verification poll below.
                return_temperature=previous.return_temperature if previous else 0,
                warning=previous.warning if previous else 0,
                swing_raw=previous.swing_raw if previous else None,
            )
        self.async_set_updated_data(data)
        self._async_schedule_verification()

    def _async_schedule_verification(self) -> None:
        """Re-read the state once the controller had time to act on the command."""
        if self._pending_refresh is not None:
            self._pending_refresh.cancel()
        self._pending_refresh = async_call_later(self.hass, self.settle_delay, self._async_verify)

    async def _async_verify(self, _now=None) -> None:
        self._pending_refresh = None
        await self.async_request_refresh()

    @property
    def host_available(self) -> bool:
        return self.host.available

    # ------------------------------------------------------------------ #
    # diagnostics
    # ------------------------------------------------------------------ #
    def unit_state(self, address: int) -> protocol.AirStatus | None:
        data: dict[int, protocol.AirStatus] | None = self.data
        return data.get(address) if data else None

    def debug_data(self) -> dict[str, Any]:
        data = self.data or {}
        return {
            "host_ip": self.host.ip,
            "mac": self.host.mac_hex,
            "available": self.host.available,
            "addresses": self.addresses,
            "units": {str(key): vars(value) for key, value in data.items()},
        }

    async def async_shutdown(self) -> None:
        if self._pending_refresh is not None:
            self._pending_refresh.cancel()
            self._pending_refresh = None
        await super().async_shutdown()