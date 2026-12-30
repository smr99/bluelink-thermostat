import pytest

from custom_components.bluelink_thermostat.BluelinkClient import (
    CELSIUS,
    DaySchedule,
    Device,
    FAHRENHEIT,
    FAN_MODE_TO_VALUE,
    JsonWrapper,
    SYSTEM_MODE_TO_VALUE,
    TemperatureScale,
    ThermostatStatus,
    decode_limits,
    diff_raw_status,
    fahrenheitcents_to_celsius,
    fan_mode_from_user_setting_03,
    hold_active_from_status_04,
    override_active_from_status_05,
    system_mode_from_user_setting_02,
    to_datetime,
)

HALF_C = TemperatureScale(CELSIUS, 2)
WHOLE_C = TemperatureScale(CELSIUS, 1)
WHOLE_F = TemperatureScale(FAHRENHEIT, 1)


def half_c_status(data):
    """The status of a thermostat that stores half degrees Celsius."""
    return ThermostatStatus({"Installer_Setting_09": "0", **data}, "BL04000001")


# ---------------------------------------------------------------------------
# unit conversion helpers
# ---------------------------------------------------------------------------

def test_fahrenheitcents_to_celsius():
    # 73.00F -> ~22.78C (matches a sample Status_01 value of "7300")
    assert round(fahrenheitcents_to_celsius("7300"), 2) == 22.78
    assert fahrenheitcents_to_celsius(3200) == 0.0  # 32F == 0C


@pytest.mark.parametrize("scale, stored, degrees", [
    # Confirmed via live diffing: User_Setting_04 42/44/48 -> 21/22/24C.
    (HALF_C, "42", 21), (HALF_C, "44", 22), (HALF_C, "48", 24), (HALF_C, "41", 20.5),
    (WHOLE_C, "21", 21), (WHOLE_C, "07", 7), (WHOLE_F, "70", 70),
])
def test_temperature_scale(scale, stored, degrees):
    assert scale.decode(stored) == degrees
    assert scale.encode(degrees) == stored


def test_temperature_scale_steps():
    assert [scale.step for scale in (HALF_C, WHOLE_C, WHOLE_F)] == [0.5, 1, 1]


def test_fan_mode_from_user_setting_03():
    # Confirmed via live diffing + a captured setstateattr request.
    assert fan_mode_from_user_setting_03("0") == "auto"
    assert fan_mode_from_user_setting_03("1") == "on"
    assert fan_mode_from_user_setting_03("2") == "program"
    assert fan_mode_from_user_setting_03("3") == "circulate"


def test_fan_mode_from_user_setting_03_unknown_value_passes_through():
    assert fan_mode_from_user_setting_03("4") == "4"


def test_fan_mode_to_value_is_the_inverse_mapping():
    assert FAN_MODE_TO_VALUE == {"auto": 0, "on": 1, "program": 2, "circulate": 3}


def test_system_mode_from_user_setting_02():
    # Confirmed via captured setstateattr requests + readback.
    assert system_mode_from_user_setting_02("0") == "off"
    assert system_mode_from_user_setting_02("1") == "heat"
    assert system_mode_from_user_setting_02("2") == "cool"


@pytest.mark.parametrize("value, mode", [("3", "emergency_heat"), ("4", "auto_heat"), ("5", "auto_cool")])
def test_system_modes_from_the_apps_code(value, mode):
    assert system_mode_from_user_setting_02(value) == mode


def test_system_mode_from_user_setting_02_unknown_value_passes_through():
    assert system_mode_from_user_setting_02("6") == "6"


def test_system_modes_that_can_be_sent():
    # The app only sends 4 for auto, never 5.
    assert SYSTEM_MODE_TO_VALUE == {"off": 0, "heat": 1, "cool": 2, "emergency_heat": 3, "auto": 4}


def test_hold_active_from_status_04():
    # Confirmed via an isolated before/after setstateattr request.
    assert hold_active_from_status_04("0") is False
    assert hold_active_from_status_04("1") is True


