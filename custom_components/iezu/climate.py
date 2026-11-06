"""Climate platform: one entity per i-EZ indoor unit."""

from __future__ import annotations

import logging

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from . import protocol
from .const import ATTR_ADDRESS, ATTR_RETURN_TEMPERATURE, ATTR_WARNING, COORDINATOR, DOMAIN
from .coordinator import IezuCoordinator
from .entity import IezuUnitEntity

_LOGGER = logging.getLogger(__name__)

MODE_TO_HVAC: dict[protocol.Mode, HVACMode] = {
    protocol.Mode.COOL: HVACMode.COOL,
    protocol.Mode.HEAT: HVACMode.HEAT,
    protocol.Mode.DRY: HVACMode.DRY,
    protocol.Mode.FAN: HVACMode.FAN_ONLY,
}
HVAC_TO_MODE: dict[HVACMode, protocol.Mode] = {value: key for key, value in MODE_TO_HVAC.items()}

FAN_TO_PRESET: dict[protocol.Fan, str] = {
    protocol.Fan.LOW: "low",
    protocol.Fan.MEDIUM: "medium",
    protocol.Fan.HIGH: "high",
}
PRESET_TO_FAN: dict[str, protocol.Fan] = {value: key for key, value in FAN_TO_PRESET.items()}

HVAC_TO_ACTION: dict[HVACMode, HVACAction] = {
    HVACMode.COOL: HVACAction.COOLING,
    HVACMode.HEAT: HVACAction.HEATING,
    HVACMode.DRY: HVACAction.DRYING,
    HVACMode.FAN_ONLY: HVACAction.FAN,
}

# Used when the controller never reported this unit yet (first command after
# pairing), mirroring the defaults of the Android client UI.
FALLBACK_MODE = protocol.Mode.COOL
FALLBACK_FAN = protocol.Fan.MEDIUM
FALLBACK_TEMPERATURE = 25


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    """Create one climate entity per configured indoor address."""
    coordinator: IezuCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    async_add_entities(
        [IezuClimate(coordinator, address) for address in coordinator.addresses],
        True,
    )


