"""Actions for BlueLink thermostats."""

import voluptuous as vol

from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, service

from .BluelinkClient import SCHEDULE_PERIODS
from .const import DOMAIN

SET_SCHEDULE = "set_schedule"


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SET_SCHEDULE,
        entity_domain=CLIMATE_DOMAIN,
        schema={
            vol.Required("days"): vol.All(cv.weekdays, vol.Length(min=1)),
            vol.Required("period"): vol.In(SCHEDULE_PERIODS),
            vol.Optional("start_time"): cv.time,
            vol.Optional("heat_c"): vol.Coerce(float),
            vol.Optional("cool_c"): vol.Coerce(float),
            vol.Optional("based_on"): dict,
        },
        func="async_set_schedule",
    )
