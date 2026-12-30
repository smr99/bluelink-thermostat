"""Values that BlueLink's own app shows: battery, Wi-Fi signal, outdoor temperature,
the fan following the schedule, rooms too hot or cold to measure, active relays, the
heat pump check, reminders to change something, and the system type."""

import json
from pathlib import Path

import pytest

from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.bluelink_thermostat.BluelinkClient import (
    REMINDERS,
    SYSTEM_TYPE_BY_VALUE,
    ThermostatStatus,
)
from custom_components.bluelink_thermostat.const import DOMAIN
from tests.simulator import HEAT_PUMP, UUID, WHOLE_DEGREE_SERIAL
from tests.test_writes import call, settle

CLIMATE = "climate.hallway"
MODES = ["auto", "on", "circulate"]
ALL_MODES = ["auto", "on", "program", "circulate"]


def entity(hass, key, platform="sensor"):
    registry = entity_registry.async_get(hass)
    found = registry.async_get_entity_id(platform, DOMAIN, f"{UUID}_{key}")
    return found and hass.states.get(found)


async def report(entry, sim, **state):
    sim.state.update(state)
    await entry.runtime_data.async_refresh()


# --- Battery

@pytest.mark.parametrize("raw, low", [("0", False), (0, False), ("1", True), ("2", True), ("", None)])
def test_battery_low(raw, low):
    assert ThermostatStatus({"Status_08": raw}).battery_low is low


def test_battery_not_reported():
    assert ThermostatStatus({}).battery_low is None


async def test_battery_sensor(hass, entry, sim):
    state = entity(hass, "battery", "binary_sensor")
    assert state.state == "off"
    assert state.name == "Hallway Battery"
    assert state.attributes["device_class"] == "battery"
    await report(entry, sim, Status_08="1")
    assert entity(hass, "battery", "binary_sensor").state == "on"
    del sim.state["Status_08"]
    await entry.runtime_data.async_refresh()
    assert entity(hass, "battery", "binary_sensor").state == "unknown"


# --- Wi-Fi signal

@pytest.mark.parametrize("raw, dbm", [
    ("-43", -43), (-90, -90), ("-128", -128), ("0", None), ("", None), ("12", None), ("-200", None)])
def test_wifi_signal(raw, dbm):
    assert ThermostatStatus({"Status_16": raw}).wifi_signal == dbm


async def test_wifi_signal_sensor(hass, entry, sim):
    state = entity(hass, "wifi_signal")
    assert state.state == "-43"
    assert state.name == "Hallway Wi-Fi signal"
    assert state.attributes["unit_of_measurement"] == "dBm"
    assert state.attributes["state_class"] == "measurement"
    await report(entry, sim, Status_16="-71")
    assert entity(hass, "wifi_signal").state == "-71"


async def test_stale_values_are_not_shown_while_offline(hass, entry, sim):
    await report(entry, sim, Status_02="4100")
    sim.online = False
    await entry.runtime_data.async_refresh()
    assert entity(hass, "battery", "binary_sensor").state == "unavailable"
    assert entity(hass, "wifi_signal").state == "unavailable"
    assert entity(hass, "outdoor_temperature").state == "unavailable"


# --- Outdoor temperature

async def test_no_outdoor_temperature_without_a_sensor(hass, entry, sim):
    assert entity(hass, "outdoor_temperature") is None


async def test_outdoor_temperature_appears_with_a_sensor(hass, entry, sim):
    await report(entry, sim, Status_02="1400")
    await hass.async_block_till_done()
    state = entity(hass, "outdoor_temperature")
    assert state.name == "Hallway Outdoor temperature"
    assert state.attributes["unit_of_measurement"] == "°C"
    assert float(state.state) == -10
    await report(entry, sim, Status_02="30000")
    assert entity(hass, "outdoor_temperature").state == "unknown"


async def test_outdoor_temperature_in_fahrenheit(hass, entry, sim):
    hass.config.units = US_CUSTOMARY_SYSTEM
    await report(entry, sim, Status_02="-450")
    await hass.async_block_till_done()
    state = entity(hass, "outdoor_temperature")
    assert state.attributes["unit_of_measurement"] == "°F"
    assert float(state.state) == -4.5


# --- Room too hot or too cold to measure

@pytest.mark.parametrize("raw", ["20000", "30000", 20000, 30000])
def test_unmeasured_temperatures_have_no_value(raw):
    status = ThermostatStatus({"Status_01": raw})
    assert status.temperature_c is None
    assert status.temperature_f is None


