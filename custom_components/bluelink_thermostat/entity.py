"""Base entity for the BlueLink thermostat integration."""

from collections.abc import Callable

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import BluelinkConfigEntry, BluelinkCoordinator, Thermostat


class BluelinkEntity(CoordinatorEntity[BluelinkCoordinator]):
    """An entity belonging to one thermostat."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._uuid = uuid
        device = self.thermostat.device
        product = device.raw.get("product") or {}
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, uuid)},
            name=device.name,
            manufacturer=(product.get("vendor") or {}).get("name") or "Braeburn",
            model=product.get("name"),
            serial_number=device.serial_number or None,
            sw_version=device.firmware_version or None,
        )

    @property
    def thermostat(self) -> Thermostat:
        """Return the thermostat's latest state."""
        return self.coordinator.data[self._uuid]

    @property
    def available(self) -> bool:
        """Return whether the thermostat is still on the account."""
        return super().available and self._uuid in self.coordinator.data


@callback
def async_add_per_thermostat(
    entry: BluelinkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: Callable[[BluelinkCoordinator, str], BluelinkEntity],
    supported: Callable[[Thermostat], bool] = lambda thermostat: True,
) -> None:
    """Add an entity for each thermostat that supports it.

    This includes any that appear, or start to support it, later.
    """
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def add_new() -> None:
        if new := {
            uuid
            for uuid, thermostat in coordinator.data.items()
            if uuid not in known and supported(thermostat)
        }:
            known.update(new)
            async_add_entities(factory(coordinator, uuid) for uuid in new)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))
