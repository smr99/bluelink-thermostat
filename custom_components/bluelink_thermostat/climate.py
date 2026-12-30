"""Climate entity for BlueLink thermostats."""

from datetime import time
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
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

from .BluelinkClient import (
    EMERGENCY_HEAT,
    FAHRENHEIT,
    FAN_MODE_TO_VALUE,
    FAN_PROGRAM,
    HUMIDITY_LIMITS,
    ThermostatStatus,
)
from .const import DOMAIN, PRESET_HOLD, PRESET_OVERRIDE, PRESET_SCHEDULE
from .coordinator import BluelinkConfigEntry, BluelinkCoordinator
from .entity import BluelinkEntity, async_add_per_thermostat
from .humidity import (
    async_request_humidity,
    current_humidity_setpoint,
    humidity_kind,
)
from .preset import async_request_preset, current_preset
from .schedule import async_edit_period
from .setpoint import (
    async_request_mode,
    async_request_setpoints,
    current_mode,
    current_setpoint,
)
from .writer import Change

PARALLEL_UPDATES = 0

FAN = "fan"
LAST_MODE = "last_mode"

# By the client's names for them. Emergency heat has its own switch.
HVAC_MODES = {
    "off": HVACMode.OFF,
    "heat": HVACMode.HEAT,
    "cool": HVACMode.COOL,
    EMERGENCY_HEAT: HVACMode.HEAT,
    "auto": HVACMode.HEAT_COOL,  # As requested. These two are as reported.
    "auto_heat": HVACMode.HEAT_COOL,
    "auto_cool": HVACMode.HEAT_COOL,
}
MODES_ON = (HVACMode.HEAT, HVACMode.COOL, HVACMode.HEAT_COOL)


def _invalid(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )


