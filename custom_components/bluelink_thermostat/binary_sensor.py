"""Binary sensors for BlueLink thermostats."""

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .BluelinkClient import REMINDERS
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
    async_add_per_thermostat(entry, async_add_entities, BluelinkBatterySensor)
    async_add_per_thermostat(
        entry,
        async_add_entities,
        BluelinkHeatPumpSensor,
        lambda thermostat: thermostat.status.is_heat_pump,
    )
    for reminder in REMINDERS:
        async_add_per_thermostat(
            entry,
            async_add_entities,
            lambda coordinator, uuid, reminder=reminder: BluelinkReminderSensor(
                coordinator, uuid, reminder
            ),
            lambda thermostat, reminder=reminder: (
                reminder in thermostat.status.reminders
            ),
        )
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


class BluelinkBatterySensor(BluelinkEntity, BinarySensorEntity):
    """Whether the thermostat's batteries need replacing."""

    _attr_device_class = BinarySensorDeviceClass.BATTERY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = f"{uuid}_battery"

    @property
    def available(self) -> bool:
        """Return whether the value is current."""
        return super().available and self.thermostat.available

    @property
    def is_on(self) -> bool | None:
        """Return whether the batteries are low."""
        return self.thermostat.status.battery_low


class BluelinkHeatPumpSensor(BluelinkEntity, BinarySensorEntity):
    """Whether the thermostat warns that the heat pump needs checking."""

    _attr_translation_key = "heat_pump_check"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = f"{uuid}_heat_pump_check"

    @property
    def available(self) -> bool:
        """Return whether the value is current."""
        return super().available and self.thermostat.available

    @property
    def is_on(self) -> bool | None:
        """Return whether there is a warning."""
        return self.thermostat.status.heat_pump_check


class BluelinkReminderSensor(BluelinkEntity, BinarySensorEntity):
    """Whether one of the thermostat's reminders to change something is due.

    It is unknown if the reminder has since been turned off at the thermostat.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: BluelinkCoordinator, uuid: str, reminder: str
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uuid)
        self._reminder = reminder
        self._attr_translation_key = reminder
        self._attr_unique_id = f"{uuid}_{reminder}"

    @property
    def available(self) -> bool:
        """Return whether the value is current."""
        return super().available and self.thermostat.available

    @property
    def is_on(self) -> bool | None:
        """Return whether the reminder is due."""
        return self.thermostat.status.reminders.get(self._reminder)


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
        enabled = self.thermostat.device.raw.get("geofence_enabled")
        return enabled if isinstance(enabled, bool) else None
