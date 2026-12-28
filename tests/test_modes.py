"""Auto and emergency heat, against the simulator. Neither has been tried live."""

import asyncio

import pytest

from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as notifications,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import restore_state
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.bluelink_thermostat import writer
from tests.conftest import SCALE
from tests.simulator import AUTO, FAHRENHEIT_STATE, HEAT_PUMP, UUID
from tests.test_schedule import attrs, set_schedule
from tests.test_sensors import value
from tests.test_units import finish_schedule_edit
from tests.test_writes import CLIMATE, attr, bodies, call, settle

SWITCH = "switch.hallway_emergency_heat"
# Heat and cool are 21 and 25 °C to begin with, and must be 2 °C apart.
COLD, MILD, HOT = "6800", "7340", "8060"  # 20, 23 and 27 °C


@pytest.fixture(autouse=True)
def quick_schedule_edits(monkeypatch):
    monkeypatch.setattr(writer, "HOLD_FOR", 0)
    monkeypatch.setattr(writer, "HOLD_POLL_INTERVAL", SCALE)


async def report(hass, entry, sim, *states, **state):
    for more in (*states, state):
        sim.state.update(more)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def switch(hass, service):
    await hass.services.async_call("switch", service, {"entity_id": SWITCH}, blocking=True)


async def restart(hass, entry):
    """Save while running, then read back from the disk."""
    stored = restore_state.async_get(hass)
    await stored.async_dump_states()
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored.last_states_by_entity_id.clear()
    stored.last_states_by_entity_registry_id.clear()
    await stored.async_load()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def setpoints(hass):
    return tuple(attr(hass, n) for n in ("temperature", "target_temp_low", "target_temp_high"))


# Auto

async def test_no_auto_unless_enabled(hass, entry, sim):
    assert attr(hass, "hvac_modes") == ["off", "heat", "cool"]
    assert "target_temp_low" not in hass.states.get(CLIMATE).attributes
    with pytest.raises(ServiceValidationError):
        await call(hass, "set_hvac_mode", hvac_mode="heat_cool")
    with pytest.raises(ServiceValidationError):
        await call(hass, "set_temperature", target_temp_low=20, target_temp_high=25)
    await report(hass, entry, sim, AUTO)
    assert attr(hass, "hvac_modes") == ["off", "heat", "cool", "heat_cool"]
    assert setpoints(hass) == (21, None, None)  # Still in heat


@pytest.mark.parametrize("room, mode, action, target", [
    (COLD, "4", "heating", 21), (MILD, "4", "idle", 21),
    (HOT, "5", "cooling", 25), (MILD, "5", "idle", 25)])
async def test_auto_state(hass, entry, sim, room, mode, action, target):
    await report(hass, entry, sim, AUTO, User_Setting_02=mode, Status_01=room)
    assert hass.states.get(CLIMATE).state == "heat_cool"
    assert setpoints(hass) == (None, 21, 25)
    assert attr(hass, "hvac_action") == action
    assert float(value(hass, "target_temperature")) == target


@pytest.mark.parametrize("room, reported", [(COLD, "4"), (HOT, "5")])
async def test_changing_to_auto(hass, entry, sim, room, reported):
    await report(hass, entry, sim, AUTO, Status_01=room)
    sim.plan = ["drop", "apply"]
    await call(hass, "set_hvac_mode", hvac_mode="heat_cool")
    assert hass.states.get(CLIMATE).state == "heat_cool"  # Before it is confirmed
    assert setpoints(hass) == (None, 21, 25)
    await settle(hass, entry)
    # Confirmed even if the thermostat has already changed over to cool
    assert bodies(sim) == [{"User_Setting_02": 4}] * 2
    assert sim.state["User_Setting_02"] == reported
    assert hass.states.get(CLIMATE).state == "heat_cool"
    assert not notifications(hass)


async def test_both_setpoints_go_in_one_request(hass, entry, sim):
    await report(hass, entry, sim, AUTO, User_Setting_02="4")
    # One at a time, the first would be too close to the old value of the other.
    await call(hass, "set_temperature", target_temp_low=26, target_temp_high=28.5)
    assert setpoints(hass) == (None, 26, 28.5)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "52", "User_Setting_05": "57"}]
    assert setpoints(hass) == (None, 26, 28.5)
    assert not notifications(hass)


async def test_mode_and_both_setpoints(hass, entry, sim):
    await report(hass, entry, sim, AUTO, User_Setting_02="0")
    await call(hass, "set_temperature", hvac_mode="heat_cool", target_temp_low=19, target_temp_high=24)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": 4}, {"User_Setting_04": "38", "User_Setting_05": "48"}]


