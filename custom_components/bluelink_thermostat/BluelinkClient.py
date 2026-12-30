from datetime import datetime
import logging
import re
import threading
from typing import NamedTuple
from urllib.parse import quote
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


logger = logging.getLogger(__name__)

# central/default timeout (seconds) for network calls
DEFAULT_TIMEOUT = 10

# Writes use ?wait=True, which blocks for about 7 seconds whenever the
# thermostat doesn't pick the change up straight away.
WRITE_TIMEOUT = 30

# Base API URL 
BASE_URL = "https://sd2.bluelinksmartconnect.com/api/v1/braeburn"


class BluelinkError(Exception):
    """A BlueLink request failed."""


class BluelinkAuthError(BluelinkError):
    """The username or password was rejected."""


class BluelinkConnectionError(BluelinkError):
    """The BlueLink service could not be reached, or had a server error."""


class BluelinkRateLimitError(BluelinkError):
    """The BlueLink service asked us to slow down."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class BluelinkRefusedError(BluelinkError):
    """The BlueLink service answered that it won't do what was asked."""


class BluelinkUnsupportedError(BluelinkError):
    """The request isn't safe for this thermostat's configuration."""


def without_ids(message):
    """Leave device IDs out of a message, since people share their logs."""
    return re.sub(r"(/(?:devices|manage)/)[^/\s]+", r"\1...", message)