@pytest.mark.parametrize("raw", ["20000", "30000"])
@pytest.mark.parametrize("unit", ["0", "1"])
async def test_unmeasured_room_temperature(hass, entry, sim, raw, unit):
    await report(entry, sim, Status_01=raw, Installer_Setting_09=unit)
    assert hass.states.get(CLIMATE).state == "heat"  # Still available
    assert hass.states.get(CLIMATE).attributes["current_temperature"] is None
    assert entity(hass, "temperature").state == "unknown"
    await report(entry, sim, Status_01="6800")
    assert float(entity(hass, "temperature").state) == 20


# --- Fan following the schedule

@pytest.mark.parametrize("serial, program, lock, expected", [
    (WHOLE_DEGREE_SERIAL, "1", "1", True),
    (WHOLE_DEGREE_SERIAL, "2", "0", True),
    (WHOLE_DEGREE_SERIAL, "3", "1", False),  # No schedule
    (WHOLE_DEGREE_SERIAL, "2", "2", False),  # Locked to circulate
    (WHOLE_DEGREE_SERIAL, None, "1", False),
    ("BL04X", "2", "1", False), ("BL05X", "2", "1", False), ("BL06X", "2", "1", False),
    ("", "2", "1", False),
])
def test_has_fan_program(serial, program, lock, expected):
    raw = {"Installer_Setting_02": program, "Installer_Setting_08": lock}
    assert ThermostatStatus(raw, serial_number=serial).has_fan_program is expected


async def test_fan_program_is_not_offered_without_it(hass, entry, sim):
    assert hass.states.get(CLIMATE).attributes["fan_modes"] == MODES
    with pytest.raises(ServiceValidationError):
        await call(hass, "set_fan_mode", fan_mode="program")
    assert sim.writes == []


async def test_fan_program(hass, entry, sim):
    sim.serial = WHOLE_DEGREE_SERIAL
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE).attributes["fan_modes"] == ALL_MODES
    await call(hass, "set_fan_mode", fan_mode="program")
    await settle(hass, entry)
    assert sim.state["User_Setting_03"] in (2, "2")
    assert hass.states.get(CLIMATE).attributes["fan_mode"] == "program"
    await call(hass, "set_fan_mode", fan_mode="auto")
    await settle(hass, entry)
    assert hass.states.get(CLIMATE).attributes["fan_mode"] == "auto"


async def test_fan_program_is_shown_if_in_use_anyway(hass, entry, sim):
    await report(entry, sim, User_Setting_03="2")
    attributes = hass.states.get(CLIMATE).attributes
    assert attributes["fan_mode"] == "program"
    assert attributes["fan_modes"] == ALL_MODES
    await report(entry, sim, User_Setting_03="0")
    assert hass.states.get(CLIMATE).attributes["fan_modes"] == MODES


# --- Active relays

@pytest.mark.parametrize("raw, relays", [
    ("001010000", ("W1", "G")),  # Seen live
    ("000000000", ()),
    ("111111111", ("Y1", "Y2", "W1", "W2", "G", "O/B", "H", "A", "D")),
    ("00101000", None), ("0010100000", None), ("00102000x", None), ("", None),
])
def test_relays(raw, relays):
    assert ThermostatStatus({"Status_07": raw}).relays == relays


async def test_active_relays_sensor(hass, entry, sim):
    state = entity(hass, "active_relays")  # On by default
    assert state.name == "Hallway Active relays"
    assert state.state == "W1, G"
    await report(entry, sim, User_Setting_04="38")
    assert entity(hass, "active_relays").state == "none"
    await report(entry, sim, Status_07="110011000")
    assert entity(hass, "active_relays").state == "Y1, Y2, G, O/B"
    await report(entry, sim, Status_07="")
    assert entity(hass, "active_relays").state == "unknown"
    sim.online = False
    await entry.runtime_data.async_refresh()
    assert entity(hass, "active_relays").state == "unavailable"


async def test_heat_pump_in_cool_is_idle_with_only_its_valve_on(hass, entry, sim):
    await report(entry, sim, **HEAT_PUMP, User_Setting_02="2")
    assert entity(hass, "active_relays").state == "O/B"
    assert hass.states.get(CLIMATE).attributes["hvac_action"] == "idle"
    await report(entry, sim, User_Setting_03="1")
    assert hass.states.get(CLIMATE).attributes["hvac_action"] == "fan"
    await report(entry, sim, User_Setting_05="38")
    assert entity(hass, "active_relays").state == "Y1, G, O/B"
    assert hass.states.get(CLIMATE).attributes["hvac_action"] == "cooling"


# --- Heat pump check

async def test_no_heat_pump_check_on_a_conventional_system(hass, entry, sim):
    assert entity(hass, "heat_pump_check", "binary_sensor") is None


