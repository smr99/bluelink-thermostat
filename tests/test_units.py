"""Thermostats in Fahrenheit, or with whole degrees Celsius, against the simulator.

The other tests use one that stores half degrees Celsius.
"""

import asyncio

import pytest

from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as notifications,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

from custom_components.bluelink_thermostat import writer
from tests.conftest import SCALE
from tests.simulator import (
    FAHRENHEIT_STATE,
    UUID,
    WHOLE_CELSIUS_STATE,
    WHOLE_DEGREE_SERIAL,
)
from tests.test_schedule import attrs, set_schedule
from tests.test_writes import CLIMATE, attr, bodies, call, settle

FACTORY = FAHRENHEIT_STATE["PGM_01"]


@pytest.fixture(autouse=True)
def quick_schedule_edits(monkeypatch):
    monkeypatch.setattr(writer, "HOLD_FOR", 0)
    monkeypatch.setattr(writer, "HOLD_POLL_INTERVAL", SCALE)


async def in_fahrenheit(hass, entry, sim, units=US_CUSTOMARY_SYSTEM, **state):
    hass.config.units = units
    sim.state.update(FAHRENHEIT_STATE | state)
    await entry.runtime_data.async_refresh()


async def in_whole_celsius(hass, entry, sim, units=METRIC_SYSTEM, **state):
    hass.config.units = units
    sim.serial = WHOLE_DEGREE_SERIAL
    sim.state.update(WHOLE_CELSIUS_STATE | state)
    # The serial number comes from the list of devices, which this also reads.
    await entry.runtime_data.async_refresh()


async def finish_schedule_edit(hass, entry, sim):
    """An edit is only confirmed once the thermostat has reported it."""
    async def report():
        while True:
            await asyncio.sleep(SCALE)
            sim.report()

    task = asyncio.create_task(report())
    await settle(hass, entry)
    task.cancel()


async def test_fahrenheit_state(hass, entry, sim):
    await in_fahrenheit(hass, entry, sim)
    for name, value in {"current_temperature": 68, "temperature": 70, "min_temp": 45,
                        "max_temp": 90, "target_temp_step": 1, "hvac_action": "heating"}.items():
        assert attr(hass, name) == value, name
    assert attrs(hass)["temperature_unit"] == "°F"
    assert attrs(hass)["program_1"] == {
        "morning": {"time": "06:00", "heat": 70, "cool": 78},
        "day": {"time": "08:00", "heat": 62, "cool": 85},
        "evening": {"time": "18:00", "heat": 70, "cool": 78},
        "night": {"time": "22:00", "heat": 62, "cool": 82},
    }


async def test_fahrenheit_thermostat_in_a_celsius_home(hass, entry, sim):
    await in_fahrenheit(hass, entry, sim, METRIC_SYSTEM)
    for name, value in {"current_temperature": 20, "temperature": 21.1,
                        "min_temp": 7.2, "max_temp": 32.2}.items():
        assert attr(hass, name) == value, name
    await call(hass, "set_temperature", temperature=20)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "68"}]
    assert attr(hass, "temperature") == 20
    # The schedule stays in the thermostat's own unit.
    assert attrs(hass)["program_1"]["morning"]["heat"] == 70


async def test_celsius_thermostat_in_a_fahrenheit_home(hass, entry, sim):
    hass.config.units = US_CUSTOMARY_SYSTEM
    await call(hass, "set_temperature", temperature=70)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "42"}]
    assert attr(hass, "temperature") == 69.8
    assert attrs(hass)["temperature_unit"] == "°C"


@pytest.mark.parametrize("mode, setting", [("heat", "User_Setting_04"), ("cool", "User_Setting_05")])
async def test_fahrenheit_setpoints(hass, entry, sim, mode, setting):
    await in_fahrenheit(hass, entry, sim, User_Setting_02={"heat": "1", "cool": "2"}[mode])
    await call(hass, "set_temperature", temperature=72)
    assert attr(hass, "temperature") == 72  # Shown straight away
    await settle(hass, entry)
    assert bodies(sim) == [{setting: "72"}]
    assert attr(hass, "temperature") == 72
    assert not notifications(hass)


async def test_fahrenheit_with_the_smallest_dead_band(hass, entry, sim):
    # 0.9.0 took this for Celsius.
    await in_fahrenheit(hass, entry, sim, Installer_Setting_07="2")
    assert attr(hass, "temperature") == 70


async def test_whole_degrees_celsius(hass, entry, sim):
    await in_whole_celsius(hass, entry, sim)
    assert attr(hass, "temperature") == 21
    assert attr(hass, "target_temp_step") == 1
    assert attr(hass, "hvac_action") == "heating"
    assert attrs(hass)["program_1"]["night"] == {"time": "22:00", "heat": 15, "cool": 28}
    await call(hass, "set_temperature", temperature=22)
    await settle(hass, entry)
    await call(hass, "set_temperature", temperature=7)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "22"}, {"User_Setting_04": "07"}]