def to_datetime(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

def to_datetime_with_zone(value):
    parsed = to_datetime(value)
    if parsed.tzinfo is None:
        raise ValueError(f"No time zone: {value}")
    return parsed

def fahrenheitcents_to_celsius(fc):
    fc = float(fc)
    f = fc / 100.0
    c = (f - 32) * 5.0/9.0
    return c

CELSIUS = "°C"
FAHRENHEIT = "°F"

# Serial numbers starting with these are thermostats that store Celsius
# setpoints in half degrees. Others only have whole degrees. This list, and the
# rest of what is described here as the app's, is from the code of BlueLink's
# web app, https://webapp.bluelinksmartconnect.com/webapp/.
HALF_DEGREE_SERIALS = ("BL04", "BL05", "BL06")

# (highest, lowest) setpoints that the app assumes if they aren't reported.
DEFAULT_LIMITS = {CELSIUS: (32, 7), FAHRENHEIT: (90, 45)}


class TemperatureScale(NamedTuple):
    """How a thermostat stores its setpoints."""

    unit: str  # CELSIUS or FAHRENHEIT
    per_degree: int  # 2 if stored in half degrees, otherwise 1

    @property
    def step(self) -> float:
        """The smallest change to a setpoint, in degrees."""
        return 1 / self.per_degree

    # Stored setpoints have at most two digits. Both of these raise ValueError for
    # anything else, including NaN.

    def decode(self, value) -> float:
        """Convert a stored setpoint to degrees."""
        stored = int(value)
        if not 0 <= stored <= 99:
            raise ValueError(f"Not a stored setpoint: {value}")
        return stored / self.per_degree

    def encode(self, degrees: float) -> str:
        """Convert degrees to a stored setpoint, padded as the app does."""
        stored = degrees * self.per_degree
        if not 0 <= stored <= 99:
            raise ValueError(f"Not a setpoint: {degrees} {self.unit}")
        return f"{round(stored):02}"


def decode_limits(value):
    """Split a pair of limits, highest first, or return None if not understood.

    Seen live: "3207" for 32 and 7. The app also allows for the numbers not
    being padded to two digits.
    """
    if not re.fullmatch(r"[0-9]{2,4}", value):
        return None
    split = 2 if len(value) == 4 or (len(value) == 3 and value[0] < "7") else 1
    return int(value[:split]), int(value[split:])

# User_Setting_03 (the fan mode) confirmed via live diffing + a captured
# setstateattr request: 0 -> Auto, 1 -> On, 3 -> Circulate. 2 is from the
# app's code: the fan follows the settings in the schedule. Only some
# thermostats have that: see has_fan_program. FAN_MODE_TO_VALUE is derived from
# this so the two can't drift out of sync.
FAN_PROGRAM = "program"
FAN_MODE_BY_VALUE = {"0": "auto", "1": "on", "2": FAN_PROGRAM, "3": "circulate"}
FAN_MODE_TO_VALUE = {name: int(value) for value, name in FAN_MODE_BY_VALUE.items()}

def fan_mode_from_user_setting_03(value):
    return FAN_MODE_BY_VALUE.get(str(value), str(value))

# User_Setting_02 (heat/cool mode) confirmed via captured setstateattr
# requests + readback: 0 -> Off, 1 -> Heat, 2 -> Cool. Writes to this
# field only seem to land if sent right after the device's last check-in
# (stale last_seen -> rejected, state_version unchanged). The rest are from
# the app's code, and haven't been seen live. In auto, the thermostat changes
# between 4 and 5 by itself. The app only ever sends 4. Any other values pass
# through raw rather than being guessed.
EMERGENCY_HEAT = "emergency_heat"
AUTO_MODES = ("auto_heat", "auto_cool")
SYSTEM_MODE_BY_VALUE = {
    "0": "off", "1": "heat", "2": "cool", "3": EMERGENCY_HEAT, "4": "auto_heat", "5": "auto_cool"}
SYSTEM_MODE_TO_VALUE = {"off": 0, "heat": 1, "cool": 2, EMERGENCY_HEAT: 3, "auto": 4}
HEATING_MODES = ("heat", EMERGENCY_HEAT, "auto_heat")

# Installer_Setting_03, the type of system, from the app's code: 1 and 2 are
# conventional, and 3, 4 and 5 are heat pumps with 1, 2 and 3 stages of heat.
# The app offers emergency heat on these.
EMERGENCY_HEAT_SYSTEMS = ("4", "5")
HEAT_PUMP_SYSTEMS = ("3", "4", "5")
# Named as in the installer guide: CONV 11 has 1 stage of heat and 1 of cool.
SYSTEM_TYPE_BY_VALUE = {
    "1": "conventional_11", "2": "conventional_22",
    "3": "heat_pump_11", "4": "heat_pump_22", "5": "heat_pump_32"}
# The app doesn't know what this one is either, but offers it no auto mode.
UNKNOWN_SYSTEM = "6"

def system_mode_from_user_setting_02(value):
    return SYSTEM_MODE_BY_VALUE.get(str(value), str(value))

def measured_fahrenheit(value):
    """Convert from hundredths of °F, or return None if it isn't a measurement.

    200 °F is what the app knows as "LO", too cold to measure, and 300 °F is "HI",
    too hot. The second also means that there is no outdoor sensor. So nothing from
    200 up is a temperature.
    """
    degrees = float(value) / 100
    return degrees if -100 <= degrees < 200 else None

def measured_celsius(value):
    return None if measured_fahrenheit(value) is None else fahrenheitcents_to_celsius(value)

def battery_low_from_status_08(value):
    """The app shows "OK" for 0 and "REPLACE" for anything else."""
    return None if value == "" else str(value) != "0"

def wifi_signal_from_status_16(value):
    """Signal strength in dBm, which is always negative."""
    dbm = int(value) if value != "" else 0
    return dbm if -128 <= dbm < 0 else None

def flag(value):
    """Whether a flag is on, or None if that isn't known."""
    return {"0": False, "1": True}.get(str(value))

# The thermostat's reminders to change something, and the flags that are on when they
# are due. User_Setting_11 has them in the same order.
REMINDERS = {
    "furnace_filter": "Status_17", "humidifier_pads": "Status_18",
    "uv_bulbs": "Status_19"}

# The app's names for the flags in Status_07. The first six are the terminals:
# compressor stages 1 and 2, heat stages 1 and 2, the fan, and the valve that sets
# whether a heat pump heats or cools. The app doesn't explain the last three.
RELAYS = ("Y1", "Y2", "W1", "W2", "G", "O/B", "H", "A", "D")

def relays_from_status_07(value):
    """The names of the relays that are on, or None if that isn't known."""
    flags = str(value)
    if len(flags) != len(RELAYS) or set(flags) - {'0', '1'}:
        return None
    return tuple(name for name, flag in zip(RELAYS, flags) if flag == '1')

def percent(value):
    """A percentage, or None if it isn't one.

    Status_03 is "200" without a humidity sensor, which is what the app looks for.
    """
    number = int(value)
    return number if 0 <= number <= 100 else None

# The humidity setpoints, from the app's code: where each is, the lowest and highest it
# can be, and how far apart they have to be if the thermostat uses both.
HUMIDITY_SETPOINT_KEYS = {"humidify": "User_Setting_06", "dehumidify": "User_Setting_08"}
HUMIDITY_LIMITS = {"humidify": (10, 50), "dehumidify": (40, 80)}
HUMIDITY_GAP = 10

def hold_active_from_status_04(value):
    # Status_04 (Permanent Hold) confirmed via an isolated before/after
    # setstateattr request, with the device's last_seen advancing between
    # the two polls: 0 -> following schedule, 1 -> permanent hold active.
    return str(value) == "1"

def override_active_from_status_05(value):
    # Status_05 ("Override" in the app) confirmed live: adjusting the
    # setpoint directly (without going through the dedicated Hold menu)
    # set this to 1 alongside Status_06 holding a revert time. It's a
    # separate, mutually-exclusive flag from Status_04 (Permanent Hold)
    # -- an override that isn't resolved by its revert time was observed
    # to escalate into a permanent hold, at which point this clears back
    # to 0.
    return str(value) == "1"

def diff_raw_status(old: dict, new: dict) -> dict:
    """Return {key: (old_value, new_value)} for every key whose value
    differs between two raw state_data snapshots, including keys added
    or removed between the two (missing side reported as None)."""
    changed = {}
    for key in set(old) | set(new):
        old_value, new_value = old.get(key), new.get(key)
        if old_value != new_value:
            changed[key] = (old_value, new_value)
    return changed


# Fields that a warning was logged for. Once is enough: they are read at every poll.
_not_understood = set()


class JsonWrapper:
    def __init__(self, json_obj: dict, fields: dict[str, tuple[str, type, object]]):
        """
        A base class that wraps a JSON object and provides typed properties for specified fields.
        Example:
            {
                "temperature": ("temp_c", float, 0.0),
                "humidity": ("hum", int, -1),
                "timestamp": ("ts", to_datetime, None),
            }
        """
        self._data = json_obj if isinstance(json_obj, dict) else {}

        # Normalize and store fields mapping as: attr -> (json_key, converter, default)
        normalized = {}
        for attr_name, (json_key, converter, default) in fields.items():
            if not json_key:
                json_key = attr_name
            normalized[attr_name] = (json_key, converter, default)

            # Create a property on the class only if it doesn't already exist.
            # Property will call _safe_get(attr_name) which uses the normalized mapping.
            if not hasattr(type(self), attr_name):
                def make_prop(a=attr_name):
                    return property(lambda self: self._safe_get(a))
                setattr(type(self), attr_name, make_prop())

        self._fields = normalized

    def _safe_get(self, attr):
        """Return the converted value for the attribute or its default on error/missing."""
        if attr not in self._fields:
            raise AttributeError(attr)
        json_key, converter, default = self._fields[attr]
        return self._safe_get_key(json_key, converter, default)

    def _safe_get_key(self, json_key, converter, default):
        """Like _safe_get, but for a raw key not registered in self._fields
        (e.g. a field whose source key depends on another field's value,
        handled via a hand-written @property instead)."""
        value = self._data.get(json_key)
        if value is None:
            return default
        try:
            return converter(value) if converter else value
        except Exception:
            # The value isn't logged, in case it is private. Otherwise, it is in the
            # diagnostics download.
            if json_key not in _not_understood:
                _not_understood.add(json_key)
                logger.warning("Ignoring %s: its value isn't understood", json_key)
            return default

    @property
    def field_names(self): return list(self._fields.keys())

    @property
    def raw(self): return self._data


class Device(JsonWrapper):
    def __init__(self, device_info):
        super().__init__(device_info, {
            'created': ('', to_datetime, ''),
            'firmware_last_updated': ('', to_datetime, ''),
            'firmware_version': ('', str, ''),
            'first_registered': ('', to_datetime, ''),
            'uuid': ('', str, ''),
            'name': ('', str, ''),
            'serial_number': ('', str, ''),
            'old_uuid': ('', str, ''),
            'is_online': ('', None, False),
            'is_valid': ('', None, False),
            'last_seen': ('', to_datetime, ''),
            'last_seen_timesince': ('', str, ''),
            'modified': ('', to_datetime, ''),
            'registered': ('', to_datetime, ''),
            'registration_timesince': ('', str, ''),
            'owners': ('', None, []),
            'owners_count': ('', int, 0),
            'pretty_url': ('', str, ''),
            'device_detail_url': ('', str, ''),
            'product_detail_url': ('', str, ''),
            'vendor_detail_url': ('', str, ''),
            'latitude': ('', float, None),
            'longitude': ('', float, None),
            'geofence_enabled': ('', None, False),
        })

    # For the user. Use the name alone in the log, as serial numbers are private.
    def __str__(self): return f"{self.name} ({self.serial_number})"

    @property
    def status(self):
        return status_from_record(self._data, self.serial_number)

    @property
    def model(self) -> str | None:
        return self._product('name')

    @property
    def manufacturer(self) -> str | None:
        return self._product('vendor', 'name')

    def _product(self, *keys):
        """Return text from the product's record, or None if it isn't there."""
        value = self._data.get('product')
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        return value if value and isinstance(value, str) else None


def status_from_record(record: dict, serial_number) -> "ThermostatStatus":
    """Read the state from a device's record.

    Confirmed live: state_data never actually contains an 'online' key; the real
    indicator is 'is_online' at the top level of the record, so it has to be
    carried in explicitly here. So does when the thermostat last checked in.
    """
    state = record.get('state_data')
    state = dict(state) if isinstance(state, dict) else {}
    state['is_online'] = record.get('is_online')
    state['device_last_seen'] = record.get('last_seen')
    return ThermostatStatus(state, serial_number)


SCHEDULE_PERIODS = ("morning", "day", "evening", "night")


class SchedulePeriod(NamedTuple):
    time: str  # "HH:MM", by the thermostat's own clock
    heat: float | None  # In the thermostat's own unit. None if that is unknown.
    cool: float | None
    # The fan setting's digit when heating, then when cooling. Only kept so that
    # edits don't change it.
    fans: str = "00"


class DaySchedule:
    """Decodes a single PGM_0X schedule string.

    Each PGM_0X is 56 digits: eight 7-digit groups, each HHMM, then a two-digit
    setpoint, then a fan setting as in User_Setting_03 (or 2, which the app calls
    PROG). "0700400" is 07:00, 20.0C if stored in half degrees, fan on auto. The
    first four groups are the morning, day, evening and night heat settings, and
    the last four are the cool settings, repeating the same times.

    This is how the app reads and writes them. Its factory schedule in
    Fahrenheit starts "0600700", and the user manual gives that as 6:00, 70F.
    """

    def __init__(self, raw: str, scale: TemperatureScale | None):
        self._raw = raw if isinstance(raw, str) else ""
        self._scale = scale

    @property
    def raw(self):
        return self._raw

    @property
    def periods(self) -> dict[str, SchedulePeriod]:
        """The day's periods by name, or {} if the string isn't understood."""
        if not re.fullmatch(r"[0-9]{56}", self._raw):
            return {}
        groups = [(self._raw[i:i + 4], self._raw[i + 4:i + 6], self._raw[i + 6])
                  for i in range(0, 56, 7)]
        periods = {}
        for name, (time, heat, heat_fan), (cool_time, cool, cool_fan) in zip(
                SCHEDULE_PERIODS, groups[:4], groups[4:]):
            if time != cool_time or time[:2] > "23" or time[2:] > "59":
                return {}
            periods[name] = SchedulePeriod(
                f"{time[:2]}:{time[2:]}",
                self._scale.decode(heat) if self._scale else None,
                self._scale.decode(cool) if self._scale else None,
                heat_fan + cool_fan,
            )
        return periods

    @classmethod
    def from_periods(
        cls, periods: dict[str, SchedulePeriod], scale: TemperatureScale
    ) -> "DaySchedule":
        """Encode a day. Raises ValueError if the result wouldn't decode back
        to the same periods."""
        if set(periods) != set(SCHEDULE_PERIODS):
            raise ValueError(f"A day needs exactly these periods: {SCHEDULE_PERIODS}")
        ordered = [periods[name] for name in SCHEDULE_PERIODS]
        times = [period.time.replace(':', '') for period in ordered]
        heat = [scale.encode(period.heat) + period.fans[0] for period in ordered]
        cool = [scale.encode(period.cool) + period.fans[1] for period in ordered]
        day = cls("".join(map(str.__add__, times * 2, heat + cool)), scale)
        if day.periods != periods:
            raise ValueError(f"Can't encode schedule: {periods}")
        return day


class ThermostatStatus(JsonWrapper):
    def __init__(self, status_info, serial_number=None):
        """How Celsius setpoints are stored depends on the serial number, so
        without one they are unknown."""
        self._serial_number = serial_number
        super().__init__(status_info, {
            'online': ('is_online', str, 'False'),
            'last_seen': ('device_last_seen', to_datetime_with_zone, None),
            # Always reported in Fahrenheit, whatever the thermostat shows.
            'temperature_c': ('Status_01', measured_celsius, None),
            'temperature_f': ('Status_01', measured_fahrenheit, None),
            # Only from the app's code. Taken to be in Fahrenheit like the room
            # temperature, but the app doesn't convert it for a thermostat in
            # Celsius, so that isn't certain.
            'outdoor_temperature_f': ('Status_02', measured_fahrenheit, None),
            'battery_low': ('Status_08', battery_low_from_status_08, None),
            'wifi_signal': ('Status_16', wifi_signal_from_status_16, None),
            'wifi_version': ('Status_11', str, ''),
            # The app shows this as "Heat Pump Check Warning", on or off. None of the
            # guides say what causes it.
            'heat_pump_check': ('Status_20', flag, None),
            'relays': ('Status_07', relays_from_status_07, None),
            'system_type': (
                'Installer_Setting_03',
                lambda value: SYSTEM_TYPE_BY_VALUE.get(str(value)), None),
            'humidity': ('Status_03', percent, None),
            # These are overridden below as @properties. They are only here
            # so that they show up in field_names.
            'unit': ('Installer_Setting_09', None, None),
            'setpoint': ('User_Setting_04', None, None),
            'reminders': ('User_Setting_11', None, None),
            'humidity_controls': ('Installer_Setting_10', None, None),
            'fan_mode': ('User_Setting_03', fan_mode_from_user_setting_03, 'auto'),
            'system_mode': ('User_Setting_02', system_mode_from_user_setting_02, 'unknown'),
            'hold_active': ('Status_04', hold_active_from_status_04, False),
            'override_active': ('Status_05', override_active_from_status_05, False),
            'override_until': ('Status_06', str, '00:00'),
            'wifi_ssid': ('WiFiSSID', str, ''),
            'state_version': ('state_version', int, 0),
            # Account-level timezone, echoed into every device's state_data
            # (confirmed live: changing the account timezone changed this
            # for a device without touching anything else) -- not a
            # per-device setting despite appearing here.
            'timezone': ('timezone', str, ''),
            'timezone_label': ('timezone_label', str, ''),
            # Bookkeeping for a pending setstateattr write, not a device
            # clock reading (see the long investigation in git history).
            'setattr_expire': ('setattr_expire', to_datetime, ''),
            'mcu_update_attempt': ('mcu_update_attempt', int, 0),
            'mcu_update_last_version': ('mcu_update_last_version', str, ''),
        })

    @staticmethod
    def setpoint_key(mode):
        # Confirmed independently (ohnx/homebridge-bluelink-smart-connect):
        # User_Setting_04 is the heat setpoint, User_Setting_05 is the cool
        # setpoint -- only the one matching the current system_mode is
        # actually live; the other just holds a stale/unrelated value.
        # In auto, both are. This is then the one it is following now.
        # Defaults to the heat setpoint when mode is off/unknown.
        return 'User_Setting_05' if mode in ('cool', 'auto_cool') else 'User_Setting_04'

    def setpoint_for_mode(self, mode):
        """Return the stored setpoint for a system mode, in the thermostat's
        own unit, or None if unknown."""
        scale = self.scale
        return self._safe_get_key(self.setpoint_key(mode), scale.decode, None) if scale else None

    @property
    def setpoint(self):
        return self.setpoint_for_mode(self.system_mode)

    @property
    def activity(self):
        """What the equipment is doing: "heating", "cooling", "fan" or "idle".

        None if unknown. Seen live: W1 and G while heating, G for the fan, and
        that cooling works. Y1 is the compressor, so it means heating in the
        heating modes, as on a heat pump. The app does the same.
        """
        if self.relays is None:
            return None
        # O/B only sets the direction, and can stay on when nothing runs.
        on = set(self.relays) - {'O/B'}
        # W2 can be on alone: a heat pump whose backup heat burns fuel turns the
        # compressor off to use it.
        if on & {'W1', 'W2'} or ('Y1' in on and self.system_mode in HEATING_MODES):
            return 'heating'
        if 'Y1' in on:
            return 'cooling'
        if on - {'G'}:
            return None  # Something unknown is running, so don't guess
        return 'fan' if on else 'idle'

    @property
    def unit(self):
        """The thermostat's own unit, CELSIUS or FAHRENHEIT, or None if unknown.

        The app reads it from here. Installer_Setting_07 is something else: the
        smallest gap between the heat and cool setpoints in auto mode. It only
        looks like the unit because it is usually 2 in Celsius and 3 in
        Fahrenheit.
        """
        return {'0': CELSIUS, '1': FAHRENHEIT}.get(str(self._data.get('Installer_Setting_09')))

    @property
    def scale(self) -> TemperatureScale | None:
        """How setpoints are stored, or None if unknown."""
        if self.unit == FAHRENHEIT:
            return TemperatureScale(FAHRENHEIT, 1)
        if self.unit == CELSIUS and self._serial_number:
            half_degrees = self._serial_number.startswith(HALF_DEGREE_SERIALS)
            return TemperatureScale(CELSIUS, 2 if half_degrees else 1)
        return None

    def setpoint_limits(self, mode):
        """(min, max) allowed setpoint for a system mode, in the thermostat's own
        unit, or None if unknown. If the mode is neither heat nor cool, the range
        covers both.

        As the app reads them, Installer_Setting_11 is the highest heat and lowest
        cool setpoint, and 13 is the highest cool and lowest heat setpoint. They
        are in whole degrees even if setpoints are in half degrees.
        """
        if self.unit is None:
            return None
        first = decode_limits(str(self._data.get('Installer_Setting_11') or ''))
        second = self._data.get('Installer_Setting_13')
        second = decode_limits(str(second)) if second else DEFAULT_LIMITS[self.unit]
        if first is None or second is None:
            return None
        (heat_high, cool_low), (cool_high, heat_low) = first, second
        low, high = {'heat': (heat_low, heat_high), 'cool': (cool_low, cool_high)}.get(
            mode, (min(heat_low, cool_low), max(heat_high, cool_high)))
        return (float(low), float(high)) if low < high else None

    @property
    def has_auto(self) -> bool:
        """Whether auto changeover is enabled, in the thermostat's installer
        settings. Only then does it have an auto mode."""
        return (str(self._data.get('Installer_Setting_06')) == '1'
                and str(self._data.get('Installer_Setting_03')) != UNKNOWN_SYSTEM)

    @property
    def has_fan_program(self) -> bool:
        """Whether the fan can follow the schedule, by the app's rules. It isn't
        offered on the models with half degrees, on a thermostat without a
        schedule, or if the fan is locked to circulate."""
        return (bool(self._serial_number)
                and not self._serial_number.startswith(HALF_DEGREE_SERIALS)
                and str(self._data.get('Installer_Setting_02')) in ('1', '2')
                and str(self._data.get('Installer_Setting_08')) != '2')

    @property
    def is_heat_pump(self) -> bool:
        return str(self._data.get('Installer_Setting_03')) in HEAT_PUMP_SYSTEMS

    @property
    def humidity_controls(self) -> tuple[str, ...]:
        """Which humidity setpoints are in use: "humidify", "dehumidify", both or none.

        By the app's rules. There has to be a humidity reading, and
        Installer_Setting_10 has a digit for each, where 0 is off. The app doesn't
        say what the other digits mean.
        """
        enabled = str(self._data.get('Installer_Setting_10'))
        if self.humidity is None or not re.fullmatch(r"[0-9]{2}", enabled):
            return ()
        return tuple(
            kind for kind, digit in zip(HUMIDITY_SETPOINT_KEYS, enabled) if digit != "0")

    def humidity_setpoint(self, kind: str) -> int | None:
        """The "humidify" or "dehumidify" setpoint in percent, or None if unknown."""
        return self._safe_get_key(HUMIDITY_SETPOINT_KEYS[kind], percent, None)

    @property
    def reminders(self) -> dict[str, bool | None]:
        """Whether each reminder is due, for the ones turned on at the thermostat.

        The others are left out, as their flag is off whatever the state of the
        filter. This is from the app's code, which only offers alerts for these:
        User_Setting_11 has three digits for each, and 000 means off. The 7205 only
        has the filter's, which its manual says is set to 30 to 365 days.
        """
        settings = re.fullmatch(
            r"([0-9]{3})([0-9]{3})([0-9]{3})", str(self._data.get('User_Setting_11')))
        if not settings:
            return {}
        return {
            name: flag(self._data.get(key))
            for (name, key), setting in zip(REMINDERS.items(), settings.groups())
            if setting != "000"}

    @property
    def has_emergency_heat(self) -> bool:
        """Whether the thermostat has an emergency heat mode."""
        return str(self._data.get('Installer_Setting_03')) in EMERGENCY_HEAT_SYSTEMS

    @property
    def setpoint_gap(self) -> int | None:
        """How far cool setpoints must be above heat ones, in degrees of the
        thermostat's own unit, or None if they needn't be.

        This applies in every mode once auto changeover is enabled, and to the
        schedule. The manual says the thermostat moves the other setpoint if one
        is set too close. The app moves it itself.
        """
        if not self.has_auto:
            return None
        gap = str(self._data.get('Installer_Setting_07') or '')
        return int(gap) if gap.isdecimal() else 0

    @property
    def schedule_period(self):
        """Which schedule period the thermostat is in, or None if unknown.

        Status_14 was seen as 1, 2 and 3 in the day, evening and night
        periods, including during a hold. 0 for morning is inferred.
        """
        return dict(zip("0123", SCHEDULE_PERIODS)).get(str(self._data.get('Status_14')))

    @property
    def schedules(self):
        """Decoded schedule programs, keyed by PGM slot number (1-7).

        Slots 1-7 are Monday to Sunday: 6 and 7 are confirmed as Saturday
        and Sunday, a Thursday was seen using slots 1-5, and those are taken
        to be in order from Monday. PGM_08 is a day-of-week
        bitmask (which slots an edit targeted), not a schedule, so it's
        excluded here.
        """
        return {i: DaySchedule(self._data.get(f"PGM_0{i}", ""), self.scale) for i in range(1, 8)}

class BluelinkClient:
    def __init__(self, username, password, session: requests.Session = None, timeout: int = DEFAULT_TIMEOUT,
                 raise_errors: bool = False, write_timeout: int = WRITE_TIMEOUT):
        """With raise_errors, failures raise a BluelinkError subclass.
        Otherwise they are logged, and methods return None (or [])."""
        self._username = username
        self._password = password
        self._raise_errors = raise_errors
        self._write_timeout = write_timeout
        self._login_lock = threading.Lock()

        # Initialize attributes to safe defaults to avoid AttributeError on access.
        self._auth_token = None
        self._devices = []
        # Whether the service has refused the username or password.
        self._refused = False

        # allow injecting a session (useful for tests); otherwise create one with retries
        write_session = session
        if session is None:
            session = requests.Session()
            # Writes get their own connection so that polling can continue
            # while one blocks, and no automatic retries: the caller decides
            # when to resend. Cookies are shared, as in a single session.
            write_session = requests.Session()
            write_session.cookies = session.cookies
            # Login is a POST; urllib3's default allowed_methods excludes POST,
            # so without this override a 5xx on login would never be retried.
            retries = Retry(
                total=3,
                backoff_factor=0.3,
                status_forcelist=[500, 502, 503, 504],
                allowed_methods=Retry.DEFAULT_ALLOWED_METHODS | frozenset(["POST"]),
                # Report rate limiting to the caller instead of sleeping here.
                respect_retry_after_header=False,
            )
            adapter = HTTPAdapter(max_retries=retries)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
        self._session = session
        self._write_session = write_session
        self._timeout = timeout

    @property
    def auth_token(self): return self._auth_token

    @property
    def device_list(self): return self._devices


    def close(self):
        """Close the network connections."""
        self._session.close()
        self._write_session.close()

    def login(self):
        """Log in. With raise_errors, once the service refuses the username or
        password, only calling this tries them again: too many failures could get
        the account locked."""
        self._refused = False
        try:
            self._auth_token = self.get_auth_token()
        except BluelinkAuthError:
            self._refused = True
            self._auth_token = None
            raise
        return self._auth_token is not None

    def get_auth_token(self):
        """Authenticate and return an authorization token"""
        login_url = f"{BASE_URL}/rest-auth/login/"
        payload = {
            "username": self._username,
            "password": self._password
        }

        resp = self._request("post", login_url, json=payload)
        if not resp:
            return None

        try:
            data = resp.json()
            token = data.get("key")
        except (ValueError, AttributeError) as e:
            return self._fail(BluelinkError(f"Failed to parse login response: {e}"))
        if not token or not isinstance(token, str):
            return self._fail(BluelinkError("Login response had no token"))
        return token

    def load_device_list(self):
        '''Get list of devices.'''
        url = f'{BASE_URL}/devices/'
        resp = self._authed_request("get", url)
        if resp:
            try:
                data = resp.json()
                if not isinstance(data, list):
                    raise ValueError("expected a list")
                # Without an ID, a thermostat can't be read or changed.
                self._devices = [device for device in map(Device, data) if device.uuid]
            except ValueError as e:
                self._devices = self._fail(
                    BluelinkError(f"Failed to decode device list JSON: {e}")) or []
        else:
            self._devices = []
        return self._devices

    def get_device_status(self, device):
        url = f"{BASE_URL}/devices/{quote(device.uuid, safe='')}/"
        resp = self._authed_request("get", url)
        if resp:
            try:
                record = resp.json()
                state = record.get('state_data')
                if not state or not isinstance(state, dict):
                    raise ValueError("it has no state")
                return status_from_record(record, device.serial_number)
            except (ValueError, AttributeError) as e:
                return self._fail(
                    BluelinkError(f"Failed to decode device status for {device.name}: {e}"))
        else:
            return None

    def set_fan_mode(self, device, mode: str):
        """Set the fan mode to 'auto', 'on', or 'circulate'.

        Confirmed live (diffing + a captured setstateattr request) that
        this writes User_Setting_03. The cloud accepts the write
        immediately, but it's only applied once the device next checks
        in -- the returned status may still show the old value. The
        official mobile app polls status every 15 seconds, so a caller
        that needs to confirm the change should poll get_device_status
        on a similar cadence rather than expecting it instantly.
        """
        if mode not in FAN_MODE_TO_VALUE:
            raise ValueError(
                f"Unknown fan mode {mode!r}; expected one of {sorted(FAN_MODE_TO_VALUE)}"
            )
        return self._set_device_attribute(device, "User_Setting_03", FAN_MODE_TO_VALUE[mode])

    def set_system_mode(self, device, mode: str):
        """Set the mode to 'off', 'heat', 'cool', 'emergency_heat' or 'auto'.

        The last two are only on some thermostats: see has_emergency_heat and
        has_auto. They are from the app's code, and haven't been tried live.

        Confirmed live (captured setstateattr requests + readback) that
        this writes User_Setting_02. Unlike set_fan_mode, writes here were
        twice observed to be silently rejected (state_version unchanged
        in the response, no error field) when sent while the device's
        last check-in was stale, then succeeded on a plain retry sent
        shortly after a check-in. This method does not retry
        automatically -- callers should check whether the write actually
        applied (e.g. by polling get_device_status) and retry themselves
        if not.
        """
        if mode not in SYSTEM_MODE_TO_VALUE:
            raise ValueError(
                f"Unknown system mode {mode!r}; expected one of {sorted(SYSTEM_MODE_TO_VALUE)}"
            )
        return self._set_device_attribute(device, "User_Setting_02", SYSTEM_MODE_TO_VALUE[mode])

    def set_setpoint(self, device, degrees: float, mode: str = None,
                     scale: TemperatureScale = None):
        """Set the setpoint, in the thermostat's own unit.

        Confirmed live via several captured setstateattr requests +
        readback on a thermostat that stores half degrees Celsius (e.g.
        21C -> 42, 22C -> 44, 24C -> 48). User_Setting_04 is the heat
        setpoint and User_Setting_05 the cool one, and only the one
        matching the current system_mode is actually live. Pass the mode
        and scale if they're already known, having checked the setpoint
        against setpoint_limits. Otherwise this method fetches the current
        status first, and writes nothing if that fails or doesn't say how the
        thermostat stores setpoints. It raises ValueError if the setpoint is
        outside the thermostat's limits.

        Setting this also appeared to engage Status_05 ("Override") as a
        side effect when done outside the dedicated Hold menu -- that's
        the real app's behavior, not something this method does
        explicitly.
        """
        if mode is None or scale is None:
            status = self.get_device_status(device)
            if status is None:
                logger.warning(
                    "Setpoint not sent: couldn't read the settings of %s", device.name)
                return None
            mode = mode or status.system_mode
            scale = scale or status.scale
            if scale is None:
                return self._fail(BluelinkUnsupportedError(
                    f"Setpoint not sent: the temperature unit of {device.name} is unknown"))
            low, high = status.setpoint_limits(mode) or DEFAULT_LIMITS[scale.unit][::-1]
            if not low <= degrees <= high:
                raise ValueError(f"Setpoints must be from {low:g} to {high:g} {scale.unit}")
        key = ThermostatStatus.setpoint_key(mode)
        return self._set_device_attribute(device, key, scale.encode(degrees))

    def set_setpoints(self, device, scale: TemperatureScale, heat: float = None,
                      cool: float = None):
        """Set one or both setpoints, in the thermostat's own unit. The app
        always sends both, in one request like this."""
        setpoints = {"heat": heat, "cool": cool}
        return self._set_device_attributes(device, {
            ThermostatStatus.setpoint_key(mode): scale.encode(degrees)
            for mode, degrees in setpoints.items() if degrees is not None})

    def set_humidity(self, device, **setpoints: int):
        """Set the "humidify" or "dehumidify" setpoint, or both, in percent.

        From the app's code, which sends them as numbers in one request like this.
        It has never been tried on a real thermostat. It raises ValueError if one is
        outside the limits.
        """
        for kind, number in setpoints.items():
            low, high = HUMIDITY_LIMITS[kind]
            if not low <= number <= high:
                raise ValueError(f"The {kind} setpoint must be from {low} to {high}%")
        return self._set_device_attributes(device, {
            HUMIDITY_SETPOINT_KEYS[kind]: number for kind, number in setpoints.items()})

    def set_hold(self, device, active: bool):
        """Engage or release Permanent Hold.

        Confirmed live via isolated before/after setstateattr requests,
        with the device's last_seen advancing between each pair of
        polls: Status_04 0 -> 1 for Hold on, and 1 -> 0 for Hold off,
        each sent as the sole field in the request (no other fields
        needed alongside it).
        """
        return self._set_device_attribute(device, "Status_04", 1 if active else 0)

    def set_override(self, device, active: bool):
        """Cancel or engage Override.

        Confirmed live: a captured setstateattr request cancels Override
        by sending {"Status_05": "0"} alone, the same single-field
        pattern as set_hold's Status_04. Engaging it directly
        (active=True) is confirmed live too: on a Saturday evening,
        Status_06 became 22:10, the start of the next schedule period,
        and the override was still active 10 minutes later. An earlier
        attempt reported the current time in Status_06 instead, but was
        cancelled within seconds, so the reason isn't known.
        """
        return self._set_device_attribute(device, "Status_05", 1 if active else 0)

    def set_schedules(self, device, days: dict[int, DaySchedule]):
        """Replace the schedule of one or more days (1-7, Monday to Sunday).

        Format from a captured Monday-Friday edit in the app: one request
        with each day's whole PGM_0X string, and PGM_08 with a 1 for each
        day included. Single days and weekends are inferred to work the same
        way. The app also put a space after each time it had edited, which
        the thermostat's own copy never has, so none are sent here.
        """
        if not days or not set(days) <= set(range(1, 8)):
            raise ValueError(f"Expected days from 1 to 7, not {sorted(days)}")
        if not all(day.periods for day in days.values()):
            raise ValueError("Not a valid schedule")
        attributes = {f"PGM_0{number}": days[number].raw for number in sorted(days)}
        attributes["PGM_08"] = "".join("1" if n in days else "0" for n in range(1, 8))
        return self._set_device_attributes(device, attributes)

    def _set_device_attribute(self, device, key, value):
        """Like _set_device_attributes, for a single attribute."""
        return self._set_device_attributes(device, {key: value})

    def _set_device_attributes(self, device, attributes: dict):
        """POST state attribute changes and return the resulting
        ThermostatStatus, or None on request failure.

        Caveat confirmed live: the write response's own body can echo a
        field in a different/inconsistent encoding than a real GET poll
        -- e.g. a raw, non-doubled setpoint value (22 instead of the
        expected 44) that decodes to the wrong temperature if trusted
        at face value. Callers should treat a non-None return as "the
        request was accepted", not as a reliable status snapshot --
        only get_device_status() should be trusted for actual field
        values.
        """
        url = f"{BASE_URL}/manage/{quote(device.uuid, safe='')}/setstateattr/?wait=True"
        resp = self._authed_request(
            "post", url, session=self._write_session, timeout=self._write_timeout,
            json=attributes)
        if resp:
            try:
                return status_from_record(resp.json(), device.serial_number)
            except (ValueError, AttributeError) as e:
                return self._fail(BluelinkError(
                    f"Failed to decode response for setting {attributes} on {device.name}: {e}"))
        else:
            return None

    def _fail(self, error: BluelinkError):
        """Raise error, or log it and return None, depending on raise_errors."""
        if self._raise_errors:
            raise error
        logger.warning("%s", error)
        return None

    def _authed_request(self, method: str, url: str, **kwargs):
        """Like _request, but sends the auth token. If the token has expired,
        logs in again and retries once."""
        token = self._auth_token
        for attempt in range(2):
            if self._refused:
                return self._fail(BluelinkAuthError(
                    "Not logged in, as the username or password was refused"))
            headers = {
                "Authorization": f"Token {token}" if token else "",
                "Content-Type": "application/json",
            }
            try:
                return self._send(method, url, headers=headers, **kwargs)
            except BluelinkAuthError as e:
                if attempt:
                    return self._fail(e)
            except BluelinkError as e:
                return self._fail(e)

            with self._login_lock:
                # Another thread may have tried to log in while this one waited.
                if self._auth_token == token and not self._refused and not self.login():
                    return None
                token = self._auth_token

    def _request(self, method: str, url: str, **kwargs):
        """Perform an HTTP request using the client's session and central timeout.
        Returns the Response on success. On failure, raises or returns None
        depending on raise_errors.
        """
        try:
            return self._send(method, url, **kwargs)
        except BluelinkError as e:
            return self._fail(e)

    def _send(self, method: str, url: str, session=None, timeout=None, **kwargs):
        """Perform an HTTP request, raising a BluelinkError on failure."""
        what = without_ids(f"{method.upper()} {url}")
        try:
            func = getattr(session or self._session, method.lower())
            # The service isn't known to redirect. Following one could send the
            # password to another server, or without encryption.
            resp = func(url, timeout=timeout or self._timeout, allow_redirects=False, **kwargs)
            resp.raise_for_status()
            if resp.status_code >= 300:
                raise BluelinkError(f"Unexpected redirect {what} -> {resp.status_code}")
            return resp
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            message = f"HTTP error {what} -> {status}"
            # The login endpoint reports bad credentials as a 400.
            if status == 401 or (status == 400 and url.endswith("/login/")):
                raise BluelinkAuthError(message) from e
            if status == 429:
                retry_after = e.response.headers.get("Retry-After", "")
                seconds = int(retry_after) if re.fullmatch(r"[0-9]{1,9}", retry_after) else None
                raise BluelinkRateLimitError(message, seconds) from e
            if status is not None and status >= 500:
                raise BluelinkConnectionError(message) from e
            raise BluelinkRefusedError(message) from e
        except requests.RequestException as e:
            raise BluelinkConnectionError(
                f"Request failed {what} -> {without_ids(str(e))}") from e
