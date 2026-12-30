"""Actions fail if BlueLink refuses their change, against the simulator.

They don't fail if BlueLink can't be reached, or is slow to answer. Seen live: it goes
offline for short times, and the thermostat only checks in every few minutes. So those
changes are sent again in the background, and a notification says if that doesn't help.
"""

import asyncio
import time

import pytest

from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as notifications,
)
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.bluelink_thermostat import BluelinkClient as client_module
from custom_components.bluelink_thermostat import coordinator, writer
from custom_components.bluelink_thermostat.const import DOMAIN
from tests.conftest import SCALE
from tests.simulator import HEAT_PUMP, UUID
from tests.test_writes import CLIMATE, attr, bodies, call, settle


def pending(entry):
    return list(entry.runtime_data.writer(UUID)._pending)


def sends(sim):
    """How often a change was sent, whether or not it was refused."""
    return sum(path.endswith("/setstateattr/") for _, path in sim.requests)


def shown(hass):
    """Everything shown about the thermostat."""
    return {
        state.entity_id: (state.state, dict(state.attributes))
        for state in hass.states.async_all()
    }


async def fails(action, key):
    """Check that an action fails, and not because of its input. Returns the message."""
    with pytest.raises(HomeAssistantError) as error:
        await action
    assert not isinstance(error.value, ServiceValidationError)
    assert error.value.translation_key == key
    message = str(error.value)
    assert "Hallway" in message and "{" not in message
    return message


# --- Refused

HOLD = {"Status_04": "1"}
EMERGENCY = {**HEAT_PUMP, "User_Setting_02": "3"}


@pytest.mark.parametrize("state, domain, entity, service, data, change", [
    ({}, "climate", "hallway", "set_temperature", {"temperature": 22}, "heat setpoint to 22 °C"),
    ({}, "climate", "hallway", "set_hvac_mode", {"hvac_mode": "cool"}, "mode to cool"),
    ({}, "climate", "hallway", "set_temperature", {"temperature": 24, "hvac_mode": "cool"}, "mode to cool"),
    ({}, "climate", "hallway", "turn_off", {}, "mode to off"),
    ({"User_Setting_02": "0"}, "climate", "hallway", "turn_on", {}, "mode to heat"),
    ({}, "climate", "hallway", "set_fan_mode", {"fan_mode": "on"}, "fan to on"),
    ({}, "climate", "hallway", "set_preset_mode", {"preset_mode": "hold"}, "preset to hold"),
    ({}, DOMAIN, "hallway", "set_schedule", {"days": ["mon"], "period": "day", "heat": 17}, "schedule for Mon"),
    (HOLD, "climate", "hallway", "set_preset_mode", {"preset_mode": "schedule"}, "preset to schedule"),
    (HEAT_PUMP, "switch", "hallway_emergency_heat", "turn_on", {}, "mode to emergency heat"),
    (EMERGENCY, "switch", "hallway_emergency_heat", "turn_off", {}, "mode to heat"),
])
async def test_every_action_can_be_refused(hass, entry, sim, state, domain, entity, service, data, change):
    sim.state.update(state)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    before = shown(hass)
    sim.fail_writes = 404
    entity_id = f"{'climate' if domain == DOMAIN else domain}.{entity}"
    message = await fails(
        hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True),
        "change_refused")
    assert message == f"BlueLink refused this change to Hallway: {change}"
    assert shown(hass) == before
    assert not pending(entry)
    sim.fail_writes = None
    await asyncio.sleep(15 * SCALE)
    assert sends(sim) == 1  # Nothing is sent again, or later
    assert not notifications(hass)


@pytest.mark.parametrize("status, retry_after, key, message", [
    (400, None, "change_refused", "BlueLink refused this change to Hallway: fan to on"),
    (403, None, "change_refused", "BlueLink refused this change to Hallway: fan to on"),
    (429, None, "rate_limited", "BlueLink is getting too many requests, so this change to Hallway "
                                "wasn't made: fan to on. Try again in 60 seconds"),
    (429, "90", "rate_limited", "BlueLink is getting too many requests, so this change to Hallway "
                                "wasn't made: fan to on. Try again in 90 seconds"),
])
async def test_kinds_of_refusal(hass, entry, sim, status, retry_after, key, message):
    sim.fail_writes, sim.retry_after = status, retry_after
    assert await fails(call(hass, "set_fan_mode", fan_mode="on"), key) == message
    assert attr(hass, "fan_mode") == "auto"
    assert not pending(entry)
    assert not notifications(hass)