async def test_auto_in_fahrenheit(hass, entry, sim):
    hass.config.units = US_CUSTOMARY_SYSTEM
    await report(hass, entry, sim, FAHRENHEIT_STATE, AUTO, User_Setting_02="4")
    assert setpoints(hass) == (None, 70, 78)
    with pytest.raises(ServiceValidationError):
        await call(hass, "set_temperature", target_temp_low=72, target_temp_high=74)
    await call(hass, "set_temperature", target_temp_low=72, target_temp_high=75)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "72", "User_Setting_05": "75"}]


@pytest.mark.parametrize("low, high, allowed", [(21, 23, True), (21, 22.5, False), (22, 22, False)])
async def test_setpoints_must_be_apart(hass, entry, sim, low, high, allowed):
    await report(hass, entry, sim, AUTO, User_Setting_02="4")
    if allowed:
        await call(hass, "set_temperature", target_temp_low=low, target_temp_high=high)
        await settle(hass, entry)
        assert len(sim.writes) == 1
        return
    with pytest.raises(ServiceValidationError) as error:
        await call(hass, "set_temperature", target_temp_low=low, target_temp_high=high)
    assert error.value.translation_key == "setpoint_gap"
    assert "at least 2 °C above" in str(error.value)
    assert not sim.writes and not entry.runtime_data.writer(UUID)._pending


@pytest.mark.parametrize("low, high, allowed", [(20, 28, True), (24, 28, False), (15, 19, False)])
async def test_each_setpoint_has_its_own_limits(hass, entry, sim, low, high, allowed):
    # Heat from 7 to 23, cool from 20 to 32
    await report(hass, entry, sim, AUTO, User_Setting_02="4", Installer_Setting_11="2320")
    assert (attr(hass, "min_temp"), attr(hass, "max_temp")) == (7, 32)
    change = call(hass, "set_temperature", target_temp_low=low, target_temp_high=high)
    if allowed:
        await change
    else:
        with pytest.raises(ServiceValidationError) as error:
            await change
        assert error.value.translation_key == "setpoint_limits"


@pytest.mark.parametrize("mode, data", [
    ("4", {"temperature": 22}), ("1", {"target_temp_low": 20, "target_temp_high": 25}),
    ("1", {"temperature": 22, "hvac_mode": "heat_cool"}),
    ("4", {"target_temp_low": 20, "target_temp_high": 25, "hvac_mode": "cool"})])
async def test_wrong_kind_of_setpoint_for_the_mode(hass, entry, sim, mode, data):
    await report(hass, entry, sim, AUTO, User_Setting_02=mode)
    with pytest.raises(ServiceValidationError) as error:
        await call(hass, "set_temperature", **data)
    assert error.value.translation_key == "wrong_setpoints_for_mode"
    assert not entry.runtime_data.writer(UUID)._pending


@pytest.mark.parametrize("states, mode, degrees, body", [
    # In heat or cool, one that is too close moves the other, as in the app
    ([AUTO], "1", 23, {"User_Setting_04": "46"}),
    ([AUTO], "1", 23.5, {"User_Setting_04": "47", "User_Setting_05": "51"}),
    ([AUTO], "2", 22, {"User_Setting_04": "40", "User_Setting_05": "44"}),
    ([], "1", 27, {"User_Setting_04": "54"}),  # Unless auto isn't enabled
])
async def test_single_setpoint_keeps_the_gap(hass, entry, sim, states, mode, degrees, body):
    await report(hass, entry, sim, *states, User_Setting_02=mode)
    await call(hass, "set_temperature", temperature=degrees)
    await settle(hass, entry)
    assert bodies(sim) == [body]
    assert attr(hass, "temperature") == degrees
    assert not notifications(hass)


async def test_no_room_to_move_the_other_setpoint(hass, entry, sim):
    await report(hass, entry, sim, AUTO)
    with pytest.raises(ServiceValidationError) as error:
        await call(hass, "set_temperature", temperature=31)  # Cool can't be 33
    assert error.value.translation_key == "setpoint_limits"


async def test_pending_setpoints_are_combined(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    await call(hass, "set_temperature", temperature=22)
    await asyncio.sleep(2 * SCALE)
    await call(hass, "set_temperature", temperature=24, hvac_mode="cool")
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "44"}, {"User_Setting_02": 2},
                           {"User_Setting_04": "44", "User_Setting_05": "48"}]
    assert not notifications(hass)


