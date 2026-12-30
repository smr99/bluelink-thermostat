"""Setting changes, against a simulated thermostat that ignores some of them.

Times are in real-world seconds; the clock runs SCALE times as fast.
"""

import asyncio
import time

import pytest

from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as notifications,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.helpers import restore_state

from custom_components.bluelink_thermostat import writer
from custom_components.bluelink_thermostat.const import DOMAIN
from tests.conftest import SCALE
from tests.simulator import PASSWORD

CLIMATE = "climate.hallway"


async def call(hass, service, **data):
    """Use an action of the climate entity. Returns how long that took."""
    start = time.monotonic()
    await hass.services.async_call(
        "climate", service, {"entity_id": CLIMATE, **data}, blocking=True)
    return (time.monotonic() - start) / SCALE


def attr(hass, name):
    return hass.states.get(CLIMATE).attributes[name]


async def settle(hass, entry):
    """Wait until nothing is pending. Returns how long that took."""
    start = time.monotonic()
    writer = entry.runtime_data.writer("sim-1")
    while writer._pending:
        await asyncio.sleep(0.01)
        assert time.monotonic() - start < 300 * SCALE
    await hass.async_block_till_done()
    return (time.monotonic() - start) / SCALE


def bodies(sim):
    return [body for _, body in sim.writes]


def send_times(sim):
    return [(t - sim.writes[0][0]) / SCALE for t, _ in sim.writes]


@pytest.mark.parametrize("service, data, body, name, value", [
    ("set_hvac_mode", {"hvac_mode": "cool"}, {"User_Setting_02": 2}, None, "cool"),
    ("turn_off", {}, {"User_Setting_02": 0}, None, "off"),
    ("set_fan_mode", {"fan_mode": "circulate"}, {"User_Setting_03": 3}, "fan_mode", "circulate"),
    ("set_temperature", {"temperature": 22.5}, {"User_Setting_04": "45"}, "temperature", 22.5),
    ("set_preset_mode", {"preset_mode": "hold"}, {"Status_04": 1}, "preset_mode", "hold"),
    ("set_preset_mode", {"preset_mode": "override"}, {"Status_05": 1}, "preset_mode", "override"),
])
async def test_change_applies_first_time(hass, entry, sim, service, data, body, name, value):
    def shown():
        return attr(hass, name) if name else hass.states.get(CLIMATE).state

    await call(hass, service, **data)
    assert shown() == value  # Shown straight away
    assert await settle(hass, entry) < 9
    assert shown() == value
    assert bodies(sim) == [body]
    assert not notifications(hass)


@pytest.mark.parametrize("dropped", [1, 2])
async def test_dropped_change_is_resent(hass, entry, sim, dropped):
    sim.plan = ["drop"] * dropped + ["apply"]
    await call(hass, "set_temperature", temperature=23)
    await settle(hass, entry)
    assert attr(hass, "temperature") == 23
    assert bodies(sim) == [{"User_Setting_04": "46"}] * (dropped + 1)
    for actual, due in zip(send_times(sim), (0, 10, 20)):
        assert due - 0.5 <= actual <= due + 4
    assert not notifications(hass)


async def test_change_that_never_applies(hass, entry, sim):
    # At the real limit, so this one takes 24 s.
    sim.plan = ["drop"]
    took = await call(hass, "set_temperature", temperature=23)
    assert attr(hass, "temperature") == 23
    assert 239 <= took + await settle(hass, entry) <= 246
    assert 20 <= len(sim.writes) <= 25
    assert attr(hass, "temperature") == 21
    [note] = notifications(hass).values()
    assert "Hallway" in note["message"] and "23 °C" in note["message"]
    # Polling carried on while the writes were blocked.
    assert len(sim.reads) >= 80

    # If it lands after all, the next regular poll clears the notification.
    sim.apply({"User_Setting_04": "46"})
    await entry.runtime_data.async_refresh()
    assert attr(hass, "temperature") == 23
    assert not notifications(hass)


async def test_slow_change_applies_without_resend(hass, entry, sim):
    sim.plan = [5]
    await call(hass, "set_fan_mode", fan_mode="on")
    assert await settle(hass, entry) < 10
    assert len(sim.writes) == 1


async def test_newer_change_replaces_pending_one(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    await call(hass, "set_temperature", temperature=23)
    await asyncio.sleep(3 * SCALE)
    await call(hass, "set_temperature", temperature=24)
    await settle(hass, entry)
    assert attr(hass, "temperature") == 24
    assert bodies(sim) == [{"User_Setting_04": "46"}, {"User_Setting_04": "48"}]
    assert not notifications(hass)


async def test_changing_back_is_sent_not_assumed(hass, entry, sim):
    # The thermostat still reports 21 when asked to return to 21, but the
    # first change could yet land, so the second has to be sent.
    sim.plan = [6, "apply"]
    await call(hass, "set_temperature", temperature=23)
    await asyncio.sleep(1 * SCALE)
    await call(hass, "set_temperature", temperature=21)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "46"}, {"User_Setting_04": "42"}]
    assert sim.state["User_Setting_04"] == "42"
    assert attr(hass, "temperature") == 21


