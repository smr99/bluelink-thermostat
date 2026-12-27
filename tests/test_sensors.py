"""Sensors and diagnostics, against the simulated cloud."""

import json

from homeassistant.helpers import entity_registry

from custom_components.bluelink_thermostat.const import DOMAIN
from custom_components.bluelink_thermostat.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.simulator import PASSWORD, UUID

OFF_BY_DEFAULT = {
    "wifi_ssid": "private-wifi", "timezone": "US/Eastern", "state_version": "7",
    "mcu_update_attempt": "0", "mcu_update_last_version": "7.1", "geofence_enabled": "off",
}


def entity_id(hass, key):
    platform = "binary_sensor" if key == "geofence_enabled" else "sensor"
    found = entity_registry.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{UUID}_{key}")
    assert found, key
    return found


def value(hass, key):
    return hass.states.get(entity_id(hass, key)).state


async def test_default_sensors(hass, entry, sim):
    assert float(value(hass, "temperature")) == 20
    assert value(hass, "override_until") == "unknown"
    assert value(hass, "last_seen") == "2026-12-26T00:00:00+00:00"
    for key in OFF_BY_DEFAULT:
        assert hass.states.get(entity_id(hass, key)) is None


async def test_sensors_that_start_off(hass, entry):
    registry = entity_registry.async_get(hass)
    for key in OFF_BY_DEFAULT:
        registry.async_update_entity(entity_id(hass, key), disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert {key: value(hass, key) for key in OFF_BY_DEFAULT} == OFF_BY_DEFAULT


async def test_override_end_time(hass, entry, sim):
    sim.state.update({"Status_05": "1", "Status_06": "22:00"})
    await entry.runtime_data.async_refresh()
    assert value(hass, "override_until") == "22:00"


async def test_schedule(hass, entry):
    state = hass.states.get(entity_id(hass, "schedule"))
    assert state.state == "evening"
    programs = {k: v for k, v in state.attributes.items() if k.startswith("program_")}
    assert len(programs) == 7
    assert programs["program_7"] == {
        "morning": {"time": "07:00", "heat_c": 20, "cool_c": 25},
        "day": {"time": "08:00", "heat_c": 20, "cool_c": 23},
        "evening": {"time": "18:00", "heat_c": 20, "cool_c": 25},
        "night": {"time": "22:00", "heat_c": 15, "cool_c": 28},
    }


async def test_offline(hass, entry, sim):
    sim.online = False
    await entry.runtime_data.async_refresh()
    assert value(hass, "temperature") == "unavailable"
    assert value(hass, "override_until") == "unavailable"
    # Most useful when the thermostat is offline
    assert value(hass, "last_seen") == "2026-12-26T00:00:00+00:00"


async def test_missing_values_are_unknown(hass, entry, sim):
    sim.state = {}
    await entry.runtime_data.async_refresh()
    for key in ("temperature", "override_until", "schedule"):
        assert value(hass, key) == "unknown", key


async def test_diagnostics_has_raw_data_but_nothing_private(hass, entry):
    result = await async_get_config_entry_diagnostics(hass, entry)
    [thermostat] = result["thermostats"]
    assert thermostat["model"] == "Simulated"
    assert thermostat["status"]["Status_01"] == "6800"
    assert thermostat["device"]["firmware_version"] == "7.1"
    text = json.dumps(result).lower()
    for private in ("me@example.com", PASSWORD, UUID, "sim1", "hallway",
                    "private-wifi", "private-owner", "12.34567"):
        assert private.lower() not in text, private
