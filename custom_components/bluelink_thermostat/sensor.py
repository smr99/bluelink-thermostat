"""Sensors for BlueLink thermostats."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    WEEKDAYS,
    EntityCategory,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .BluelinkClient import (
    FAHRENHEIT,
    SCHEDULE_PERIODS,
    SYSTEM_TYPE_BY_VALUE,
)
from .coordinator import BluelinkConfigEntry, BluelinkCoordinator, Thermostat
from .entity import BluelinkEntity, async_add_per_thermostat
from .schedule import (
    SCHEDULE,
    ScheduleEdit,
    current_schedule,
    schedule_attributes,
)
from .setpoint import current_setpoint, setpoint_in_use

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class BluelinkSensorDescription(SensorEntityDescription):
    """Describes a sensor."""

    # Returns None when the thermostat didn't report the value.
    value: Callable[[Thermostat], str | int | float | datetime | None]
    # The value is only meaningful while the thermostat is online.
    needs_online: bool = False
    # Which thermostats get this sensor.
    supported: Callable[[Thermostat], bool] = lambda thermostat: True


def _override_until(thermostat: Thermostat) -> str | None:
    # This is the thermostat's own clock time. The account's timezone can't be
    # used to convert it: the thermostat has a separate daylight saving switch.
    status = thermostat.status
    return status.override_until if status.override_active else None


def _active_relays(thermostat: Thermostat) -> str | None:
    relays = thermostat.status.relays
    return None if relays is None else ", ".join(relays) or "none"


SENSORS = (
    BluelinkSensorDescription(
        key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        value=lambda t: t.status.temperature_c,
        needs_online=True,
    ),
    BluelinkSensorDescription(
        key="humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value=lambda t: t.status.humidity,
        needs_online=True,
        supported=lambda t: t.status.humidity is not None,
    ),
    BluelinkSensorDescription(
        key="outdoor_temperature",
        translation_key="outdoor_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        suggested_display_precision=1,
        value=lambda t: t.status.outdoor_temperature_f,
        needs_online=True,
        supported=lambda t: t.status.outdoor_temperature_f is not None,
    ),
    BluelinkSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda t: t.status.wifi_signal,
        needs_online=True,
    ),
    BluelinkSensorDescription(
        key="active_relays",
        translation_key="active_relays",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=_active_relays,
        needs_online=True,
    ),
    BluelinkSensorDescription(
        key="system_type",
        translation_key="system_type",
        device_class=SensorDeviceClass.ENUM,
        options=list(SYSTEM_TYPE_BY_VALUE.values()),
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda t: t.status.system_type,
    ),
    BluelinkSensorDescription(
        key="override_until",
        translation_key="override_until",
        value=_override_until,
        needs_online=True,
    ),
    BluelinkSensorDescription(
        key="last_seen",
        translation_key="last_seen",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda t: t.last_seen,
    ),
    *(
        BluelinkSensorDescription(
            key=key,
            translation_key=key,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value=value,
        )
        for key, value in {
            "wifi_ssid": lambda t: t.status.wifi_ssid or None,
            "wifi_version": lambda t: t.status.wifi_version or None,
            "timezone": lambda t: t.status.timezone or None,
            "state_version": lambda t: t.status.state_version or None,
            "mcu_update_attempt": lambda t: (
                t.status.mcu_update_attempt
                if "mcu_update_attempt" in t.status.raw
                else None
            ),
            "mcu_update_last_version": lambda t: (
                t.status.mcu_update_last_version or None
            ),
        }.items()
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BluelinkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    for description in SENSORS:
        async_add_per_thermostat(
            entry,
            async_add_entities,
            lambda coordinator, uuid, description=description: BluelinkSensor(
                coordinator, uuid, description
            ),
            description.supported,
        )
    async_add_per_thermostat(entry, async_add_entities, BluelinkTargetSensor)
    async_add_per_thermostat(entry, async_add_entities, BluelinkScheduleSensor)


class BluelinkSensor(BluelinkEntity, SensorEntity):
    """A single value reported by a thermostat."""

    entity_description: BluelinkSensorDescription

    def __init__(
        self,
        coordinator: BluelinkCoordinator,
        uuid: str,
        description: BluelinkSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uuid)
        self.entity_description = description
        self._attr_unique_id = f"{uuid}_{description.key}"

    @property
    def available(self) -> bool:
        """Return whether the value is current."""
        return super().available and (
            self.thermostat.available or not self.entity_description.needs_online
        )

    @property
    def native_value(self) -> str | int | float | datetime | None:
        """Return the value."""
        return self.entity_description.value(self.thermostat)


class BluelinkTargetSensor(BluelinkEntity, SensorEntity):
    """The climate entity's setpoint, for graphs and long-term statistics.

    In auto, it is the one that the thermostat is following now.
    """

    _attr_translation_key = "target_temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = f"{uuid}_target_temperature"

    @property
    def available(self) -> bool:
        """Return whether the setpoint is current."""
        return super().available and self.thermostat.available

    @property
    def native_unit_of_measurement(self) -> str:
        """Return the thermostat's own unit, so that the setpoint is exact."""
        if self.thermostat.status.unit == FAHRENHEIT:
            return UnitOfTemperature.FAHRENHEIT
        return UnitOfTemperature.CELSIUS

    @property
    def native_value(self) -> float | None:
        """Return the setpoint for the current mode, or None if off."""
        kind = setpoint_in_use(self.coordinator, self._uuid)
        return current_setpoint(self.coordinator, self._uuid, kind) if kind else None


class BluelinkScheduleSensor(BluelinkEntity, SensorEntity):
    """The current schedule period, with the stored programmes as attributes.

    Programmes 1 to 7 are Monday to Sunday. The set_schedule action edits them.
    """

    _attr_translation_key = "schedule"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(SCHEDULE_PERIODS)
    _unrecorded_attributes = frozenset(
        {"edit_status", "edited_days", "temperature_unit"}
        | {f"program_{n}" for n in range(1, 8)}
    )

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = f"{uuid}_schedule"

    @property
    def available(self) -> bool:
        """Return whether the period is current."""
        return super().available and self.thermostat.available

    @property
    def native_value(self) -> str | None:
        """Return the period the thermostat is in."""
        return self.thermostat.status.schedule_period

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return every programme, as requested if an edit is in progress."""
        writer = self.coordinator.writer(self._uuid)
        edit: ScheduleEdit | None = writer.pending(SCHEDULE)
        scale = self.thermostat.status.scale
        return {
            **schedule_attributes(current_schedule(self.coordinator, self._uuid)),
            # Of the setpoints above, which are None if this is.
            "temperature_unit": scale.unit if scale else None,
            "edit_status": writer.progress(SCHEDULE),
            "edited_days": [WEEKDAYS[n - 1] for n in sorted(edit.days)] if edit else [],
        }
