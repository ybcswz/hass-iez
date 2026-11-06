"""Binary sensor platform: per unit alarm."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.helpers.entity import EntityCategory

from .const import COORDINATOR, DOMAIN
from .coordinator import IezuCoordinator
from .entity import IezuControllerEntity, IezuUnitEntity


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    coordinator: IezuCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    async_add_entities(
        [IezuControllerConnectivityBinarySensor(coordinator)]
        + [IezuUnitAlarmBinarySensor(coordinator, address) for address in coordinator.addresses],
        True,
    )


class IezuControllerConnectivityBinarySensor(IezuControllerEntity, BinarySensorEntity):
    """On while the controller answers the 15 s keep-alive.

    This is the entity to build automations on when you care about the
    controller itself - a power cut on the air conditioning bus shows up here
    long before the indoor units go stale.
    """

    _attr_name = "Connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        return self.coordinator.host.available


class IezuUnitAlarmBinarySensor(IezuUnitEntity, BinarySensorEntity):
    """On when the indoor unit reports a non zero warning byte."""

    _attr_name = "Alarm"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool | None:
        status = self.coordinator.unit_state(self._address)
        if status is None:
            return None
        return status.alarm
