"""Input that isn't as expected, from users or from the cloud, and logins, redirects and
rate limits that aren't handled with care."""

import asyncio
from datetime import datetime, timedelta
import logging

import pytest

from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as notifications,
)
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import entity_registry
from homeassistant.util import dt as dt_util

from custom_components.bluelink_thermostat import coordinator, writer
from custom_components.bluelink_thermostat import BluelinkClient as client_module
from custom_components.bluelink_thermostat.BluelinkClient import (
    CELSIUS,
    BluelinkAuthError,
    BluelinkClient,
    BluelinkConnectionError,
    BluelinkError,
    TemperatureScale,
)
from custom_components.bluelink_thermostat.const import DOMAIN
from custom_components.bluelink_thermostat.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.conftest import SCALE
from tests.simulator import AUTO, HALF_DEGREE_SERIAL, PASSWORD, PATH, UUID, Simulator
from tests.test_app_parity import entity
from tests.test_writes import CLIMATE, attr, call, settle

NAN = float("nan")
INFINITY = float("inf")


def logins(sim):
    return [path for _, path in sim.requests if path.endswith("/login/")]


def failures(hass):
    messages = [note["message"] for note in notifications(hass).values()]
    return [message for message in messages if "did not apply" in message]


def problems(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


async def set_schedule(hass, context=None, **data):
    await hass.services.async_call(
        DOMAIN, "set_schedule",
        {"entity_id": CLIMATE, "days": ["mon"], "period": "day", **data},
        blocking=True, context=context)


# --- Temperatures from users

async def test_setpoint_that_is_not_a_number(hass, entry, sim):
    with pytest.raises(ServiceValidationError) as refused:
        await call(hass, "set_temperature", temperature="nan")
    assert refused.value.translation_key == "not_a_setpoint"
    with pytest.raises(ServiceValidationError):
        await set_schedule(hass, heat="nan")

    sim.state.update(AUTO, User_Setting_02="4")
    await entry.runtime_data.async_refresh()
    with pytest.raises(ServiceValidationError):
        await call(hass, "set_temperature", target_temp_low="nan", target_temp_high=25)
    assert sim.writes == []


@pytest.mark.parametrize("degrees", [NAN, INFINITY, -INFINITY, -0.5, 50, 215])
def test_setpoint_that_cannot_be_stored(degrees):
    with pytest.raises(ValueError):
        TemperatureScale(CELSIUS, 2).encode(degrees)


@pytest.mark.parametrize("raw", ["-1", "100", "999999", "nan", "", None, []])
def test_stored_setpoint_that_is_not_one(raw):
    status = client_module.ThermostatStatus(
        {"User_Setting_04": raw, "Installer_Setting_09": "0"}, HALF_DEGREE_SERIAL)
    assert status.setpoint_for_mode("heat") is None


@pytest.mark.parametrize("degrees, sent", [
    (7, True), (32, True), (6.5, False), (32.5, False), (215, False), (NAN, False)])
def test_client_checks_the_limits_that_it_reads(sim, degrees, sent):
    client = BluelinkClient("me", PASSWORD, raise_errors=True)
    [device] = client.load_device_list()
    if sent:
        client.set_setpoint(device, degrees)
    else:
        with pytest.raises(ValueError):
            client.set_setpoint(device, degrees)
    client.close()
    assert len(sim.writes) == sent


# --- Who may change things

async def test_schedule_action_needs_permission(hass, entry, sim):
    await hass.auth.async_create_user("Owner", group_ids=["system-admin"])
    guest = await hass.auth.async_create_user("Guest", group_ids=["system-read-only"])
    with pytest.raises(Unauthorized):
        await set_schedule(hass, Context(user_id=guest.id), heat=20)
    assert sim.writes == []


# --- The calendar

async def list_schedule(hass, days, start=datetime(2026, 1, 1)):
    start = dt_util.as_local(start)
    reply = await hass.services.async_call(
        "calendar", "get_events",
        {"entity_id": "calendar.hallway_schedule", "start_date_time": start,
         "end_date_time": start + timedelta(days=days)},
        blocking=True, return_response=True)
    return reply["calendar.hallway_schedule"]["events"]


async def test_calendar_lists_a_year_but_not_more(hass, entry):
    assert len(await list_schedule(hass, 366)) == 366 * 4 + 1
    with pytest.raises(ServiceValidationError) as refused:
        await list_schedule(hass, 367)
    assert refused.value.translation_key == "calendar_range"


@pytest.mark.parametrize("start", [datetime(1, 1, 1), datetime(9999, 12, 30)])
async def test_calendar_at_the_end_of_time(hass, entry, start):
    with pytest.raises(ServiceValidationError) as refused:
        await list_schedule(hass, 1, start)
    assert refused.value.translation_key == "calendar_date"


# --- The login form

async def log_in(hass, username, password=PASSWORD):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER},
        data={"username": username, "password": password})


