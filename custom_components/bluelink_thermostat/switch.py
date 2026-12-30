"""Switch for a heat pump's emergency heat."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from .BluelinkClient import AUTO_MODES, EMERGENCY_HEAT, SYSTEM_MODE_TO_VALUE
from .coordinator import BluelinkConfigEntry, BluelinkCoordinator
from .entity import BluelinkEntity, async_add_per_thermostat
from .setpoint import async_request_mode, current_mode

PARALLEL_UPDATES = 0

PREVIOUS_MODE = "previous_mode"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BluelinkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the switches."""
    async_add_per_thermostat(
        entry,
        async_add_entities,
        BluelinkEmergencyHeatSwitch,
        lambda thermostat: thermostat.status.has_emergency_heat,
    )


class BluelinkEmergencyHeatSwitch(BluelinkEntity, SwitchEntity, RestoreEntity):
    """Heats with only the backup heat source, not the heat pump.

    This is a system mode on the thermostat, but Home Assistant has none like it,
    so the climate entity shows it as heat.
    """

    _attr_translation_key = "emergency_heat"

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the switch."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = f"{uuid}_emergency_heat"
        # The mode to go back to, once that is known.
        self._previous = "heat"

    async def async_added_to_hass(self) -> None:
        """Restore the previous mode, in case emergency heat is on now."""
        await super().async_added_to_hass()
        if (stored := await self.async_get_last_extra_data()) is not None:
            mode = stored.as_dict().get(PREVIOUS_MODE)
            if mode in SYSTEM_MODE_TO_VALUE and mode != EMERGENCY_HEAT:
                self._previous = mode
        self._remember_mode()

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Return what to keep when Home Assistant restarts."""
        return RestoredExtraData({PREVIOUS_MODE: self._previous})

    @callback
    def _handle_coordinator_update(self) -> None:
        """Note the mode, then write the new state."""
        self._remember_mode()
        super()._handle_coordinator_update()

    def _remember_mode(self) -> None:
        if not self.available:
            return
        mode = current_mode(self.coordinator, self._uuid)
        if mode in AUTO_MODES:
            mode = "auto"
        if mode in SYSTEM_MODE_TO_VALUE and mode != EMERGENCY_HEAT:
            self._previous = mode

    @property
    def available(self) -> bool:
        """Return whether the thermostat is online, or was a moment ago."""
        return super().available and self.thermostat.available

    @property
    def is_on(self) -> bool:
        """Return whether the thermostat is in emergency heat."""
        return current_mode(self.coordinator, self._uuid) == EMERGENCY_HEAT

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Change to emergency heat."""
        await async_request_mode(self.coordinator, self._uuid, EMERGENCY_HEAT)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Go back to the previous mode."""
        if not self.is_on:
            return
        mode = self._previous
        if mode == "auto" and not self.thermostat.status.has_auto:
            mode = "heat"  # Auto was disabled meanwhile
        await async_request_mode(self.coordinator, self._uuid, mode)
