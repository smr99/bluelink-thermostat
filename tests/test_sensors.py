"""Sensors and diagnostics, against the simulated cloud."""

import json

import pytest

from homeassistant.helpers import entity_registry
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

from custom_components.bluelink_thermostat.const import DOMAIN
from custom_components.bluelink_thermostat.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.simulator import FAHRENHEIT_STATE, PASSWORD, UUID
from tests.test_writes import call, settle

OFF_BY_DEFAULT = {
    "wifi_ssid": "private-wifi", "timezone": "US/Eastern", "state_version": "7",
    "system_type": "conventional_11", "wifi_version": "19.6.5", "mcu_update_attempt": "0", "mcu_update_last_version": "7.1", "geofence_enabled": "off",
}


def find(hass, key):
    platform = "binary_sensor" if key == "geofence_enabled" else "sensor"
    return entity_registry.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{UUID}_{key}")


def entity_id(hass, key):
    found = find(hass, key)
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


async def test_target_temperature(hass, entry, sim):
    state = hass.states.get(entity_id(hass, "target_temperature"))
    assert state.name == "Hallway Target temperature"
    assert state.attributes["state_class"] == "measurement"  # Needed for statistics
    assert state.attributes["unit_of_measurement"] == "°C"
    assert float(state.state) == 21
    for mode, expected in {"2": 25, "1": 21}.items():
        sim.state["User_Setting_02"] = mode
        await entry.runtime_data.async_refresh()
        assert float(value(hass, "target_temperature")) == expected
    sim.state["User_Setting_02"] = "0"
    await entry.runtime_data.async_refresh()
    assert value(hass, "target_temperature") == "unknown"


async def test_target_temperature_follows_the_climate_entity(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    await call(hass, "set_temperature", temperature=22.5)
    assert float(value(hass, "target_temperature")) == 22.5  # Before it is confirmed
    await settle(hass, entry)
    assert float(value(hass, "target_temperature")) == 22.5
    await call(hass, "set_hvac_mode", hvac_mode="off")
    assert value(hass, "target_temperature") == "unknown"
    await settle(hass, entry)


@pytest.mark.parametrize("units, temperature", [
    (US_CUSTOMARY_SYSTEM, 70), (METRIC_SYSTEM, 21.1)])
async def test_target_temperature_in_fahrenheit(hass, entry, sim, units, temperature):
    hass.config.units = units
    sim.state.update(FAHRENHEIT_STATE)
    await entry.runtime_data.async_refresh()
    state = hass.states.get(entity_id(hass, "target_temperature"))
    assert state.attributes["unit_of_measurement"] == units.temperature_unit
    assert round(float(state.state), 1) == temperature


async def test_no_humidity_sensor(hass, entry, sim):
    assert find(hass, "humidity") is None
    del sim.state["Status_03"]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert find(hass, "humidity") is None


async def test_humidity(hass, entry, sim):
    # A wireless sensor can be added at any time.
    sim.state["Status_03"] = "45"
    for _ in range(2):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
    state = hass.states.get(entity_id(hass, "humidity"))
    assert (state.name, state.state) == ("Hallway Humidity", "45")
    assert state.attributes["unit_of_measurement"] == "%"
    assert state.attributes["state_class"] == "measurement"
    sim.state["Status_03"] = "200"  # Removed again
    await entry.runtime_data.async_refresh()
    assert value(hass, "humidity") == "unknown"
    sim.online = False
    await entry.runtime_data.async_refresh()
    assert value(hass, "humidity") == "unavailable"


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
    assert state.attributes["temperature_unit"] == "°C"
    assert programs["program_7"] == {
        "morning": {"time": "07:00", "heat": 20, "cool": 25},
        "day": {"time": "08:00", "heat": 20, "cool": 23},
        "evening": {"time": "18:00", "heat": 20, "cool": 25},
        "night": {"time": "22:00", "heat": 15, "cool": 28},
    }


async def test_offline(hass, entry, sim):
    sim.online = False
    await entry.runtime_data.async_refresh()
    assert value(hass, "temperature") == "unavailable"
    assert value(hass, "target_temperature") == "unavailable"
    assert value(hass, "override_until") == "unavailable"
    # Most useful when the thermostat is offline
    assert value(hass, "last_seen") == "2026-12-26T00:00:00+00:00"


async def test_missing_values_are_unknown(hass, entry, sim):
    sim.state = {}
    await entry.runtime_data.async_refresh()
    for key in ("temperature", "target_temperature", "override_until", "schedule"):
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