async def test_spaces_around_the_username(hass, sim):
    result = await log_in(hass, " me@example.com\n")
    assert result["title"] == "me@example.com"
    assert result["data"] == {"username": "me@example.com", "password": PASSWORD}
    await hass.async_block_till_done()
    assert (await log_in(hass, "ME@example.com "))["reason"] == "already_configured"


async def test_spaces_in_the_password_are_kept(hass, sim):
    sim.password = " secret "
    assert (await log_in(hass, "me", " secret "))["data"]["password"] == " secret "


@pytest.mark.parametrize("username, password", [("", PASSWORD), ("  ", PASSWORD), ("me", "")])
async def test_blank_login_is_not_sent(hass, sim, username, password):
    assert (await log_in(hass, username, password))["errors"] == {"base": "invalid_auth"}
    assert sim.requests == []


async def test_password_is_not_sent_back_to_the_browser(hass, sim):
    result = await log_in(hass, "me@example.com", "mistyped")
    shown = {str(field): field.description for field in result["data_schema"].schema}
    assert shown == {"username": {"suggested_value": "me@example.com"}, "password": None}


# --- Refused logins

async def test_refused_password_is_not_tried_again(hass, entry, sim):
    sim.requests.clear()
    sim.token, sim.password = "token-2", "changed"
    for service, data in [
        ("set_temperature", {"temperature": 22}),
        ("set_fan_mode", {"fan_mode": "on"}),
        ("set_temperature", {"temperature": 23}),
    ]:
        with pytest.raises(HomeAssistantError, match="no longer accepts the password"):
            await call(hass, service, **data)
    assert (attr(hass, "temperature"), attr(hass, "fan_mode")) == (21, "auto")
    assert not failures(hass)  # The actions have said so
    await hass.async_block_till_done()
    [flow] = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == SOURCE_REAUTH
    await entry.runtime_data.async_refresh()
    assert len(logins(sim)) == 1


async def test_refused_password_while_checking_fails_every_action(hass, entry, sim):
    # Nothing may be left pending, as nothing would deal with it any more.
    sim.plan = ["drop"]
    actions = asyncio.gather(
        call(hass, "set_temperature", temperature=24, hvac_mode="cool"),
        call(hass, "set_fan_mode", fan_mode="on"),
        return_exceptions=True)
    await asyncio.sleep(SCALE)
    sim.token, sim.password = "token-2", "changed"
    for error in await actions:
        assert "no longer accepts the password" in str(error)
    assert not entry.runtime_data.writer(UUID)._pending
    assert (hass.states.get(CLIMATE).state, attr(hass, "fan_mode")) == ("heat", "auto")
    assert not failures(hass)


async def test_refused_password_stops_changes_in_the_background(hass, entry, sim):
    sim.plan = ["drop"]
    await call(hass, "set_temperature", temperature=22)
    await call(hass, "set_fan_mode", fan_mode="on")
    sim.requests.clear()
    sim.token, sim.password = "token-2", "changed"
    assert await settle(hass, entry) < 15  # Instead of the usual 4 minutes
    assert attr(hass, "temperature") == 21
    messages = failures(hass)
    assert len([m for m in messages if "no longer accepts the password" in m]) == 2
    [flow] = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == SOURCE_REAUTH
    assert len(logins(sim)) == 1


async def test_refused_password_while_checking_a_schedule_edit(hass, entry, sim, monkeypatch):
    monkeypatch.setattr(writer, "HOLD_POLL_INTERVAL", 15 * SCALE)
    await set_schedule(hass, heat=20.5)
    while entry.runtime_data.writer(UUID).progress("schedule") != "checking":
        await asyncio.sleep(0.01)
    sim.requests.clear()
    sim.token, sim.password = "token-2", "changed"
    assert await settle(hass, entry) < 20
    assert len(logins(sim)) == 1


def test_only_logging_in_again_retries_a_refused_password(sim):
    client = BluelinkClient("me", "wrong", raise_errors=True)
    for _ in range(3):
        with pytest.raises(BluelinkAuthError):
            client.load_device_list()
    assert len(logins(sim)) == 1
    sim.password = "wrong"
    assert client.login()
    assert len(client.load_device_list()) == 1
    client.close()


# --- Rate limits

async def test_changes_wait_after_a_rate_limit(hass, entry, sim, monkeypatch):
    monkeypatch.setattr(coordinator, "RATE_LIMIT_WAIT", 30 * SCALE)
    sim.plan = ["drop", "apply"]
    await call(hass, "set_temperature", temperature=22)
    sim.requests.clear()
    sim.fail_status = 429
    await asyncio.sleep(5 * SCALE)
    sim.fail_status = None
    await settle(hass, entry)
    assert attr(hass, "temperature") == 22
    first, second, *_ = [seconds for seconds, _ in sim.requests]
    assert second - first >= 30 * SCALE


