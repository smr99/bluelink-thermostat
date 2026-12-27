"""Climate entity for BlueLink thermostats."""

from datetime import time
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_TENTHS, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from .BluelinkClient import FAN_MODE_TO_VALUE, ThermostatStatus
from .const import DOMAIN, PRESET_HOLD, PRESET_OVERRIDE, PRESET_SCHEDULE
from .coordinator import BluelinkConfigEntry, BluelinkCoordinator
from .entity import BluelinkEntity, async_add_per_thermostat
from .preset import async_request_preset, current_preset
from .schedule import async_edit_period
from .writer import Change

PARALLEL_UPDATES = 0

MODE = "mode"
FAN = "fan"
# Heat and cool setpoints are separate settings on the thermostat.
SETPOINTS = {HVACMode.HEAT: "heat_setpoint", HVACMode.COOL: "cool_setpoint"}

# The client's mode names are the same as Home Assistant's.
HVAC_MODES = [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL]

LAST_MODE = "last_mode"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BluelinkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the climate entities."""
    async_add_per_thermostat(entry, async_add_entities, BluelinkClimate)


class BluelinkClimate(BluelinkEntity, ClimateEntity, RestoreEntity):
    """A BlueLink thermostat."""

    _attr_name = None
    _attr_translation_key = "thermostat"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_precision = PRECISION_TENTHS
    _attr_target_temperature_step = 0.5
    _attr_hvac_modes = HVAC_MODES
    _attr_fan_modes = list(FAN_MODE_TO_VALUE)
    _attr_preset_modes = [PRESET_SCHEDULE, PRESET_HOLD, PRESET_OVERRIDE]

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = uuid
        self._writer = coordinator.writer(uuid)
        # The mode to turn on in: the last one used, once that is known.
        self._last_mode = HVACMode.HEAT

    async def async_added_to_hass(self) -> None:
        """Restore the last mode used, in case the thermostat is off now."""
        await super().async_added_to_hass()
        if (stored := await self.async_get_last_extra_data()) is not None:
            mode = stored.as_dict().get(LAST_MODE)
            if mode in SETPOINTS:
                self._last_mode = HVACMode(mode)
        self._remember_mode()

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Return what to keep when Home Assistant restarts."""
        return RestoredExtraData({LAST_MODE: self._last_mode.value})

    @callback
    def _handle_coordinator_update(self) -> None:
        """Note the mode, then write the new state."""
        self._remember_mode()
        super()._handle_coordinator_update()

    def _remember_mode(self) -> None:
        if self.available and (mode := self.hvac_mode) in SETPOINTS:
            self._last_mode = mode

    @property
    def _status(self) -> ThermostatStatus:
        return self.thermostat.status

    @property
    def available(self) -> bool:
        """Return whether the thermostat is online."""
        return super().available and self.thermostat.online

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Return the supported features.

        Setpoints are only offered in Celsius: how a thermostat set to
        Fahrenheit encodes them hasn't been confirmed.
        """
        features = (
            ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if self._status.is_celsius:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        return features

    @property
    def native_current_temperature(self) -> float | None:
        """Return the room temperature."""
        if "Status_01" not in self._status.raw:
            return None
        return self._status.temperature_c

    @property
    def min_temp(self) -> float:
        """Return the lowest setpoint the thermostat accepts."""
        limits = self._status.setpoint_limits_c
        return limits[0] if limits else super().min_temp

    @property
    def max_temp(self) -> float:
        """Return the highest setpoint the thermostat accepts."""
        limits = self._status.setpoint_limits_c
        return limits[1] if limits else super().max_temp

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return the system mode."""
        mode = self._writer.pending(MODE) or self._status.system_mode
        return HVACMode(mode) if mode in HVAC_MODES else None

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return what the equipment is doing, as last reported."""
        activity = self._status.activity
        if activity == HVACAction.IDLE and self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        return HVACAction(activity) if activity else None

    @property
    def native_target_temperature(self) -> float | None:
        """Return the setpoint for the current mode."""
        if self.hvac_mode in (None, HVACMode.OFF) or not self._status.is_celsius:
            return None
        if (pending := self._writer.pending(SETPOINTS[self.hvac_mode])) is not None:
            return pending
        return self._status.setpoint_for_mode(self.hvac_mode, default=None)

    @property
    def fan_mode(self) -> str | None:
        """Return the fan mode."""
        if pending := self._writer.pending(FAN):
            return pending
        if "User_Setting_03" not in self._status.raw:
            return None
        mode = self._status.fan_mode
        return mode if mode in FAN_MODE_TO_VALUE else None

    @property
    def preset_mode(self) -> str | None:
        """Return whether the schedule, a hold or an override is in effect."""
        return current_preset(self.coordinator, self._uuid)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Change the system mode."""
        mode = hvac_mode.value
        device = self.thermostat.device
        self._writer.async_request(
            Change(
                MODE,
                mode,
                f"mode to {mode}",
                lambda: self.coordinator.client.set_system_mode(device, mode),
                lambda status: status.system_mode == mode,
            )
        )

    async def async_turn_on(self) -> None:
        """Turn on in the last mode used. By default this would always heat."""
        await self.async_set_hvac_mode(self._last_mode)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Change the fan mode."""
        device = self.thermostat.device
        self._writer.async_request(
            Change(
                FAN,
                fan_mode,
                f"fan to {fan_mode}",
                lambda: self.coordinator.client.set_fan_mode(device, fan_mode),
                lambda status: status.fan_mode == fan_mode,
            )
        )

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Change the setpoint, and optionally the mode first."""
        mode = kwargs.get(ATTR_HVAC_MODE) or self.hvac_mode
        if mode not in (HVACMode.HEAT, HVACMode.COOL):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_setpoint_when_off"
            )
        if mode != self.hvac_mode:
            await self.async_set_hvac_mode(HVACMode(mode))

        mode = HVACMode(mode).value
        celsius = round(kwargs[ATTR_TEMPERATURE] * 2) / 2
        device = self.thermostat.device
        self._writer.async_request(
            Change(
                SETPOINTS[HVACMode(mode)],
                celsius,
                f"{mode} setpoint to {celsius:g} °C",
                lambda: self.coordinator.client.set_setpoint(device, celsius, mode),
                lambda status: status.setpoint_for_mode(mode) == celsius,
                after=MODE,
            )
        )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Follow the schedule, or engage a hold or override."""
        async_request_preset(self.coordinator, self._uuid, preset_mode)

    async def async_set_schedule(
        self,
        days: list[str],
        period: str,
        start_time: time | None = None,
        heat_c: float | None = None,
        cool_c: float | None = None,
        based_on: dict[str, Any] | None = None,
    ) -> None:
        """Change one period of the schedule on some days."""
        async_edit_period(
            self.coordinator,
            self._uuid,
            days,
            period,
            start_time=start_time,
            heat_c=heat_c,
            cool_c=cool_c,
            based_on=based_on,
        )