async def test_mode_is_confirmed_before_setpoint(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    await call(hass, "set_temperature", temperature=24, hvac_mode="cool")
    assert hass.states.get(CLIMATE).state == "cool"
    assert attr(hass, "temperature") == 24
    await settle(hass, entry)
    assert bodies(sim) == [
        {"User_Setting_02": 2}, {"User_Setting_02": 2}, {"User_Setting_05": "48"}]
    assert sim.state["User_Setting_04"] == "42"  # Heat setpoint untouched


async def test_failed_mode_drops_its_setpoint(hass, entry, sim, monkeypatch):
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 25 * SCALE)
    sim.plan = ["drop"]
    await call(hass, "set_temperature", temperature=24, hvac_mode="cool")
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": 2}] * 3
    assert hass.states.get(CLIMATE).state == "heat"
    assert attr(hass, "temperature") == 21
    assert len(notifications(hass)) == 2


async def test_two_settings_at_once(hass, entry, sim):
    await call(hass, "set_fan_mode", fan_mode="on")
    await call(hass, "set_temperature", temperature=22)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_03": 1}, {"User_Setting_04": "44"}]


async def report_mode(entry, sim, value):
    """Change the mode at the thermostat itself."""
    sim.state["User_Setting_02"] = value
    await entry.runtime_data.async_refresh()


async def test_running_state_waits_for_the_thermostat(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    assert attr(hass, "hvac_action") == "heating"
    await call(hass, "turn_off")
    assert hass.states.get(CLIMATE).state == "off"
    assert attr(hass, "hvac_action") == "heating"  # The furnace is still on
    await settle(hass, entry)
    assert attr(hass, "hvac_action") == "off"


@pytest.mark.parametrize("mode, value", [("heat", 1), ("cool", 2)])
async def test_turn_on_returns_to_the_last_mode(hass, entry, sim, mode, value):
    await call(hass, "set_hvac_mode", hvac_mode=mode)
    await settle(hass, entry)
    await call(hass, "turn_off")
    await settle(hass, entry)
    await call(hass, "turn_on")
    assert hass.states.get(CLIMATE).state == mode
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": n} for n in (value, 0, value)]


async def test_turn_on_returns_to_a_mode_set_at_the_thermostat(hass, entry, sim):
    for value in ("2", "0"):
        await report_mode(entry, sim, value)
    sim.online = False  # Nothing is known about the mode meanwhile
    await entry.runtime_data.async_refresh()
    sim.online = True
    await entry.runtime_data.async_refresh()
    await call(hass, "turn_on")
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": 2}]


async def test_last_mode_survives_a_restart(hass, entry, sim):
    for value in ("2", "0"):
        await report_mode(entry, sim, value)
    # As when restarting: saved while running, then read back from the disk
    stored = restore_state.async_get(hass)
    await stored.async_dump_states()
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored.last_states_by_entity_id.clear()
    stored.last_states_by_entity_registry_id.clear()
    await stored.async_load()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).state == "off"
    await call(hass, "turn_on")
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": 2}]


async def test_turn_on_heats_if_the_last_mode_is_unknown(hass, sim):
    sim.state["User_Setting_02"] = "0"
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER},
        data={"username": "me@example.com", "password": PASSWORD})
    await hass.async_block_till_done()
    await call(hass, "turn_on")
    await settle(hass, result["result"])
    assert bodies(sim) == [{"User_Setting_02": 1}]


@pytest.mark.parametrize("active, body", [
    ("Status_04", {"Status_04": 0}),
    ("Status_05", {"Status_05": 0}),
])
async def test_schedule_preset_releases_whichever_is_active(hass, entry, sim, active, body):
    sim.state[active] = "1"
    await entry.runtime_data.async_refresh()
    await call(hass, "set_preset_mode", preset_mode="schedule")
    await settle(hass, entry)
    assert bodies(sim) == [body]
    assert attr(hass, "preset_mode") == "schedule"


async def test_failed_requests_count_as_unapplied(hass, entry, sim):
    sim.fail_status = 503
    await call(hass, "set_fan_mode", fan_mode="on")
    await asyncio.sleep(5 * SCALE)
    sim.fail_status = None
    await settle(hass, entry)
    assert attr(hass, "fan_mode") == "on"
    assert len(sim.writes) == 1


async def test_unload_with_change_pending(hass, entry, sim):
    sim.plan = ["drop"]
    await call(hass, "set_fan_mode", fan_mode="on")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await asyncio.sleep(15 * SCALE)
    assert len(sim.writes) <= 1


async def test_idle_thermostat_gets_change_at_next_check_in(hass, entry, sim):
    sim.plan = ["checkin"]
    sim.check_in_after(95)
    took = await call(hass, "set_temperature", temperature=23)
    assert 94 <= took + await settle(hass, entry) <= 105
    assert attr(hass, "temperature") == 23
    assert not notifications(hass)


async def test_check_in_triggers_immediate_resend(hass, entry, sim, monkeypatch):
    # With no timed resends, only noticing the check-in can deliver this.
    monkeypatch.setattr(writer, "RESEND_INTERVAL", 1000)
    sim.plan = ["checkin"]
    sim.check_in_after(30)
    took = await call(hass, "set_temperature", temperature=23)
    assert 30 <= took + await settle(hass, entry) <= 40
    assert len(sim.writes) == 2
    assert sim.state["User_Setting_04"] == "46"


async def test_check_in_delivers_every_pending_change(hass, entry, sim):
    sim.plan = ["checkin"]
    sim.check_in_after(30)
    await call(hass, "set_fan_mode", fan_mode="on")
    await call(hass, "set_temperature", temperature=23)
    assert await settle(hass, entry) <= 45
    assert (sim.state["User_Setting_03"], sim.state["User_Setting_04"]) == ("1", "46")
