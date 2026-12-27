import pytest

from custom_components.bluelink_thermostat.BluelinkClient import (
    DaySchedule,
    Device,
    FAN_MODE_TO_VALUE,
    JsonWrapper,
    SYSTEM_MODE_TO_VALUE,
    ThermostatStatus,
    celsius_to_half_degrees,
    diff_raw_status,
    fahrenheitcents_to_celsius,
    fan_mode_from_user_setting_03,
    half_degrees_c_to_celsius,
    hold_active_from_status_04,
    override_active_from_status_05,
    system_mode_from_user_setting_02,
    to_datetime,
)


# ---------------------------------------------------------------------------
# unit conversion helpers
# ---------------------------------------------------------------------------

def test_fahrenheitcents_to_celsius():
    # 73.00F -> ~22.78C (matches a sample Status_01 value of "7300")
    assert round(fahrenheitcents_to_celsius("7300"), 2) == 22.78
    assert fahrenheitcents_to_celsius(3200) == 0.0  # 32F == 0C


def test_half_degrees_c_to_celsius():
    # Confirmed via live diffing: User_Setting_04 42/44/48 -> 21/22/24C.
    assert half_degrees_c_to_celsius("42") == 21.0
    assert half_degrees_c_to_celsius("44") == 22.0
    assert half_degrees_c_to_celsius("48") == 24.0


def test_celsius_to_half_degrees_is_the_inverse():
    assert celsius_to_half_degrees(21) == 42
    assert celsius_to_half_degrees(22) == 44
    assert celsius_to_half_degrees(24) == 48
    assert celsius_to_half_degrees(20.5) == 41


def test_fan_mode_from_user_setting_03():
    # Confirmed via live diffing + a captured setstateattr request.
    assert fan_mode_from_user_setting_03("0") == "auto"
    assert fan_mode_from_user_setting_03("1") == "on"
    assert fan_mode_from_user_setting_03("3") == "circulate"


def test_fan_mode_from_user_setting_03_unknown_value_passes_through():
    assert fan_mode_from_user_setting_03("2") == "2"


def test_fan_mode_to_value_is_the_inverse_mapping():
    assert FAN_MODE_TO_VALUE == {"auto": 0, "on": 1, "circulate": 3}


def test_system_mode_from_user_setting_02():
    # Confirmed via captured setstateattr requests + readback.
    assert system_mode_from_user_setting_02("0") == "off"
    assert system_mode_from_user_setting_02("1") == "heat"
    assert system_mode_from_user_setting_02("2") == "cool"


def test_system_mode_from_user_setting_02_unknown_value_passes_through():
    assert system_mode_from_user_setting_02("3") == "3"


def test_system_mode_to_value_is_the_inverse_mapping():
    assert SYSTEM_MODE_TO_VALUE == {"off": 0, "heat": 1, "cool": 2}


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
    assert status.temperature_c == 0.0
    assert status.setpoint_c == 0.0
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
    assert status.temperature_c == 0.0
    assert status.setpoint_c == 0.0
    assert status.fan_mode == "auto"
    assert status.system_mode == "unknown"
    assert status.hold_active is False
    assert status.override_active is False
    assert status.override_until == "00:00"


def test_thermostat_status_reads_setpoint_from_user_setting_04():
    status = ThermostatStatus({"User_Setting_04": "44"})
    assert status.setpoint_c == 22.0


def test_thermostat_status_setpoint_is_mode_aware():
    # Confirmed independently (ohnx/homebridge-bluelink-smart-connect):
    # User_Setting_04 is the heat setpoint, User_Setting_05 is the cool
    # setpoint; only the one matching system_mode is live.
    heat = ThermostatStatus({
        "User_Setting_02": "1", "User_Setting_04": "44", "User_Setting_05": "50",
    })
    assert heat.setpoint_c == 22.0

    cool = ThermostatStatus({
        "User_Setting_02": "2", "User_Setting_04": "44", "User_Setting_05": "50",
    })
    assert cool.setpoint_c == 25.0

    # off/unknown mode defaults to the heat setpoint
    off = ThermostatStatus({
        "User_Setting_02": "0", "User_Setting_04": "44", "User_Setting_05": "50",
    })
    assert off.setpoint_c == 22.0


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
    ("000110000", "1", None),  # Something unknown is running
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
    assert DaySchedule(PRISTINE_PGM).periods == {
        "morning": ("07:00", 20.0, 25.0),
        "day": ("08:00", 20.0, 23.0),
        "evening": ("18:00", 20.0, 25.0),
        "night": ("22:00", 17.0, 28.0),
    }


@pytest.mark.parametrize("raw, name, expected", [
    (MORN_EDITED_PGM, "morning", ("07:20", 20.5, 25.5)),
    (EVENING_EDITED_PGM, "evening", ("18:10", 20.5, 25.5)),
    (NIGHT_EDITED_PGM, "night", ("22:10", 16.0, 28.0)),
])
def test_day_schedule_edits_change_only_their_period(raw, name, expected):
    periods = DaySchedule(raw).periods
    assert periods[name] == expected
    assert {k: v for k, v in periods.items() if k != name} == {
        k: v for k, v in DaySchedule(PRISTINE_PGM).periods.items() if k != name}


def test_day_schedule_day_period_after_ten():
    # The next group's leading digit isn't always 0.
    raw = PRISTINE_PGM.replace("0800", "1030")
    assert DaySchedule(raw).periods["morning"] == ("07:00", 20.0, 25.0)
    assert DaySchedule(raw).periods["day"].time == "10:30"


@pytest.mark.parametrize("raw", [
    "", None, "tooshort", "x" * 56,
    "2500" + PRISTINE_PGM[4:],  # Not a time
    "0710" + PRISTINE_PGM[4:],  # Heat and cool times differ
])
def test_day_schedule_not_understood(raw):
    assert DaySchedule(raw).periods == {}
    assert DaySchedule(raw).raw == (raw or "")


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

def test_unit_and_limits():
    status = ThermostatStatus({"Installer_Setting_07": "2", "Installer_Setting_11": "3207"})
    assert status.is_celsius is True
    assert status.setpoint_limits_c == (7.0, 32.0)


@pytest.mark.parametrize("data", [
    {},
    {"Installer_Setting_07": "3", "Installer_Setting_11": "9045"},
    {"Installer_Setting_07": "2", "Installer_Setting_11": "bad"},
    {"Installer_Setting_07": "2", "Installer_Setting_11": "0732"},
])
def test_limits_unknown(data):
    assert ThermostatStatus(data).setpoint_limits_c is None


def test_fahrenheit_and_unknown_units():
    assert ThermostatStatus({"Installer_Setting_07": "3"}).is_celsius is False
    assert ThermostatStatus({}).is_celsius is None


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
    assert DaySchedule.from_periods(DaySchedule(raw).periods).raw == raw


@pytest.mark.parametrize("change", [
    {"time": "7:00"}, {"time": "24:00"}, {"heat_c": 60.0}, {"heat_c": 20.01}, {"cool_c": -1.0},
])
def test_schedule_that_cannot_be_encoded(change):
    periods = DaySchedule(PRISTINE_PGM).periods
    periods["morning"] = periods["morning"]._replace(**change)
    with pytest.raises(ValueError):
        DaySchedule.from_periods(periods)


def test_schedule_encoding_needs_every_period():
    periods = DaySchedule(PRISTINE_PGM).periods
    del periods["night"]
    with pytest.raises(ValueError):
        DaySchedule.from_periods(periods)
