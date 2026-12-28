"""Setup, login, polling and state, against the simulated cloud."""

import pytest

from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry, entity_registry

from custom_components.bluelink_thermostat.const import DOMAIN
from tests.simulator import HALF_DEGREE_SERIAL, PASSWORD, UUID

CLIMATE = "climate.hallway"


def online_id(hass):
    return entity_registry.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{UUID}_online")


async def test_entities(hass, entry):
    assert entry.state is ConfigEntryState.LOADED
    state = hass.states.get(CLIMATE)
    assert state.state == "heat"
    attrs = state.attributes
    assert attrs["current_temperature"] == 20.0
    assert attrs["temperature"] == 21.0
    assert (attrs["min_temp"], attrs["max_temp"], attrs["target_temp_step"]) == (7, 32, 0.5)
    assert attrs["fan_mode"] == "auto"
    assert attrs["fan_modes"] == ["auto", "on", "circulate"]
    assert attrs["preset_mode"] == "schedule"
    assert attrs["hvac_modes"] == ["off", "heat", "cool"]
    assert hass.states.get(online_id(hass)).state == "on"
    device = device_registry.async_get(hass).async_get_device_by_identifier((DOMAIN, UUID), entry.entry_id)
    assert (device.name, device.manufacturer, device.serial_number) == ("Hallway", "Braeburn", HALF_DEGREE_SERIAL)


@pytest.mark.parametrize("state, action", [
    ({}, "heating"),  # The room is at 20 °C and the setpoint is 21 °C
    ({"User_Setting_03": "1"}, "heating"),
    ({"User_Setting_04": "38"}, "idle"),
    ({"User_Setting_04": "38", "User_Setting_03": "1"}, "fan"),
    ({"User_Setting_02": "2"}, "idle"),
    ({"User_Setting_02": "2", "User_Setting_05": "38"}, "cooling"),
    ({"User_Setting_02": "0"}, "off"),
    ({"User_Setting_02": "0", "User_Setting_03": "1"}, "fan"),
    ({"Status_07": ""}, None),
])
async def test_what_is_running(hass, entry, sim, state, action):
    sim.state.update(state)
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE).attributes.get("hvac_action") == action


async def test_unload(hass, entry):
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass.states.get(CLIMATE).state == "unavailable"


async def test_offline_thermostat(hass, entry, sim):
    sim.online = False
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE).state == "unavailable"
    assert hass.states.get(online_id(hass)).state == "off"


async def test_missing_values_are_unknown(hass, entry, sim):
    sim.state = {"Installer_Setting_09": "0"}
    await entry.runtime_data.async_refresh()
    state = hass.states.get(CLIMATE)
    assert state.state == "unknown"
    for name in ("current_temperature", "temperature", "fan_mode", "preset_mode"):
        assert state.attributes[name] is None, name


async def test_unknown_unit_has_no_setpoint(hass, entry, sim):
    del sim.state["Installer_Setting_09"]
    await entry.runtime_data.async_refresh()
    assert not hass.states.get(CLIMATE).attributes["supported_features"] & 1
    assert hass.states.get(CLIMATE).attributes.get("temperature") is None


async def test_no_setpoint_when_off(hass, entry, sim):
    sim.state["User_Setting_02"] = "0"
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE).attributes["temperature"] is None
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 20}, blocking=True)
    assert sim.writes == []


async def test_out_of_range_setpoint_is_refused(hass, entry, sim):
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 33}, blocking=True)
    assert sim.writes == []


async def test_expired_token_recovers(hass, entry, sim):
    sim.token = "token-2"
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success


async def test_rate_limit_backs_off(hass, entry, sim):
    sim.fail_status = 429
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    sim.fail_status = None
    # Still waiting, so this doesn't reach the server.
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success


async def test_outage_then_recovery(hass, entry, sim):
    sim.fail_status = 404
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE).state == "unavailable"
    sim.fail_status = None
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE).state == "heat"


async def test_changed_password_asks_to_log_in_again(hass, entry, sim):
    sim.token, sim.password = "token-2", "new"
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    [flow] = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == SOURCE_REAUTH

    configure = hass.config_entries.flow.async_configure
    result = await configure(flow["flow_id"], {"password": "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    result = await configure(flow["flow_id"], {"password": "new"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data["password"] == "new"
    assert hass.states.get(CLIMATE).state == "heat"


@pytest.mark.parametrize("password, status, error", [
    ("wrong", None, "invalid_auth"),
    (PASSWORD, 503, "cannot_connect"),
    (PASSWORD, 404, "unknown"),
])
async def test_login_errors(hass, sim, password, status, error):
    sim.fail_status = status
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER},
        data={"username": "me@example.com", "password": password})
    assert result["errors"] == {"base": error}


async def test_same_account_twice(hass, entry):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER},
        data={"username": "me@example.com", "password": PASSWORD})
    assert result["reason"] == "already_configured"
