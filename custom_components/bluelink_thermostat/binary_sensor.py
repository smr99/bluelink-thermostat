"""Binary sensors for BlueLink thermostats."""

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BluelinkConfigEntry, BluelinkCoordinator
from .entity import BluelinkEntity, async_add_per_thermostat

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BluelinkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors."""
    async_add_per_thermostat(entry, async_add_entities, BluelinkOnlineSensor)
    async_add_per_thermostat(entry, async_add_entities, BluelinkGeofenceSensor)


class BluelinkOnlineSensor(BluelinkEntity, BinarySensorEntity):
    """Whether the BlueLink cloud can reach the thermostat."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = f"{uuid}_online"

    @property
    def is_on(self) -> bool:
        """Return whether the thermostat is online."""
        return self.thermostat.online


class BluelinkGeofenceSensor(BluelinkEntity, BinarySensorEntity):
    """Whether BlueLink's own geofencing may change the thermostat."""

    _attr_translation_key = "geofence"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = f"{uuid}_geofence_enabled"

    @property
    def is_on(self) -> bool | None:
        """Return whether geofencing is enabled."""
        return self.thermostat.device.raw.get("geofence_enabled")