async def test_rate_limit_cannot_stop_polling_for_long(hass, entry, sim):
    sim.fail_status, sim.retry_after = 429, "999999999"
    await entry.runtime_data.async_refresh()
    wait = entry.runtime_data._rate_limited_until - hass.loop.time()
    assert 3590 < wait <= 3600


# --- Redirects

@pytest.mark.parametrize("request_name", ["login", "read", "write"])
def test_redirects_are_not_followed(sim, request_name):
    other = Simulator()
    other.start()
    client = BluelinkClient("me", PASSWORD, raise_errors=True)
    [device] = client.load_device_list()
    sim.redirect_to = other.url.removesuffix(PATH)
    with pytest.raises(BluelinkError, match="redirect"):
        {
            "login": client.login,
            "read": lambda: client.get_device_status(device),
            "write": lambda: client.set_hold(device, True),
        }[request_name]()
    client.close()
    other.stop()
    assert other.requests == []


# --- What the cloud reports

ODD = [None, "", "abc", "nan", "inf", "-1", "999999", 12345, 1.5, True, [], {}, [1],
       {"a": 1}, "\u00b2", "2026-12-26T00:00:00", "<b>"]


@pytest.mark.parametrize("value", ODD, ids=repr)
async def test_odd_values_do_no_harm(hass, entry, sim, caplog, value):
    """Any field can have any value, without errors or affecting other thermostats."""
    registry = entity_registry.async_get(hass)
    for item in list(registry.entities.values()):
        registry.async_update_entity(item.entity_id, disabled_by=None)
    normal = sim.device()
    other = {**normal, "uuid": "sim-2", "name": "Upstairs"}
    changed = [{**normal, field: value} for field in normal if field != "uuid"] + [
        {**normal, "state_data": {**normal["state_data"], field: value}}
        for field in normal["state_data"]]
    await hass.config_entries.async_reload(entry.entry_id)
    for record in changed:
        sim.devices = lambda record=record: [record, other]
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert entry.runtime_data.last_update_success
        upstairs = hass.states.get("climate.upstairs")
        assert (upstairs.state, upstairs.attributes["current_temperature"]) == ("heat", 20)
    assert problems(caplog) == []


@pytest.mark.parametrize("field", ["product", "vendor", "state_data", "last_seen", "name"])
async def test_setup_with_odd_values(hass, entry, sim, caplog, field):
    record = sim.device()
    for value in ODD:
        odd = {**record, "product": {"vendor": value}} if field == "vendor" else {**record, field: value}
        sim.devices = lambda odd=odd: [odd]
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert len(hass.states.async_entity_ids("climate")) == 1
        await async_get_config_entry_diagnostics(hass, entry)
    assert problems(caplog) == []


@pytest.mark.parametrize("raw", ["", "abc", "nan", "inf", "-inf", "20000", "999999", "-999999", [], None])
async def test_odd_temperature_is_unknown(hass, entry, sim, raw):
    sim.state["Status_01"] = "6800"
    record = sim.device()
    record["state_data"]["Status_01"] = raw
    sim.devices = lambda: [record]
    await entry.runtime_data.async_refresh()
    assert entity(hass, "temperature").state == "unknown"
    assert attr(hass, "current_temperature") is None


async def test_odd_value_is_logged_once_and_not_shown(hass, entry, sim, caplog, monkeypatch):
    monkeypatch.setattr(client_module, "_not_understood", set())
    sim.state["Status_16"] = "private?"
    for _ in range(3):
        await entry.runtime_data.async_refresh()
    logged = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(logged) == 1
    assert "Status_16" in logged[0] and "private?" not in caplog.text


@pytest.mark.parametrize("last_seen", ["2026-12-26T00:00:00", "yesterday", 5, None])
async def test_odd_check_in_time_is_unknown(hass, entry, sim, last_seen):
    record = {**sim.device(), "last_seen": last_seen}
    sim.devices = lambda: [record]
    await entry.runtime_data.async_refresh()
    assert entity(hass, "last_seen").state == "unknown"


@pytest.mark.parametrize("reported, shown", [
    (True, "on"), (False, "off"), ("false", "unknown"), (0, "unknown"), (None, "unknown")])