def test_override_active_from_status_05():
    # Confirmed live: setting the setpoint directly set this alongside
    # Status_06 holding a revert time; it's mutually exclusive with
    # Status_04 (Permanent Hold).
    assert override_active_from_status_05("0") is False
    assert override_active_from_status_05("1") is True


def test_to_datetime_parses_zulu_suffix():
    dt = to_datetime("2018-08-21T12:34:56.123456Z")
    assert dt.year == 2018
    assert dt.month == 8
    assert dt.day == 21
    assert dt.tzinfo is not None


# ---------------------------------------------------------------------------
# JsonWrapper
# ---------------------------------------------------------------------------

def test_json_wrapper_returns_default_for_missing_key():
    wrapper = JsonWrapper({}, {"temp": ("Status_01", float, 0.0)})
    assert wrapper.temp == 0.0


def test_json_wrapper_returns_default_on_conversion_error():
    # "not-a-number" can't be converted by float(), so the default is used.
    wrapper = JsonWrapper({"Status_01": "not-a-number"}, {"temp": ("Status_01", float, -1.0)})
    assert wrapper.temp == -1.0


def test_json_wrapper_converts_present_value():
    wrapper = JsonWrapper({"Status_01": "42"}, {"temp": ("Status_01", int, 0)})
    assert wrapper.temp == 42


def test_json_wrapper_falsy_input_normalizes_to_empty_dict():
    wrapper = JsonWrapper("", {"temp": ("Status_01", int, 0)})
    assert wrapper.raw == {}
    assert wrapper.temp == 0


def test_json_wrapper_field_names_and_raw():
    data = {"Status_01": "7300", "online": True}
    wrapper = JsonWrapper(data, {"temp": ("Status_01", float, 0.0)})
    assert wrapper.field_names == ["temp"]
    assert wrapper.raw == data


def test_json_wrapper_unknown_attribute_raises():
    wrapper = JsonWrapper({}, {"temp": ("Status_01", float, 0.0)})
    with pytest.raises(AttributeError):
        wrapper._safe_get("not_a_field")


# ---------------------------------------------------------------------------
# Device
# ---------------------------------------------------------------------------

def test_device_str_and_fields():
    device = Device({
        "uuid": "u1",
        "name": "Thermostat1",
        "serial_number": "BL0000000001",
        "firmware_version": "7.1",
    })

    assert str(device) == "Thermostat1 (BL0000000001)"
    assert device.uuid == "u1"
    assert device.firmware_version == "7.1"


def test_device_reads_additional_clearly_named_fields():
    device = Device({
        "uuid": "u1",
        "name": "Thermostat1",
        "serial_number": "s1",
        "old_uuid": "0123456789ABCDEF0123456789ABCDEF",
        "is_online": True,
        "is_valid": False,
        "last_seen": "2026-12-25T02:28:11.816218Z",
        "last_seen_timesince": "1 minute",
        "modified": "2026-12-25T02:28:14.295348Z",
        "registered": "2019-01-02T03:04:05.678901Z",
        "registration_timesince": "7 years, 3 months",
        "owners": ["owner1"],
        "owners_count": 1,
        "pretty_url": "",
        "device_detail_url": "/cloudmatix/device/u1/",
        "product_detail_url": "/cloudmatix/product/p1/",
        "vendor_detail_url": "/cloudmatix/vendor/v1/",
        "latitude": None,
        "longitude": None,
        "geofence_enabled": False,
    })

    assert device.old_uuid == "0123456789ABCDEF0123456789ABCDEF"
    assert device.is_online is True
    assert device.is_valid is False
    assert device.last_seen.year == 2026
    assert device.last_seen_timesince == "1 minute"
    assert device.modified.year == 2026
    assert device.registered.year == 2019
    assert device.registration_timesince == "7 years, 3 months"
    assert device.owners == ["owner1"]
    assert device.owners_count == 1
    assert device.device_detail_url == "/cloudmatix/device/u1/"
    assert device.latitude is None
    assert device.geofence_enabled is False


