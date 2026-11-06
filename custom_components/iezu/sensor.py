"""Sensor platform: return air temperature and controller warning codes."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers.entity import EntityCategory

from .const import COORDINATOR, DOMAIN
from .coordinator import IezuCoordinator
from .entity import IezuControllerEntity, IezuUnitEntity


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    coordinator: IezuCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    entities: list[SensorEntity] = [IezuControllerAddressSensor(coordinator)]
    entities.extend(
        IezuReturnTemperatureSensor(coordinator, address) for address in coordinator.addresses
    )
    entities.extend(IezuWarningCodeSensor(coordinator, address) for address in coordinator.addresses)
    async_add_entities(entities, True)


class IezuReturnTemperatureSensor(IezuUnitEntity, SensorEntity):
    """Room (return air) temperature measured by the indoor unit itself."""

    _attr_name = "Return air temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 0

    @property
    def native_value(self) -> float | None:
        status = self.coordinator.unit_state(self._address)
        if status is None or status.return_temperature <= 0:
            return None
        return float(status.return_temperature)


class IezuWarningCodeSensor(IezuUnitEntity, SensorEntity):
    """Raw warning byte of the status frame; 0 means no alarm.

    The Android client only shows a generic alert, so the numeric code is kept
    as a diagnostic sensor that can be used in automations.
    """

    _attr_name = "Warning code"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:alert-decagram"

    @property
    def native_value(self) -> int | None:
        status = self.coordinator.unit_state(self._address)
        if status is None:
            return None
        return int(status.warning)


class IezuControllerAddressSensor(IezuControllerEntity, SensorEntity):
    """Number of indoor units the controller reported on the bus."""

    _attr_name = "Indoor units"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:air-conditioner"
    _attr_native_unit_of_measurement = "units"

    @property
    def native_value(self) -> int:
        return len(self.coordinator.addresses)