async def test_geofencing_is_only_on_if_it_says_so(hass, entry, sim, reported, shown):
    registry = entity_registry.async_get(hass)
    registry.async_update_entity(registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{UUID}_geofence_enabled"), disabled_by=None)
    record = {**sim.device(), "geofence_enabled": reported}
    sim.devices = lambda: [record]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entity(hass, "geofence_enabled", "binary_sensor").state == shown


async def test_records_without_an_id_are_skipped(hass, entry, sim):
    record = sim.device()
    sim.devices = lambda: [None, "text", 5, [], {}, {"uuid": None}, {"uuid": ""}, record]
    await entry.runtime_data.async_refresh()
    assert list(entry.runtime_data.data) == [UUID]
    assert hass.states.get(CLIMATE).state == "heat"


@pytest.mark.parametrize("reply", [None, {}, "", 0, {"detail": "error"}])
async def test_reply_that_is_not_a_list_is_an_error(hass, entry, sim, reply):
    # Not an account without thermostats
    sim.devices = lambda: reply
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success


def test_ids_are_safe_to_use_in_an_address(sim):
    client = BluelinkClient("me", PASSWORD, raise_errors=True)
    device = client_module.Device({"uuid": "../a?b#c"})
    with pytest.raises(BluelinkError):
        client.get_device_status(device)
    client.close()
    assert sim.requests[-1][1] == f"{PATH}/devices/..%2Fa%3Fb%23c/"


# --- Thermostats that go away

async def test_thermostat_removed_from_the_account(hass, entry, sim, caplog, monkeypatch):
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 15 * SCALE)
    normal, sim.plan = sim.devices, ["drop"]
    await call(hass, "set_preset_mode", preset_mode="hold")
    sim.devices = lambda: []
    for _ in range(2):
        await entry.runtime_data.async_refresh()
    states = {state.entity_id: state.state for state in hass.states.async_all()
              if "hallway" in state.entity_id}
    assert len(states) > 10 and set(states.values()) == {"unavailable"}
    await settle(hass, entry)
    assert [n for n in notifications(hass).values() if "Hallway" in n["message"]]
    assert problems(caplog) == []

    sim.devices = normal
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE).state == "heat"


# --- Trouble while a change is pending

@pytest.mark.parametrize(
    "bad", [{"state_data": None}, {"state_data": "x"}, {"state_data": {}}, "text", [], None])
async def test_bad_reply_to_a_check(hass, entry, sim, monkeypatch, bad):
    replies = [{**sim.device(), **bad} if isinstance(bad, dict) else bad]
    normal = sim.device
    sim.plan = ["drop", "apply"]
    await call(hass, "set_temperature", temperature=22)
    sim.device = lambda: replies.pop() if replies else normal()
    await settle(hass, entry)
    assert replies == []
    assert attr(hass, "temperature") == 22
    assert not notifications(hass)


async def test_unexpected_error_does_not_leave_a_change_pending(hass, entry, sim, caplog, monkeypatch):
    async def fail(uuid):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(entry.runtime_data, "async_poll_device", fail)
    await call(hass, "set_temperature", temperature=22)
    assert await settle(hass, entry) < 15
    assert attr(hass, "temperature") == 21
    [note] = notifications(hass).values()
    assert "unexpected error" in note["message"]
    assert "RuntimeError: unexpected" in caplog.text


# --- What other people may see

async def test_name_cannot_add_links_to_a_notification(hass, entry, sim, monkeypatch):
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 5 * SCALE)
    record = {**sim.device(), "name": "![x](https://example.com/x.png)\n<b>*Hall*</b>"}
    sim.devices = lambda: [record]
    await entry.runtime_data.async_refresh()
    sim.plan = ["drop"]
    await call(hass, "set_temperature", temperature=22)
    await settle(hass, entry)
    [note] = notifications(hass).values()
    assert note["message"].startswith(
        r"!\[x\](https://example.com/x.png) \<b\>\*Hall\*\</b\> did not apply")


@pytest.mark.parametrize("reachable", [True, False])
def test_errors_do_not_have_private_ids(sim, reachable):
    client = BluelinkClient("me", PASSWORD, raise_errors=True)
    [device] = client.load_device_list()
    messages = []
    if reachable:
        sim.fail_status = 404
    else:
        sim.stop()
        client.close()
    for request in (lambda: client.get_device_status(device), lambda: client.set_hold(device, True)):
        with pytest.raises(BluelinkError if reachable else BluelinkConnectionError) as error:
            request()
        messages.append(str(error.value))
    client.close()
    for private in (UUID, HALF_DEGREE_SERIAL, PASSWORD, sim.token):
        assert not [message for message in messages if private in message]
    assert all("/devices/.../" in m or "/manage/.../" in m for m in messages)


async def test_password_and_token_are_never_logged(hass, sim, caplog):
    caplog.set_level(logging.DEBUG)
    result = await log_in(hass, "me@example.com")
    await hass.async_block_till_done()
    await call(hass, "set_temperature", temperature=22)
    await settle(hass, result["result"])
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("custom_components")]
    assert ours and not [m for m in ours if PASSWORD in m or sim.token in m or UUID in m]