def test_device_defaults_for_additional_fields_when_missing():
    device = Device({"uuid": "u1", "name": "Thermostat1", "serial_number": "s1"})

    assert device.old_uuid == ""
    assert device.is_online is False
    assert device.is_valid is False
    assert device.owners == []
    assert device.owners_count == 0
    assert device.latitude is None


def test_device_status_wraps_state_data():
    # Confirmed live: state_data never actually contains an 'online' key;
    # the real indicator is 'is_online' at the top level of the device
    # record. Device.status must pull from there, not from state_data.
    device = Device({
        "uuid": "u1",
        "name": "Thermostat1",
        "serial_number": "s1",
        "is_online": True,
        "state_data": {"Status_01": "7300"},
    })

    status = device.status
    assert isinstance(status, ThermostatStatus)
    assert status.online == "True"
    assert round(status.temperature_c, 2) == 22.78


def test_device_status_defaults_when_no_state_data():
    device = Device({"uuid": "u1", "name": "Thermostat1", "serial_number": "s1"})

    status = device.status
    assert status.online == "False"
    assert status.temperature_c is None
    assert status.temperature_f is None
    assert status.setpoint is None
    assert status.fan_mode == "auto"
    assert status.system_mode == "unknown"
    assert status.hold_active is False
    assert status.override_active is False
    assert status.override_until == "00:00"


# ---------------------------------------------------------------------------
# ThermostatStatus
# ---------------------------------------------------------------------------

def test_thermostat_status_defaults_on_empty_input():
    status = ThermostatStatus({})
    assert status.online == "False"
    assert status.temperature_c is None
    assert status.temperature_f is None
    assert status.setpoint is None
    assert status.fan_mode == "auto"
    assert status.system_mode == "unknown"
    assert status.hold_active is False
    assert status.override_active is False
    assert status.override_until == "00:00"


def test_thermostat_status_reads_setpoint_from_user_setting_04():
    assert half_c_status({"User_Setting_04": "44"}).setpoint == 22.0


def test_thermostat_status_setpoint_is_mode_aware():
    # Confirmed independently (ohnx/homebridge-bluelink-smart-connect):
    # User_Setting_04 is the heat setpoint, User_Setting_05 is the cool
    # setpoint; only the one matching system_mode is live.
    heat = half_c_status({
        "User_Setting_02": "1", "User_Setting_04": "44", "User_Setting_05": "50",
    })
    assert heat.setpoint == 22.0

    cool = half_c_status({
        "User_Setting_02": "2", "User_Setting_04": "44", "User_Setting_05": "50",
    })
    assert cool.setpoint == 25.0

    # off/unknown mode defaults to the heat setpoint
    off = half_c_status({
        "User_Setting_02": "0", "User_Setting_04": "44", "User_Setting_05": "50",
    })
    assert off.setpoint == 22.0


def test_thermostat_status_reads_fan_mode_from_user_setting_03():
    assert ThermostatStatus({"User_Setting_03": "0"}).fan_mode == "auto"
    assert ThermostatStatus({"User_Setting_03": "1"}).fan_mode == "on"
    assert ThermostatStatus({"User_Setting_03": "3"}).fan_mode == "circulate"


def test_thermostat_status_reads_system_mode_from_user_setting_02():
    assert ThermostatStatus({"User_Setting_02": "0"}).system_mode == "off"
    assert ThermostatStatus({"User_Setting_02": "1"}).system_mode == "heat"
    assert ThermostatStatus({"User_Setting_02": "2"}).system_mode == "cool"