@pytest.mark.parametrize("system", ["3", "4", "5"])
async def test_heat_pump_check(hass, entry, sim, system):
    await report(entry, sim, Installer_Setting_03=system)
    await hass.async_block_till_done()
    state = entity(hass, "heat_pump_check", "binary_sensor")
    assert state.name == "Hallway Heat pump check"
    assert state.attributes["device_class"] == "problem"
    assert state.state == "off"
    await report(entry, sim, Status_20="1")
    assert entity(hass, "heat_pump_check", "binary_sensor").state == "on"
    await report(entry, sim, Status_20="7")
    assert entity(hass, "heat_pump_check", "binary_sensor").state == "unknown"
    sim.online = False
    await entry.runtime_data.async_refresh()
    assert entity(hass, "heat_pump_check", "binary_sensor").state == "unavailable"


# --- Reminders to change something

@pytest.mark.parametrize("settings, reminders", [
    ("000000000", {}),
    ("030000000", {"furnace_filter": False}),
    ("000365000", {"humidifier_pads": True}),
    ("000000001", {"uv_bulbs": None}),
    ("090100010", {"furnace_filter": False, "humidifier_pads": True, "uv_bulbs": None}),
    # The app treats these as off too.
    (None, {}), ("", {}), ("030", {}), ("0300000000", {}), (30000000, {}),
    # The app doesn't check for this.
    ("abcdefghi", {}),
])
def test_reminders_that_are_turned_on(settings, reminders):
    status = ThermostatStatus({
        "User_Setting_11": settings, "Status_17": "0", "Status_18": 1, "Status_19": "7"})
    assert status.reminders == reminders


def test_reminders_not_reported():
    assert ThermostatStatus({}).reminders == {}
    status = ThermostatStatus({"User_Setting_11": "030000000"})
    assert status.reminders == {"furnace_filter": None}


async def test_no_reminders_unless_turned_on_at_the_thermostat(hass, entry, sim):
    await report(entry, sim, Status_17="1", Status_18="1", Status_19="1")
    await hass.async_block_till_done()
    assert not [key for key in REMINDERS if entity(hass, key, "binary_sensor")]


@pytest.mark.parametrize("key, name, settings, flag", [
    ("furnace_filter", "Furnace filter", "030000000", "Status_17"),
    ("humidifier_pads", "Humidifier pads", "000030000", "Status_18"),
    ("uv_bulbs", "UV bulbs", "000000030", "Status_19"),
])
async def test_reminder(hass, entry, sim, key, name, settings, flag):
    # Turned on at the thermostat while Home Assistant is running.
    await report(entry, sim, User_Setting_11=settings)
    await hass.async_block_till_done()
    assert [k for k in REMINDERS if entity(hass, k, "binary_sensor")] == [key]
    state = entity(hass, key, "binary_sensor")
    assert state.name == f"Hallway {name}"
    assert state.attributes["device_class"] == "problem"
    registered = entity_registry.async_get(hass).async_get(state.entity_id)
    assert registered.entity_category == "diagnostic"
    assert state.state == "off"

    await report(entry, sim, **{flag: "1"})
    assert entity(hass, key, "binary_sensor").state == "on"
    sim.online = False
    await entry.runtime_data.async_refresh()
    assert entity(hass, key, "binary_sensor").state == "unavailable"
    # Reset at the thermostat.
    sim.online = True
    await report(entry, sim, **{flag: "0"})
    assert entity(hass, key, "binary_sensor").state == "off"
    # Nobody is counting any more, so it can't say that all is well.
    await report(entry, sim, User_Setting_11="000000000")
    assert entity(hass, key, "binary_sensor").state == "unknown"


# --- System type. That it starts off is tested with the other sensors that do.

@pytest.mark.parametrize("raw, system_type, heat_pump", [
    ("1", "conventional_11", False), (2, "conventional_22", False),
    ("3", "heat_pump_11", True), ("4", "heat_pump_22", True), (5, "heat_pump_32", True),
    ("6", None, False), ("7", None, False), (None, None, False),
])
def test_system_type(raw, system_type, heat_pump):
    status = ThermostatStatus({"Installer_Setting_03": raw})
    assert status.system_type == system_type
    assert status.is_heat_pump is heat_pump


def test_every_system_type_has_a_name():
    path = Path(__file__).parent.parent / "custom_components" / DOMAIN / "translations/en.json"
    names = json.loads(path.read_text())["entity"]["sensor"]["system_type"]["state"]
    assert set(names) == set(SYSTEM_TYPE_BY_VALUE.values())
