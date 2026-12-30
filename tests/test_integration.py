"""Setup, login, polling and state, against the simulated cloud."""

import asyncio
import logging
from unittest.mock import Mock

import pytest

from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.translation import async_get_translations

from custom_components.bluelink_thermostat.BluelinkClient import BluelinkClient
from custom_components.bluelink_thermostat.const import DOMAIN
from tests.conftest import SCALE
from tests.simulator import HALF_DEGREE_SERIAL, PASSWORD, UUID
from tests.test_writes import call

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


OFFLINE = "Hallway is unavailable: BlueLink reports it as offline"
GONE = "Hallway is unavailable: it is no longer on the account"
BACK = "Hallway is back online"


@pytest.fixture
def logged(caplog):
    """What was logged about the thermostat's availability."""
    caplog.set_level(logging.INFO)
    return lambda: [r.getMessage() for r in caplog.records
                    if r.getMessage() in (OFFLINE, GONE, BACK) and r.levelno == logging.INFO]


async def test_going_offline_is_logged_once(hass, entry, sim, logged):
    for online in (True, False, False, True, True, False):
        sim.online = online
        await entry.runtime_data.async_refresh()
    assert logged() == [OFFLINE, BACK, OFFLINE]


async def test_going_offline_during_a_change_is_logged_once(hass, entry, sim, logged):
    # Then it is a check of this one thermostat that finds out.
    sim.plan = ["drop"]
    await call(hass, "set_temperature", temperature=22)
    for online, expected in ((False, [OFFLINE]), (True, [OFFLINE, BACK])):
        sim.online = online
        await asyncio.sleep(5 * SCALE)
        assert logged() == expected
        await entry.runtime_data.async_refresh()
        assert logged() == expected


async def test_leaving_the_account_is_logged_once(hass, entry, sim, logged):
    everything = sim.devices
    for devices in (list, list, everything):
        sim.devices = devices
        await entry.runtime_data.async_refresh()
    assert logged() == [GONE, BACK]


async def test_offline_from_the_start_is_logged_once(hass, sim, logged):
    sim.online = False
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER},
        data={"username": "me@example.com", "password": PASSWORD})
    await hass.async_block_till_done()
    await result["result"].runtime_data.async_refresh()
    assert logged() == [OFFLINE]


async def test_outage_says_nothing_about_the_thermostat(hass, entry, sim, logged):
    for status in (503, None):
        sim.fail_status = status
        await entry.runtime_data.async_refresh()
    assert logged() == []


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


async def is_explained(hass, form):
    """Whether every field of a form has a label and a description."""
    texts = await async_get_translations(hass, "en", "config", [DOMAIN])
    step = f"component.{DOMAIN}.config.step.{form['step_id']}"
    return all(texts.get(f"{step}.{kind}.{field}")
               for kind in ("data", "data_description") for field in form["data_schema"].schema)


async def test_login(hass, sim):
    flow = hass.config_entries.flow
    form = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert (form["type"], form["step_id"], form["errors"]) == ("form", "user", {})
    assert await is_explained(hass, form)
    given = {"username": "Me@example.com", "password": PASSWORD}
    result = await flow.async_configure(form["flow_id"], given)
    assert (result["type"], result["title"]) == ("create_entry", "Me@example.com")
    assert result["data"] == given
    assert result["result"].unique_id == "me@example.com"


# The password typed at first, what else is wrong, and what the form then says.
LOGIN_ERRORS = pytest.mark.parametrize("typed, cause, error", [
    ("mistyped", None, "invalid_auth"),
    ("", None, "invalid_auth"),
    (PASSWORD, 503, "cannot_connect"),
    (PASSWORD, 429, "cannot_connect"),
    (PASSWORD, 404, "unknown"),
    (PASSWORD, RuntimeError("a bug"), "unknown"),
])


async def fail_then_log_in(hass, sim, flow_id, user_input, typed, cause, error):
    """Get an error from a login form, then fix the cause and finish it."""
    configure = hass.config_entries.flow.async_configure
    with pytest.MonkeyPatch.context() as patch:
        if isinstance(cause, Exception):
            patch.setattr(BluelinkClient, "login", Mock(side_effect=cause))
        else:
            patch.setattr(sim, "fail_status", cause)
        result = await configure(flow_id, {**user_input, "password": typed})
    assert (result["type"], result["errors"]) == ("form", {"base": error})
    return await configure(flow_id, {**user_input, "password": sim.password})


@LOGIN_ERRORS
async def test_login_after_an_error(hass, sim, typed, cause, error):
    form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await fail_then_log_in(
        hass, sim, form["flow_id"], {"username": "me@example.com"}, typed, cause, error)
    assert result["type"] == "create_entry"
    assert result["data"] == {"username": "me@example.com", "password": PASSWORD}
    assert result["result"].unique_id == "me@example.com"


@LOGIN_ERRORS
async def test_logging_in_again_after_an_error(hass, entry, sim, typed, cause, error):
    sim.password = "new"
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    [started] = hass.config_entries.flow.async_progress()
    form = await hass.config_entries.flow.async_configure(started["flow_id"])
    assert (form["type"], form["step_id"], form["errors"]) == ("form", "reauth_confirm", {})
    assert await is_explained(hass, form)
    result = await fail_then_log_in(hass, sim, form["flow_id"], {}, typed, cause, error)
    assert (result["type"], result["reason"]) == ("abort", "reauth_successful")
    await hass.async_block_till_done()
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data == {"username": "Me@example.com", "password": "new"}
    assert entry.unique_id == "me@example.com"


async def test_same_account_twice(hass, entry):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER},
        data={"username": "me@example.com", "password": PASSWORD})
    assert result["reason"] == "already_configured"