@pytest.mark.parametrize("flags, mode, activity", [
    ("001010000", "1", "heating"),  # Seen live
    ("000010000", "1", "fan"),  # Seen live, with the fan set to on
    ("100010000", "2", "cooling"),  # From another thermostat, like the next
    ("000000000", "2", "idle"),
    ("001010000", "0", "heating"),
    ("100010000", "0", "cooling"),
    ("100010000", "1", "heating"),  # A heat pump, presumably
    ("101010000", "1", "heating"),
    ("000100000", "1", "heating"),  # A heat pump's fuel-burning backup heat
    ("000110000", "0", "heating"),
    ("000001000", "2", "idle"),  # Only a heat pump's valve
    ("000001000", "1", "idle"),
    ("000011000", "2", "fan"),
    ("100011000", "2", "cooling"),
    ("100011000", "1", "heating"),
    ("110010000", "2", "cooling"),  # Second stage
    ("111110000", "1", "heating"),
    ("010010000", "2", None),  # Something unknown is running
    ("000000100", "1", None),
    ("000010010", "1", None),
    ("000010001", "1", None),
    ("0000100", "1", None),
    ("00002000x", "1", None),
])
def test_thermostat_status_reads_activity_from_status_07(flags, mode, activity):
    assert ThermostatStatus({"Status_07": flags, "User_Setting_02": mode}).activity == activity


def test_activity_is_unknown_when_not_reported():
    assert ThermostatStatus({}).activity is None


def test_thermostat_status_reads_hold_active_from_status_04():
    assert ThermostatStatus({"Status_04": "0"}).hold_active is False
    assert ThermostatStatus({"Status_04": "1"}).hold_active is True


def test_thermostat_status_reads_override_active_from_status_05():
    assert ThermostatStatus({"Status_05": "0"}).override_active is False
    assert ThermostatStatus({"Status_05": "1"}).override_active is True


def test_thermostat_status_reads_override_until_from_status_06():
    assert ThermostatStatus({"Status_06": "22:00"}).override_until == "22:00"


def test_thermostat_status_reads_additional_clearly_named_fields():
    status = ThermostatStatus({
        "WiFiSSID": "ExampleWiFi",
        "state_version": 66908,
        "timezone": "US/Eastern",
        "timezone_label": "US/Eastern",
        "setattr_expire": "2026-12-25 02:26:28.362609",
        "mcu_update_attempt": 0,
        "mcu_update_last_version": "7.1",
    })

    assert status.wifi_ssid == "ExampleWiFi"
    assert status.state_version == 66908
    assert status.timezone == "US/Eastern"
    assert status.timezone_label == "US/Eastern"
    assert status.setattr_expire.year == 2026
    assert status.mcu_update_attempt == 0
    assert status.mcu_update_last_version == "7.1"


def test_thermostat_status_defaults_for_additional_fields_when_missing():
    status = ThermostatStatus({})

    assert status.wifi_ssid == ""
    assert status.state_version == 0
    assert status.timezone == ""
    assert status.setattr_expire == ""
    assert status.mcu_update_attempt == 0


def test_thermostat_status_reads_temperature_from_status_01():
    status = ThermostatStatus({"Status_01": "7300"})
    assert round(status.temperature_c, 2) == 22.78
    assert status.temperature_f == 73


# ---------------------------------------------------------------------------
# diff_raw_status
# ---------------------------------------------------------------------------

def test_diff_raw_status_no_changes():
    snapshot = {"Status_01": "7300", "Status_06": "15:58"}
    assert diff_raw_status(snapshot, dict(snapshot)) == {}


def test_diff_raw_status_detects_changed_value():
    old = {"Status_01": "7300", "Status_06": "15:58"}
    new = {"Status_01": "7300", "Status_06": "16:03"}
    assert diff_raw_status(old, new) == {"Status_06": ("15:58", "16:03")}


def test_diff_raw_status_detects_added_key():
    old = {"Status_01": "7300"}
    new = {"Status_01": "7300", "Status_02": "30000"}
    assert diff_raw_status(old, new) == {"Status_02": (None, "30000")}


def test_diff_raw_status_detects_removed_key():
    old = {"Status_01": "7300", "Status_02": "30000"}
    new = {"Status_01": "7300"}
    assert diff_raw_status(old, new) == {"Status_02": ("30000", None)}


def test_diff_raw_status_detects_multiple_simultaneous_changes():
    old = {"Status_01": "7300", "Status_06": "15:58", "Status_16": "-48"}
    new = {"Status_01": "7340", "Status_06": "16:03", "Status_16": "-48"}
    diff = diff_raw_status(old, new)
    assert diff == {
        "Status_01": ("7300", "7340"),
        "Status_06": ("15:58", "16:03"),
    }


