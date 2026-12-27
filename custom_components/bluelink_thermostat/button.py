"""Buttons for BlueLink thermostats."""

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import PRESET_HOLD, PRESET_SCHEDULE
from .coordinator import BluelinkConfigEntry, BluelinkCoordinator
from .entity import BluelinkEntity, async_add_per_thermostat
from .preset import async_request_preset, current_preset

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BluelinkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buttons."""
    async_add_per_thermostat(entry, async_add_entities, BluelinkCancelHoldButton)


class BluelinkCancelHoldButton(BluelinkEntity, ButtonEntity):
    """Releases a hold, so that the thermostat follows its schedule again."""

    _attr_translation_key = "cancel_hold"

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the button."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = f"{uuid}_cancel_hold"

    @property
    def available(self) -> bool:
        """Return whether there is a hold to cancel."""
        return (
            super().available
            and self.thermostat.online
            and current_preset(self.coordinator, self._uuid) == PRESET_HOLD
        )

    async def async_press(self) -> None:
        """Cancel the hold."""
        async_request_preset(self.coordinator, self._uuid, PRESET_SCHEDULE)
