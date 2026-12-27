"""Diagnostics download for the BlueLink thermostat integration."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .coordinator import BluelinkConfigEntry

TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    # Who and where the thermostat is
    "name",
    "uuid",
    "old_uuid",
    "serial_number",
    "owners",
    "latitude",
    "longitude",
    "geofence",
    "geofence_group",
    "WiFiSSID",
    # These contain the uuid
    "pretty_url",
    "device_detail_url",
    # Could hold another service's address or credentials
    "custom_broker",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BluelinkConfigEntry
) -> dict[str, Any]:
    """Return everything the thermostats report, without private details."""
    coordinator = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "last_update_success": coordinator.last_update_success,
        "thermostats": [
            async_redact_data(
                {
                    # Kept because "name" is redacted from the product too.
                    "model": (thermostat.device.raw.get("product") or {}).get("name"),
                    "device": thermostat.device.raw,
                    # Can be newer than the copy in the device record.
                    "status": thermostat.status.raw,
                },
                TO_REDACT,
            )
            for thermostat in coordinator.data.values()
        ],
    }