# ---------------------------------------------------------------------------
# DaySchedule
# ---------------------------------------------------------------------------

# Real captured PGM_0X values from this investigation.
PRISTINE_PGM = "07004000800400180040022003400700500080046018005002200560"
MORN_EDITED_PGM = "07204100800400180040022003400720510080046018005002200560"


EVENING_EDITED_PGM = "07004000800400181041022003400700500080046018105102200560"
NIGHT_EDITED_PGM = "07004000800400180040022103200700500080046018005002210560"


def test_day_schedule_decodes_every_period():
    assert DaySchedule(PRISTINE_PGM, HALF_C).periods == {
        "morning": ("07:00", 20.0, 25.0, "00"),
        "day": ("08:00", 20.0, 23.0, "00"),
        "evening": ("18:00", 20.0, 25.0, "00"),
        "night": ("22:00", 17.0, 28.0, "00"),
    }


@pytest.mark.parametrize("raw, name, expected", [
    (MORN_EDITED_PGM, "morning", ("07:20", 20.5, 25.5, "00")),
    (EVENING_EDITED_PGM, "evening", ("18:10", 20.5, 25.5, "00")),
    (NIGHT_EDITED_PGM, "night", ("22:10", 16.0, 28.0, "00")),
])
def test_day_schedule_edits_change_only_their_period(raw, name, expected):
    periods = DaySchedule(raw, HALF_C).periods
    assert periods[name] == expected
    assert {k: v for k, v in periods.items() if k != name} == {
        k: v for k, v in DaySchedule(PRISTINE_PGM, HALF_C).periods.items() if k != name}


def test_day_schedule_day_period_after_ten():
    # The next group's leading digit isn't always 0.
    raw = PRISTINE_PGM.replace("0800", "1030")
    assert DaySchedule(raw, HALF_C).periods["morning"] == ("07:00", 20.0, 25.0, "00")
    assert DaySchedule(raw, HALF_C).periods["day"].time == "10:30"


@pytest.mark.parametrize("raw", [
    "", None, "tooshort", "x" * 56,
    "2500" + PRISTINE_PGM[4:],  # Not a time
    "0710" + PRISTINE_PGM[4:],  # Heat and cool times differ
])
def test_day_schedule_not_understood(raw):
    assert DaySchedule(raw, HALF_C).periods == {}
    assert DaySchedule(raw, HALF_C).raw == (raw or "")


@pytest.mark.parametrize("value, period", [
    ("0", "morning"), ("1", "day"), ("2", "evening"), ("3", "night"), ("4", None), (None, None),
])
def test_schedule_period(value, period):
    assert ThermostatStatus({"Status_14": value}).schedule_period == period


def test_thermostat_status_schedules_keyed_by_pgm_slot():
    status = ThermostatStatus({
        "PGM_01": PRISTINE_PGM,
        "PGM_03": MORN_EDITED_PGM,
        "PGM_08": "1111100",
    })
    schedules = status.schedules

    assert sorted(schedules.keys()) == [1, 2, 3, 4, 5, 6, 7]
    assert schedules[1].periods["morning"].time == "07:00"
    assert schedules[3].periods["morning"].time == "07:20"
    # slots with no PGM_0X data default to an empty (all-None) schedule
    assert schedules[2].periods == {}


def test_thermostat_status_schedules_excludes_pgm_08():
    status = ThermostatStatus({"PGM_08": "1111100"})
    assert 8 not in status.schedules


# ---------------------------------------------------------------------------
# unit and setpoint limits
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("setting, serial, unit, scale", [
    ("0", "BL04000001", CELSIUS, HALF_C),
    ("0", "BL05000001", CELSIUS, HALF_C),
    ("0", "BL06000001", CELSIUS, HALF_C),
    ("0", "BL03000001", CELSIUS, WHOLE_C),
    ("0", "", CELSIUS, None),  # Can't tell without a serial number
    ("0", None, CELSIUS, None),
    ("1", "BL04000001", FAHRENHEIT, WHOLE_F),
    ("1", None, FAHRENHEIT, WHOLE_F),
    ("2", "BL04000001", None, None),
    (None, "BL04000001", None, None),
])
def test_unit_and_scale(setting, serial, unit, scale):
    status = ThermostatStatus({"Installer_Setting_09": setting, "User_Setting_04": "44"}, serial)
    assert status.unit == unit
    assert status.scale == scale
    assert status.setpoint == (scale.decode("44") if scale else None)