@pytest.mark.parametrize("start, change, before, after", [
    (in_fahrenheit, {"heat": 65}, "2200620", "2200650"),
    (in_fahrenheit, {"cool": 80}, "2200820", "2200800"),
    (in_whole_celsius, {"heat": 16}, "2200150", "2200160"),
])
async def test_schedule_edit(hass, entry, sim, start, change, before, after):
    await start(hass, entry, sim)
    original = sim.state["PGM_03"]
    await set_schedule(hass, **change)
    await finish_schedule_edit(hass, entry, sim)
    assert bodies(sim) == [{"PGM_03": original.replace(before, after), "PGM_08": "0010000"}]
    [(name, value)] = change.items()
    assert attrs(hass)["program_3"]["night"][name] == value


async def test_schedule_edit_keeps_fan_settings(hass, entry, sim):
    fans = "07004010800403180040022003000700500080046118005032200562"
    sim.state["PGM_03"] = fans
    await entry.runtime_data.async_refresh()
    assert attrs(hass)["program_3"]["morning"]["heat"] == 20
    await set_schedule(hass, period="morning", heat=19.5, start_time="07:10")
    await finish_schedule_edit(hass, entry, sim)
    after = fans.replace("0700401", "0710391").replace("0700500", "0710500")
    assert bodies(sim) == [{"PGM_03": after, "PGM_08": "0010000"}]


@pytest.mark.parametrize("start, change", [
    # Celsius setpoints for a thermostat in Fahrenheit, and the other way round
    (in_fahrenheit, {"heat": 21}), (in_whole_celsius, {"heat": 70}),
    (in_fahrenheit, {"heat": 65.5}), (in_whole_celsius, {"heat": 20.5}),
])
async def test_schedule_edit_that_does_not_suit_the_unit(hass, entry, sim, start, change):
    await start(hass, entry, sim)
    with pytest.raises(ServiceValidationError) as error:
        await set_schedule(hass, **change)
    assert error.value.translation_key == "schedule_setpoint"
    assert not sim.writes


# Heat from 50 to 72, cool from 68 to 88
LIMITS = {"Installer_Setting_11": "7268", "Installer_Setting_13": "8850"}


@pytest.mark.parametrize("mode, low, high", [("1", 50, 72), ("2", 68, 88), ("0", 50, 88)])
async def test_heat_and_cool_have_their_own_limits(hass, entry, sim, mode, low, high):
    await in_fahrenheit(hass, entry, sim, User_Setting_02=mode, **LIMITS)
    assert (attr(hass, "min_temp"), attr(hass, "max_temp")) == (low, high)


async def test_setpoint_is_checked_against_the_new_mode(hass, entry, sim):
    await in_fahrenheit(hass, entry, sim, **LIMITS)
    with pytest.raises(ServiceValidationError) as error:
        await call(hass, "set_temperature", temperature=60, hvac_mode="cool")
    assert error.value.translation_key == "setpoint_limits"
    assert hass.states.get(CLIMATE).state == "heat"  # The mode isn't changed either
    assert not entry.runtime_data.writer(UUID)._pending


@pytest.mark.parametrize("change, allowed", [
    ({"heat": 72}, True), ({"heat": 73}, False), ({"cool": 68}, True), ({"cool": 67}, False)])
async def test_schedule_limits_are_separate_too(hass, entry, sim, change, allowed):
    await in_fahrenheit(hass, entry, sim, **LIMITS)
    if allowed:
        await set_schedule(hass, **change)
        await finish_schedule_edit(hass, entry, sim)
        assert len(sim.writes) == 1
    else:
        with pytest.raises(ServiceValidationError):
            await set_schedule(hass, **change)


async def test_unit_changed_during_a_setpoint_change(hass, entry, sim):
    sim.plan = ["drop"]
    await call(hass, "set_temperature", temperature=23)
    await asyncio.sleep(3 * SCALE)
    sim.state.update(FAHRENHEIT_STATE)
    assert await settle(hass, entry) < 10
    await asyncio.sleep(15 * SCALE)
    assert bodies(sim) == [{"User_Setting_04": "46"}]  # Not sent again
    assert attr(hass, "temperature") == 21.1
    [note] = notifications(hass).values()
    assert "23 °C, because it was changed elsewhere" in note["message"]


async def test_unit_changed_during_a_schedule_edit(hass, entry, sim):
    await in_whole_celsius(hass, entry, sim)
    sim.plan = ["drop"]
    await set_schedule(hass, heat=16)
    await asyncio.sleep(3 * SCALE)
    sim.state["Installer_Setting_09"] = "1"  # The numbers are still the same
    assert await settle(hass, entry) < 10
    await asyncio.sleep(15 * SCALE)
    assert len(sim.writes) == 1
    assert attrs(hass)["temperature_unit"] == "°F"
    assert attrs(hass)["program_3"]["night"]["heat"] == 15
    assert len(notifications(hass)) == 1


async def test_pending_values_in_the_old_unit_are_not_shown(hass, entry, sim):
    sim.plan = ["drop"]
    await call(hass, "set_temperature", temperature=23)
    await set_schedule(hass, heat=16)
    sim.state.update(FAHRENHEIT_STATE)
    await entry.runtime_data.async_refresh()  # Before the writer has noticed
    assert attr(hass, "temperature") == 21.1
    assert attrs(hass)["program_3"]["night"]["heat"] == 62
    # A new edit starts afresh instead of including the old one.
    await set_schedule(hass, days=["fri"], heat=64)
    [edit] = [c.value for f, c in entry.runtime_data.writer(UUID)._pending.items() if f == "schedule"]
    assert list(edit.days) == [5]
