"""The BlueLink thermostat integration."""

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .BluelinkClient import BluelinkClient as Client
from .card import async_setup_card
from .const import DOMAIN
from .coordinator import BluelinkConfigEntry, BluelinkCoordinator
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CALENDAR,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the actions and the schedule card."""
    async_setup_services(hass)
    await async_setup_card(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BluelinkConfigEntry) -> bool:
    """Set up a BlueLink account."""
    client = Client(
        entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD], raise_errors=True
    )
    entry.async_on_unload(client.close)
    coordinator = BluelinkCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BluelinkConfigEntry) -> bool:
    """Unload a BlueLink account."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