@pytest.mark.parametrize("dead_band", ["1", "2", "3", "4", "5"])
def test_dead_band_is_not_the_unit(dead_band):
    data = {"Installer_Setting_07": dead_band}
    assert ThermostatStatus(data | {"Installer_Setting_09": "0"}).unit == CELSIUS
    assert ThermostatStatus(data | {"Installer_Setting_09": "1"}).unit == FAHRENHEIT
    assert ThermostatStatus(data).unit is None


@pytest.mark.parametrize("value, limits", [
    ("3207", (32, 7)), ("9045", (90, 45)), ("327", (32, 7)), ("710", (7, 10)), ("97", (9, 7)),
    ("", None), ("7", None), ("bad!", None), ("32070", None),
])
def test_decode_limits(value, limits):
    assert decode_limits(value) == limits


@pytest.mark.parametrize("unit, first, second, heat, cool, either", [
    ("0", "3207", "3207", (7, 32), (7, 32), (7, 32)),
    ("1", "9045", "9045", (45, 90), (45, 90), (45, 90)),
    # Highest heat and lowest cool, then highest cool and lowest heat
    ("1", "7268", "8850", (50, 72), (68, 88), (50, 88)),
    ("1", "6570", "8850", (50, 65), (70, 88), (50, 88)),
    # The app's defaults, if there is only the first
    ("0", "2520", None, (7, 25), (20, 32), (7, 32)),
    ("1", "7268", "", (45, 72), (68, 90), (45, 90)),
])
def test_limits(unit, first, second, heat, cool, either):
    status = ThermostatStatus({
        "Installer_Setting_09": unit, "Installer_Setting_11": first, "Installer_Setting_13": second})
    assert status.setpoint_limits("heat") == heat
    assert status.setpoint_limits("cool") == cool
    assert status.setpoint_limits("off") == status.setpoint_limits(None) == either


@pytest.mark.parametrize("data", [
    {},
    {"Installer_Setting_11": "3207"},
    {"Installer_Setting_09": "0"},
    {"Installer_Setting_09": "0", "Installer_Setting_11": "bad"},
    {"Installer_Setting_09": "0", "Installer_Setting_11": "3207", "Installer_Setting_13": "bad"},
    {"Installer_Setting_09": "0", "Installer_Setting_11": "0732", "Installer_Setting_13": "0732"},
])
def test_limits_unknown(data):
    assert ThermostatStatus(data).setpoint_limits("heat") is None


# ---------------------------------------------------------------------------
# encoding schedules
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [
    PRISTINE_PGM, MORN_EDITED_PGM, EVENING_EDITED_PGM, NIGHT_EDITED_PGM,
    # The rest of those recorded
    "07104000800400180040022003400710500080046018005002200560",
    "07004000800400181041022003400700500080046018105102200560",
    "07004000800400180040022003000700500080046018005002200560",
])
def test_schedule_survives_decoding_and_encoding(raw):
    assert DaySchedule.from_periods(DaySchedule(raw, HALF_C).periods, HALF_C).raw == raw


@pytest.mark.parametrize("change", [
    {"time": "7:00"}, {"time": "24:00"}, {"heat": 60.0}, {"heat": 20.01}, {"cool": -1.0},
])
def test_schedule_that_cannot_be_encoded(change):
    periods = DaySchedule(PRISTINE_PGM, HALF_C).periods
    periods["morning"] = periods["morning"]._replace(**change)
    with pytest.raises(ValueError):
        DaySchedule.from_periods(periods, HALF_C)