async def test_nothing_is_sent_later_after_a_rate_limit(hass, entry, sim, monkeypatch):
    # The second action fails without asking BlueLink. So does its setpoint, which
    # would have been sent after the mode.
    monkeypatch.setattr(coordinator, "RATE_LIMIT_WAIT", 20 * SCALE)
    sim.fail_writes = 429
    await fails(call(hass, "set_fan_mode", fan_mode="on"), "rate_limited")
    sim.fail_writes = None
    message = await fails(
        call(hass, "set_temperature", temperature=24, hvac_mode="cool"), "rate_limited")
    assert "mode to cool" in message
    assert not pending(entry)
    await asyncio.sleep(25 * SCALE)
    assert sends(sim) == 1
    assert not notifications(hass)


@pytest.mark.parametrize("where", ["sending", "checking"])
async def test_unexpected_error(hass, entry, sim, caplog, monkeypatch, where):
    def fail(*args, **kwargs):
        raise RuntimeError("unexpected")

    async def fail_later(uuid):
        fail()

    sim.plan = ["drop"]
    if where == "sending":
        monkeypatch.setattr(entry.runtime_data.client, "set_setpoints", fail)
    else:
        monkeypatch.setattr(entry.runtime_data, "async_poll_device", fail_later)
    message = await fails(call(hass, "set_temperature", temperature=22), "unexpected_error")
    assert "heat setpoint to 22 °C" in message
    assert attr(hass, "temperature") == 21
    assert not pending(entry)
    assert "RuntimeError: unexpected" in caplog.text
    assert not notifications(hass)


# --- A refused change has no effect on the others

@pytest.mark.parametrize("earlier, setpoint, left", [(None, 21, []), (20, 20, ["setpoint"])])
async def test_refused_changes_bring_back_what_was_there(hass, entry, sim, earlier, setpoint, left):
    if earlier:
        sim.plan = ["drop", "apply"]
        await call(hass, "set_temperature", temperature=earlier)
        await asyncio.sleep(5 * SCALE)  # Until BlueLink has accepted it
    # The second replaces the first while that is being sent. Neither may come back.
    sim.fail_writes, sim.fail_after = 404, 2
    first = asyncio.create_task(call(hass, "set_temperature", temperature=22))
    await asyncio.sleep(0.5 * SCALE)
    second = asyncio.create_task(call(hass, "set_temperature", temperature=23))
    await asyncio.sleep(0.5 * SCALE)
    assert attr(hass, "temperature") == 23
    assert "22 °C" in await fails(first, "change_refused")
    sim.fail_after = 0
    assert "23 °C" in await fails(second, "change_refused")
    assert attr(hass, "temperature") == setpoint
    assert pending(entry) == left
    sim.fail_writes = None
    await settle(hass, entry)
    assert attr(hass, "temperature") == setpoint
    assert bodies(sim) == [{"User_Setting_04": "40"}] * (2 if earlier else 0)
    assert not notifications(hass)


async def test_refused_mode_fails_a_setpoint_that_waits_for_it(hass, entry, sim):
    sim.fail_writes, sim.fail_after = 404, 2
    mode = asyncio.create_task(call(hass, "set_hvac_mode", hvac_mode="cool"))
    await asyncio.sleep(0.5 * SCALE)
    setpoint = asyncio.create_task(call(hass, "set_temperature", temperature=24))
    assert "mode to cool" in await fails(mode, "change_refused")
    assert "cool setpoint to 24 °C" in await fails(setpoint, "change_refused")
    assert hass.states.get(CLIMATE).state == "heat"
    assert not pending(entry)
    assert sends(sim) == 1


