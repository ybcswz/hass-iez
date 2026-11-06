"""Common entity base for i-EZ devices."""

from __future__ import annotations

from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import IezuCoordinator


class IezuControllerEntity(CoordinatorEntity[IezuCoordinator]):
    """Entity that represents the i-EZ controller itself."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: IezuCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.host.mac_hex)},
            name=f"i-EZ {coordinator.host.mac_hex}",
            manufacturer=MANUFACTURER,
            model="i-EZ / Hi-MIT controller",
            sw_version=None,
            connections={(CONNECTION_NETWORK_MAC, _normalise_mac(coordinator.host.mac_hex))},
        )

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and self.coordinator.host.available


class IezuUnitEntity(CoordinatorEntity[IezuCoordinator]):
    """Entity that represents one indoor air conditioning unit (address 0..255)."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: IezuCoordinator, address: int, unit_name: str | None = None) -> None:
        super().__init__(coordinator)
        self._address = address
        self._attr_unique_id = f"{coordinator.host.mac_hex}-{address}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{coordinator.host.mac_hex}-{address}")},
            name=unit_name or f"Air conditioner {address}",
            manufacturer=MANUFACTURER,
            model="Indoor unit",
            via_device=(DOMAIN, coordinator.host.mac_hex),
        )

    @property
    def address(self) -> int:
        return self._address

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and self.coordinator.host.available


def _normalise_mac(mac_hex: str) -> str:
    """Home Assistant expects colon separated lower case MACs."""
    pairs = [mac_hex.lower()[i : i + 2] for i in range(0, len(mac_hex), 2)]
    return ":".join(pairs)


__all__ = ["IezuControllerEntity", "IezuUnitEntity"]