def test_schedule_encoding_needs_every_period():
    periods = DaySchedule(PRISTINE_PGM, HALF_C).periods
    del periods["night"]
    with pytest.raises(ValueError):
        DaySchedule.from_periods(periods, HALF_C)


# The factory schedule in Fahrenheit, from the app's code. The times and setpoints
# are the ones in the 7205's user manual.
FACTORY_F_PGM = "06007000800620180070022006200600780080085018007802200820"
FANS_PGM = "07004010800403180040022003400700500080046118005032200562"


def test_schedule_in_fahrenheit():
    day = DaySchedule(FACTORY_F_PGM, WHOLE_F)
    assert day.periods == {
        "morning": ("06:00", 70, 78, "00"),
        "day": ("08:00", 62, 85, "00"),
        "evening": ("18:00", 70, 78, "00"),
        "night": ("22:00", 62, 82, "00"),
    }
    assert DaySchedule.from_periods(day.periods, WHOLE_F).raw == FACTORY_F_PGM


def test_schedule_in_whole_degrees_celsius():
    raw = FACTORY_F_PGM.replace("0600700", "0600070")
    assert DaySchedule(raw, WHOLE_C).periods["morning"].heat == 7
    assert DaySchedule.from_periods(DaySchedule(raw, WHOLE_C).periods, WHOLE_C).raw == raw


def test_schedule_fan_settings_do_not_affect_setpoints_and_are_kept():
    periods = DaySchedule(FANS_PGM, HALF_C).periods
    assert periods["morning"] == ("07:00", 20.0, 25.0, "10")
    assert periods["day"] == ("08:00", 20.0, 23.0, "31")
    assert [p.fans for p in periods.values()] == ["10", "31", "03", "02"]
    periods["day"] = periods["day"]._replace(heat=19.0)
    assert DaySchedule.from_periods(periods, HALF_C).raw == FANS_PGM.replace("0800403", "0800383")


def test_schedule_without_a_known_unit_has_only_times():
    periods = DaySchedule(PRISTINE_PGM, None).periods
    assert periods["morning"] == ("07:00", None, None, "00")


@pytest.mark.parametrize("raw, humidity", [
    ({"Status_03": "45"}, 45), ({"Status_03": "0"}, 0), ({"Status_03": "100"}, 100),
    ({"Status_03": "200"}, None),  # No sensor
    ({"Status_03": "-1"}, None), ({"Status_03": ""}, None), ({}, None),
])
def test_humidity(raw, humidity):
    assert ThermostatStatus(raw).humidity == humidity


@pytest.mark.parametrize("system, auto, has_auto, has_emergency_heat", [
    ("1", "0", False, False), ("1", "1", True, False), ("2", "1", True, False),
    ("3", "0", False, False), ("4", "0", False, True), ("5", "1", True, True),
    ("6", "1", False, False), ("7", "1", True, False), (None, None, False, False),
])
def test_which_modes_there_are(system, auto, has_auto, has_emergency_heat):
    status = ThermostatStatus({
        k: v for k, v in {"Installer_Setting_03": system, "Installer_Setting_06": auto,
                          "Installer_Setting_07": "3"}.items() if v})
    assert (status.has_auto, status.has_emergency_heat) == (has_auto, has_emergency_heat)
    assert status.setpoint_gap == (3 if has_auto else None)


@pytest.mark.parametrize("gap", [None, "", "?"])
def test_unknown_setpoint_gap_is_none_needed(gap):
    assert ThermostatStatus({"Installer_Setting_06": "1", "Installer_Setting_07": gap}).setpoint_gap == 0


@pytest.mark.parametrize("mode, compressor", [
    ("1", "heating"), ("3", "heating"), ("4", "heating"), ("2", "cooling"), ("5", "cooling")])
def test_heat_pump_activity(mode, compressor):
    def activity(flags):
        return ThermostatStatus({"Status_07": flags, "User_Setting_02": mode}).activity
    assert activity("100010000") == compressor
    assert activity("001010000") == "heating"  # Auxiliary or emergency heat
    assert activity("101010000") == "heating"