async def test_schedule_keeps_the_gap(hass, entry, sim):
    # The day period is 20 and 20.5 °C already, which is left alone.
    close = sim.state["PGM_03"].replace("0800460", "0800410")
    await report(hass, entry, sim, AUTO, PGM_03=close)
    with pytest.raises(ServiceValidationError) as error:
        await set_schedule(hass, heat=26.5)  # Cool is 28 at night
    assert error.value.translation_key == "setpoint_gap"
    await set_schedule(hass, heat=26)
    await finish_schedule_edit(hass, entry, sim)
    assert len(sim.writes) == 1
    assert attrs(hass)["program_3"]["night"]["heat"] == 26


async def test_schedule_needs_no_gap_without_auto(hass, entry, sim):
    await set_schedule(hass, heat=28)
    await finish_schedule_edit(hass, entry, sim)
    assert len(sim.writes) == 1


@pytest.mark.parametrize("still_enabled, sent", [("1", 4), ("0", 1)])
async def test_turn_on_returns_to_auto(hass, entry, sim, still_enabled, sent):
    await report(hass, entry, sim, AUTO, User_Setting_02="5", Status_01=MILD)
    await report(hass, entry, sim, User_Setting_02="0")
    await restart(hass, entry)
    await report(hass, entry, sim, Installer_Setting_06=still_enabled)
    await call(hass, "turn_on")
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": sent}]


async def test_leaving_auto(hass, entry, sim):
    await report(hass, entry, sim, AUTO, User_Setting_02="4")
    await call(hass, "set_hvac_mode", hvac_mode="cool")
    assert setpoints(hass) == (25, None, None)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": 2}]


# Emergency heat

@pytest.mark.parametrize("system, exists", [("1", False), ("2", False), ("3", False), ("4", True), ("5", True)])
async def test_only_some_heat_pumps_have_emergency_heat(hass, entry, sim, system, exists):
    await report(hass, entry, sim, Installer_Setting_03=system)
    assert (hass.states.get(SWITCH) is not None) == exists
    if exists:
        state = hass.states.get(SWITCH)
        assert (state.name, state.state) == ("Hallway Emergency heat", "off")


async def test_heat_pump_heats_with_its_compressor(hass, entry, sim):
    for mode in "134":
        await report(hass, entry, sim, HEAT_PUMP, AUTO, User_Setting_02=mode)
        assert attr(hass, "hvac_action") == "heating", mode


@pytest.mark.parametrize("before, sent", [("1", 1), ("2", 2), ("5", 4), ("0", 0)])
async def test_emergency_heat_on_and_off(hass, entry, sim, before, sent):
    await report(hass, entry, sim, HEAT_PUMP, AUTO, User_Setting_02=before, Status_01=MILD)
    was = hass.states.get(CLIMATE).state
    sim.plan = ["drop", "apply"]
    await switch(hass, "turn_on")
    assert hass.states.get(SWITCH).state == "on"  # Before it is confirmed
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": 3}] * 2
    assert hass.states.get(SWITCH).state == "on"
    assert hass.states.get(CLIMATE).state == "heat"
    assert attr(hass, "temperature") == 21
    assert float(value(hass, "target_temperature")) == 21

    await restart(hass, entry)
    await switch(hass, "turn_off")
    await settle(hass, entry)
    assert bodies(sim)[2:] == [{"User_Setting_02": sent}]
    assert hass.states.get(SWITCH).state == "off"
    assert hass.states.get(CLIMATE).state == was
    await switch(hass, "turn_off")  # Already off, so this mustn't change the mode
    assert not entry.runtime_data.writer(UUID)._pending


async def test_emergency_heat_setpoint(hass, entry, sim):
    await report(hass, entry, sim, HEAT_PUMP, User_Setting_02="3")
    await call(hass, "set_temperature", temperature=22)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "44"}]  # And still in emergency heat
    assert hass.states.get(SWITCH).state == "on"


async def test_choosing_heat_ends_emergency_heat(hass, entry, sim):
    await report(hass, entry, sim, HEAT_PUMP, User_Setting_02="3")
    await call(hass, "set_hvac_mode", hvac_mode="heat")
    assert hass.states.get(SWITCH).state == "off"
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": 1}]


async def test_auto_disabled_during_emergency_heat(hass, entry, sim):
    await report(hass, entry, sim, HEAT_PUMP, AUTO, User_Setting_02="4")
    await report(hass, entry, sim, User_Setting_02="3", Installer_Setting_06="0")
    await switch(hass, "turn_off")
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_02": 1}]


async def test_emergency_heat_when_offline(hass, entry, sim):
    await report(hass, entry, sim, HEAT_PUMP)
    sim.online = False
    await report(hass, entry, sim)
    assert hass.states.get(SWITCH).state == "unavailable"