def _client_mode(hvac_mode: HVACMode) -> str:
    """Return the client's name for a mode to change to."""
    return "auto" if hvac_mode == HVACMode.HEAT_COOL else hvac_mode.value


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
    _attr_precision = PRECISION_TENTHS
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
            if mode in MODES_ON:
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
        if self.available and (mode := self.hvac_mode) in MODES_ON:
            self._last_mode = mode

    @property
    def _status(self) -> ThermostatStatus:
        return self.thermostat.status

    @property
    def available(self) -> bool:
        """Return whether the thermostat is online, or was a moment ago."""
        return super().available and self.thermostat.available

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Return the supported features."""
        features = (
            ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if self._status.scale:  # Otherwise how it stores them is unknown
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
            if HVACMode.HEAT_COOL in self.hvac_modes:
                features |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        if self._status.humidity_controls:
            features |= ClimateEntityFeature.TARGET_HUMIDITY
        return features

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """Return the modes that the thermostat has."""
        modes = [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL]
        if self._status.has_auto or self.hvac_mode == HVACMode.HEAT_COOL:
            modes.append(HVACMode.HEAT_COOL)
        return modes

    @property
    def native_temperature_unit(self) -> str:
        """Return the thermostat's own unit, so that setpoints are exact."""
        if self._status.unit == FAHRENHEIT:
            return UnitOfTemperature.FAHRENHEIT
        return UnitOfTemperature.CELSIUS

    @property
    def target_temperature_step(self) -> float | None:
        """Return the smallest change to a setpoint."""
        return scale.step if (scale := self._status.scale) else None

    @property
    def native_current_temperature(self) -> float | None:
        """Return the room temperature."""
        status = self._status
        return (
            status.temperature_f if status.unit == FAHRENHEIT else status.temperature_c
        )

    @property
    def min_temp(self) -> float:
        """Return the lowest setpoint the thermostat accepts."""
        limits = self._status.setpoint_limits(self.hvac_mode)
        return limits[0] if limits else super().min_temp

    @property
    def max_temp(self) -> float:
        """Return the highest setpoint the thermostat accepts."""
        limits = self._status.setpoint_limits(self.hvac_mode)
        return limits[1] if limits else super().max_temp

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return the system mode."""
        return HVAC_MODES.get(current_mode(self.coordinator, self._uuid))

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return what the equipment is doing, as last reported."""
        activity = self._status.activity
        if activity == HVACAction.IDLE and self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        return HVACAction(activity) if activity else None

    @property
    def native_target_temperature(self) -> float | None:
        """Return the setpoint, in the modes that have only one."""
        if self.hvac_mode not in (HVACMode.HEAT, HVACMode.COOL):
            return None
        return current_setpoint(self.coordinator, self._uuid, self.hvac_mode.value)

    @property
    def native_target_temperature_low(self) -> float | None:
        """Return the heat setpoint, in the mode that has both."""
        if self.hvac_mode != HVACMode.HEAT_COOL:
            return None
        return current_setpoint(self.coordinator, self._uuid, "heat")

    @property
    def native_target_temperature_high(self) -> float | None:
        """Return the cool setpoint, in the mode that has both."""
        if self.hvac_mode != HVACMode.HEAT_COOL:
            return None
        return current_setpoint(self.coordinator, self._uuid, "cool")

    @property
    def current_humidity(self) -> int | None:
        """Return the room humidity."""
        return self._status.humidity

    @property
    def target_humidity(self) -> int | None:
        """Return the setpoint to humidify or dehumidify to."""
        kind = humidity_kind(self.coordinator, self._uuid)
        if kind is None:
            return None
        return current_humidity_setpoint(self.coordinator, self._uuid, kind)

    @property
    def min_humidity(self) -> int:
        """Return the lowest humidity setpoint the thermostat accepts."""
        return self._humidity_limits[0]

    @property
    def max_humidity(self) -> int:
        """Return the highest humidity setpoint the thermostat accepts."""
        return self._humidity_limits[1]

    @property
    def _humidity_limits(self) -> tuple[int, int]:
        if kind := humidity_kind(self.coordinator, self._uuid):
            return HUMIDITY_LIMITS[kind]
        # The thermostat uses both, and is off
        return HUMIDITY_LIMITS["humidify"][0], HUMIDITY_LIMITS["dehumidify"][1]

    @property
    def fan_modes(self) -> list[str]:
        """Return the fan modes that the thermostat has."""
        program = self._status.has_fan_program or self.fan_mode == FAN_PROGRAM
        return [mode for mode in FAN_MODE_TO_VALUE if program or mode != FAN_PROGRAM]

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
        await async_request_mode(
            self.coordinator, self._uuid, _client_mode(hvac_mode)
        )

    async def async_turn_on(self) -> None:
        """Turn on in the last mode used. By default this would always heat."""
        mode = self._last_mode
        if mode not in self.hvac_modes:
            mode = HVACMode.HEAT  # Auto was disabled meanwhile
        await self.async_set_hvac_mode(mode)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Change the fan mode."""
        device = self.thermostat.device
        await self._writer.async_request(
            Change(
                FAN,
                fan_mode,
                f"fan to {fan_mode}",
                lambda: self.coordinator.client.set_fan_mode(device, fan_mode),
                lambda status: status.fan_mode == fan_mode,
            )
        )

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Change the setpoint, or both, and optionally the mode first."""
        mode = kwargs.get(ATTR_HVAC_MODE) or self.hvac_mode
        if mode not in MODES_ON:
            raise _invalid("no_setpoint_when_off")
        if mode == HVACMode.HEAT_COOL:
            given = {
                "heat": kwargs.get(ATTR_TARGET_TEMP_LOW),
                "cool": kwargs.get(ATTR_TARGET_TEMP_HIGH),
            }
        else:
            given = {HVACMode(mode).value: kwargs.get(ATTR_TEMPERATURE)}
        if None in given.values():
            raise _invalid("wrong_setpoints_for_mode")

        status = self._status
        scale = status.scale
        try:
            # As the thermostat will store them.
            wanted = {
                kind: scale.decode(scale.encode(degrees))
                for kind, degrees in given.items()
            }
        except ValueError as err:  # Home Assistant's own check lets NaN through
            raise _invalid("not_a_setpoint") from err
        if (gap := status.setpoint_gap) is not None:
            if len(wanted) == 1:
                wanted |= self._moved_out_of_the_way(gap, **wanted)
            elif wanted["cool"] - wanted["heat"] < gap:
                raise _invalid("setpoint_gap", gap=str(gap), unit=scale.unit)
        # Home Assistant has only checked them against the current mode's limits.
        for kind, degrees in wanted.items():
            limits = status.setpoint_limits(kind)
            if limits and not limits[0] <= degrees <= limits[1]:
                raise _invalid(
                    "setpoint_limits",
                    mode=kind.capitalize(),
                    low=f"{limits[0]:g}",
                    high=f"{limits[1]:g}",
                    unit=scale.unit,
                )

        new_mode = _client_mode(HVACMode(mode)) if mode != self.hvac_mode else None
        await async_request_setpoints(
            self.coordinator, self._uuid, **wanted, mode=new_mode
        )

    def _moved_out_of_the_way(
        self, gap: int, heat: float | None = None, cool: float | None = None
    ) -> dict[str, float]:
        """Return the other setpoint if the new one is too close to it.

        It isn't shown, as it isn't for the current mode. So move it, as the app
        and the thermostat itself do, instead of refusing.
        """
        if heat is not None:
            other = current_setpoint(self.coordinator, self._uuid, "cool")
            if other is not None and other - heat < gap:
                return {"cool": heat + gap}
        if cool is not None:
            other = current_setpoint(self.coordinator, self._uuid, "heat")
            if other is not None and cool - other < gap:
                return {"heat": cool - gap}
        return {}

    async def async_set_humidity(self, humidity: int) -> None:
        """Change the setpoint to humidify or dehumidify to."""
        # Home Assistant has checked it against the limits
        kind = humidity_kind(self.coordinator, self._uuid)
        if kind is None:
            raise _invalid("no_humidity_when_off")
        await async_request_humidity(self.coordinator, self._uuid, kind, humidity)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Follow the schedule, or engage a hold or override."""
        await async_request_preset(self.coordinator, self._uuid, preset_mode)

    async def async_set_schedule(
        self,
        days: list[str],
        period: str,
        start_time: time | None = None,
        heat: float | None = None,
        cool: float | None = None,
        based_on: dict[str, Any] | None = None,
    ) -> None:
        """Change one period of the schedule on some days."""
        await async_edit_period(
            self.coordinator,
            self._uuid,
            days,
            period,
            start_time=start_time,
            heat=heat,
            cool=cool,
            based_on=based_on,
        )