async def test_refused_mode_leaves_an_earlier_setpoint(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    fan = asyncio.create_task(call(hass, "set_fan_mode", fan_mode="on"))
    await asyncio.sleep(0.5 * SCALE)
    await call(hass, "set_temperature", temperature=22)  # Has to wait for the fan
    await fan
    await asyncio.sleep(2 * SCALE)
    sim.fail_writes, sim.fail_after = 404, 0
    await fails(call(hass, "set_hvac_mode", hvac_mode="cool"), "change_refused")
    sim.fail_writes = None
    assert "setpoint" in pending(entry)
    await settle(hass, entry)
    assert (hass.states.get(CLIMATE).state, attr(hass, "temperature")) == ("heat", 22)
    assert not notifications(hass)


# --- Not refused

@pytest.mark.parametrize("plan, shortest, longest", [
    ("apply", 1.4, 2.8),  # Answered as soon as the thermostat has it
    ("drop", 2.9, 5),  # Answered after 7 seconds
])
async def test_action_only_waits_for_the_first_answer(hass, entry, sim, plan, shortest, longest):
    sim.plan = [plan, "apply"]
    assert shortest <= await call(hass, "set_temperature", temperature=22) < longest
    assert attr(hass, "temperature") == 22
    await settle(hass, entry)
    assert sim.state["User_Setting_04"] == "44"
    assert not notifications(hass)


async def test_mode_and_setpoint_are_shown_at_once(hass, entry, sim):
    states = []
    hass.bus.async_listen(EVENT_STATE_CHANGED, callback(
        lambda event: event.data["entity_id"] == CLIMATE and states.append(event.data["new_state"])))
    sim.plan = ["drop"]
    action = asyncio.create_task(call(hass, "set_temperature", temperature=24, hvac_mode="cool"))
    await asyncio.sleep(SCALE)
    assert not action.done()
    assert [(state.state, state.attributes["temperature"]) for state in states] == [("cool", 24)]
    await action


async def test_replaced_changes_are_forgotten(hass, entry, sim):
    # Or they would pile up, with an automation that keeps changing the setpoint.
    sim.plan = ["drop"]
    for degrees in (22, 23):
        await call(hass, "set_temperature", temperature=degrees)
    [change] = entry.runtime_data.writer(UUID)._pending.values()
    assert change.value.heat == 23
    assert change.replaced is None


@pytest.mark.parametrize("problem", [500, 503, "no connection"])
async def test_unreachable_is_not_a_refusal(hass, entry, sim, monkeypatch, problem):
    if problem == "no connection":
        monkeypatch.setattr(client_module, "BASE_URL", "http://127.0.0.1:9/api")
    else:
        sim.fail_writes = problem
    assert await call(hass, "set_temperature", temperature=22) < 2.8
    assert attr(hass, "temperature") == 22
    await asyncio.sleep(12 * SCALE)  # It is sent again, which fails too
    assert pending(entry) == ["setpoint"]
    monkeypatch.setattr(client_module, "BASE_URL", sim.url)
    sim.fail_writes = None
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "44"}]
    assert not notifications(hass)


async def test_long_outage_ends_in_a_notification(hass, entry, sim, monkeypatch):
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 15 * SCALE)
    sim.fail_writes = 503
    await call(hass, "set_temperature", temperature=22)
    await settle(hass, entry)
    assert attr(hass, "temperature") == 21
    [note] = notifications(hass).values()
    assert "heat setpoint to 22 °C" in note["message"]


async def test_unreadable_answer_is_not_a_refusal(hass, entry, sim):
    normal, odd = sim.device, ["OK"]
    sim.device = lambda: odd.pop() if sim.writes and odd else normal()
    await call(hass, "set_temperature", temperature=22)
    assert not odd
    await settle(hass, entry)
    assert attr(hass, "temperature") == 22
    assert len(sim.writes) == 1
    assert not notifications(hass)


@pytest.mark.parametrize("for_good", [False, True])
async def test_refusal_after_the_action_has_finished(hass, entry, sim, monkeypatch, for_good):
    # The fan's change is still being sent, so the setpoint's has to wait too long.
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 25 * SCALE)
    sim.plan = ["drop", "apply"]
    fan = asyncio.create_task(call(hass, "set_fan_mode", fan_mode="on"))
    await asyncio.sleep(0.5 * SCALE)
    sim.fail_writes = 404
    await call(hass, "set_temperature", temperature=22)
    await fan
    while sends(sim) < 2:
        await asyncio.sleep(0.01)
    await asyncio.sleep(2 * SCALE)
    assert attr(hass, "temperature") == 22  # Still trying, as after any other problem
    if not for_good:
        sim.fail_writes = None
    await settle(hass, entry)
    assert attr(hass, "temperature") == (21 if for_good else 22)
    assert len(notifications(hass)) == (2 if for_good else 0)


async def test_change_goes_on_if_its_action_is_stopped(hass, entry, sim, monkeypatch):
    # For example, by stopping the script that used it.
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 15 * SCALE)
    sim.fail_writes, sim.fail_after = 404, 2
    action = asyncio.create_task(call(hass, "set_temperature", temperature=22))
    await asyncio.sleep(SCALE)
    action.cancel()
    await asyncio.sleep(3 * SCALE)
    assert action.cancelled()
    assert attr(hass, "temperature") == 22
    await settle(hass, entry)
    assert sends(sim) == 2
    assert len(notifications(hass)) == 1  # As the action can't say so any more


async def test_unloading_during_an_action(hass, entry, sim):
    sim.plan = ["drop"]
    start = time.monotonic()
    action = asyncio.create_task(call(hass, "set_temperature", temperature=22))
    await asyncio.sleep(SCALE)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await action
    assert time.monotonic() - start < 6 * SCALE