class IezuClimate(IezuUnitEntity, ClimateEntity):
    """Air conditioning indoor unit controlled through an i-EZ controller."""

    _attr_name = None  # the device name already describes the unit
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, *MODE_TO_HVAC.values()]
    _attr_preset_modes = list(FAN_TO_PRESET.values())
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    _attr_target_temperature_step = 1

    def __init__(self, coordinator: IezuCoordinator, address: int, unit_name: str | None = None) -> None:
        super().__init__(coordinator, address, unit_name)
        self._last_mode = FALLBACK_MODE
        self._last_fan = FALLBACK_FAN
        self._last_temperature = FALLBACK_TEMPERATURE

    # ------------------------------------------------------------------ #
    # state
    # ------------------------------------------------------------------ #
    @property
    def status(self) -> protocol.AirStatus | None:
        return self.coordinator.unit_state(self._address)

    @property
    def hvac_mode(self) -> HVACMode:
        status = self.status
        if status is None or not status.on:
            return HVACMode.OFF
        return MODE_TO_HVAC.get(status.mode, HVACMode.OFF)

    @property
    def hvac_action(self) -> HVACAction | None:
        status = self.status
        if status is None or not status.on:
            return HVACAction.OFF
        return HVAC_TO_ACTION.get(MODE_TO_HVAC.get(status.mode), HVACAction.IDLE)

    @property
    def preset_mode(self) -> str | None:
        status = self.status
        if status is None:
            return None
        return FAN_TO_PRESET.get(status.fan)

    @property
    def current_temperature(self) -> float | None:
        """Return air temperature, i.e. the real room temperature."""
        status = self.status
        if status is None or status.return_temperature <= 0:
            return None
        return float(status.return_temperature)

    @property
    def target_temperature(self) -> float | None:
        status = self.status
        if status is None or status.target_temperature <= 0:
            return None
        return float(status.target_temperature)

    @property
    def min_temp(self) -> float:
        return float(protocol.temperature_bounds(self._effective_mode())[0])

    @property
    def max_temp(self) -> float:
        return float(protocol.temperature_bounds(self._effective_mode())[1])

    def _effective_mode(self) -> protocol.Mode:
        """Mode that decides the setpoint range: the running one, else the last known."""
        status = self.status
        if status is not None and status.on:
            return status.mode
        return self._last_mode

    @callback
    def _handle_coordinator_update(self) -> None:
        status = self.status
        if status is not None:
            self._last_mode = status.mode
            self._last_fan = status.fan
            if status.target_temperature:
                self._last_temperature = status.target_temperature
        self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        status = self.status
        attrs: dict[str, object] = {ATTR_ADDRESS: self._address}
        if status is not None:
            attrs[ATTR_WARNING] = status.warning
            attrs[ATTR_RETURN_TEMPERATURE] = status.return_temperature
        return attrs

    # ------------------------------------------------------------------ #
    # commands
    # ------------------------------------------------------------------ #
    async def async_turn_on(self) -> None:
        """Power on with the last known mode / fan / setpoint."""
        await self._async_send(on=True, mode=self._last_mode, fan=self._last_fan, temperature=self._last_temperature)

    async def async_turn_off(self) -> None:
        await self._async_send(
            on=False,
            mode=self.hvac_mode if self.hvac_mode in HVAC_TO_MODE else self._last_mode,
            fan=self._last_fan,
            temperature=self._last_temperature,
        )

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
            return
        if hvac_mode not in HVAC_TO_MODE:
            raise ValueError(f"Unsupported hvac mode: {hvac_mode}")

        mode = HVAC_TO_MODE[hvac_mode]
        temperature = self._last_temperature
        low, high = protocol.temperature_bounds(mode)
        # 19..30 for cooling/dry/fan, 17..30 for heating: clamp so a mode switch
        # does not get rejected by the controller.
        temperature = max(low, min(high, temperature))
        await self._async_send(on=True, mode=mode, fan=self._last_fan, temperature=temperature)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if preset_mode not in PRESET_TO_FAN:
            raise ValueError(f"Unsupported preset mode: {preset_mode}")
        await self._async_send(
            on=bool(self.status and self.status.on),
            mode=self._effective_mode(),
            fan=PRESET_TO_FAN[preset_mode],
            temperature=self._last_temperature,
        )

    async def async_set_temperature(self, **kwargs) -> None:
        temperature = kwargs.get("temperature")
        if temperature is None:
            return
        temperature = int(round(temperature))
        mode = self._effective_mode()
        low, high = protocol.temperature_bounds(mode)
        if not low <= temperature <= high:
            raise HomeAssistantError(
                f"i-EZ: temperature must be between {low} and {high} °C in "
                f"{mode.name.lower()} mode (got {temperature} °C)"
            )
        await self._async_send(
            on=bool(self.status and self.status.on), mode=mode, fan=self._last_fan, temperature=temperature
        )

    async def _async_send(self, *, on: bool, mode: protocol.Mode, fan: protocol.Fan, temperature: int) -> None:
        """Send one command; protocol problems are surfaced as HA service errors."""
        try:
            await self.coordinator.async_control([self._address], on=on, mode=mode, fan=fan, temperature=temperature)
        except protocol.IezuProtocolError as err:
            _LOGGER.error("i-EZ unit %s rejected the command: %s", self._address, err)
            raise HomeAssistantError(f"i-EZ: controller rejected the command: {err}") from err
        except ConnectionError as err:
            _LOGGER.error("i-EZ unit %s could not be reached: %s", self._address, err)
            raise HomeAssistantError(
                f"i-EZ: controller {self.coordinator.host.ip} is not reachable"
            ) from err

        self._last_mode = mode
        self._last_fan = fan
        self._last_temperature = temperature
