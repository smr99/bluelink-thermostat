from datetime import datetime
import logging
import re
import threading
from typing import NamedTuple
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


class BluelinkUnsupportedError(BluelinkError):
    """The request isn't safe for this thermostat's configuration."""


def to_datetime(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

def fahrenheitcents_to_celsius(fc):
    fc = float(fc)
    f = fc / 100.0
    c = (f - 32) * 5.0/9.0
    return c

def half_degrees_c_to_celsius(value):
    # User_Setting_04 (the setpoint) is confirmed via diffing to be the
    # setpoint in half-degree Celsius units: 21C -> 42, 22C -> 44, 24C -> 48.
    return float(value) / 2.0

def celsius_to_half_degrees(value):
    # Inverse of half_degrees_c_to_celsius, for writing User_Setting_04.
    # Every confirmed setpoint change so far has been a whole number of
    # degrees Celsius; half-degree (.5) values are accepted here (rounded
    # to the nearest half-degree step) but haven't been tested live.
    return round(float(value) * 2)

# User_Setting_03 (the fan mode) confirmed via live diffing + a captured
# setstateattr request: 0 -> Auto, 1 -> On, 3 -> Circulate. (2 is unused/
# unseen so far.) FAN_MODE_TO_VALUE is derived from this so the two can't
# drift out of sync.
FAN_MODE_BY_VALUE = {"0": "auto", "1": "on", "3": "circulate"}
FAN_MODE_TO_VALUE = {name: int(value) for value, name in FAN_MODE_BY_VALUE.items()}

def fan_mode_from_user_setting_03(value):
    return FAN_MODE_BY_VALUE.get(str(value), str(value))

# User_Setting_02 (heat/cool mode) confirmed via captured setstateattr
# requests + readback: 0 -> Off, 1 -> Heat, 2 -> Cool. Writes to this
# field only seem to land if sent right after the device's last check-in
# (stale last_seen -> rejected, state_version unchanged); unconfirmed
# values pass through raw rather than being guessed.
SYSTEM_MODE_BY_VALUE = {"0": "off", "1": "heat", "2": "cool"}
SYSTEM_MODE_TO_VALUE = {name: int(value) for value, name in SYSTEM_MODE_BY_VALUE.items()}

def system_mode_from_user_setting_02(value):
    return SYSTEM_MODE_BY_VALUE.get(str(value), str(value))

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
        self._data = json_obj or {}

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
            logger.exception(
                "Conversion failed for json key '%s' with value: %r", json_key, value
            )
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

    def __str__(self): return f"{self.name} ({self.serial_number})"

    @property
    def status(self):
        # Confirmed live: state_data never actually contains an 'online'
        # key; the real indicator is 'is_online' at the top level of the
        # device record, so it has to be carried in explicitly here.
        state = dict(self._data.get('state_data', {}))
        state['is_online'] = self._data.get('is_online')
        state['device_last_seen'] = self._data.get('last_seen')
        return ThermostatStatus(state)

SCHEDULE_PERIODS = ("morning", "day", "evening", "night")


class SchedulePeriod(NamedTuple):
    time: str  # "HH:MM", by the thermostat's own clock
    heat_c: float
    cool_c: float


class DaySchedule:
    """Decodes a single PGM_0X schedule string.

    Each PGM_0X is 56 digits: eight 7-digit groups, each HHMM followed by a
    temperature in Celsius x 20 ("0700400" is 07:00, 20.0C). The first four
    groups are the morning, day, evening and night heat settings, and the last
    four are the cool settings, repeating the same times.

    Confirmed against every string captured so far, and against the setpoints
    the thermostat used while following the schedule in the day (cool), evening
    and night periods. Only seen on a thermostat set to Celsius.
    """

    def __init__(self, raw: str):
        self._raw = raw or ""

    @property
    def raw(self):
        return self._raw

    @property
    def periods(self) -> dict[str, SchedulePeriod]:
        """The day's periods by name, or {} if the string isn't understood."""
        if not re.fullmatch(r"[0-9]{56}", self._raw):
            return {}
        groups = [(self._raw[i:i + 4], int(self._raw[i + 4:i + 7]) / 20.0)
                  for i in range(0, 56, 7)]
        periods = {}
        for name, (time, heat), (cool_time, cool) in zip(SCHEDULE_PERIODS, groups[:4], groups[4:]):
            if time != cool_time or time[:2] > "23" or time[2:] > "59":
                return {}
            periods[name] = SchedulePeriod(f"{time[:2]}:{time[2:]}", heat, cool)
        return periods

    @classmethod
    def from_periods(cls, periods: dict[str, SchedulePeriod]) -> "DaySchedule":
        """Encode a day. Raises ValueError if the result wouldn't decode back
        to the same periods."""
        if set(periods) != set(SCHEDULE_PERIODS):
            raise ValueError(f"A day needs exactly these periods: {SCHEDULE_PERIODS}")
        ordered = [periods[name] for name in SCHEDULE_PERIODS]
        day = cls("".join(
            f"{period.time.replace(':', '')}{round(celsius * 20):03}"
            for temperatures in ([p.heat_c for p in ordered], [p.cool_c for p in ordered])
            for period, celsius in zip(ordered, temperatures)
        ))
        if day.periods != periods:
            raise ValueError(f"Can't encode schedule: {periods}")
        return day


class ThermostatStatus(JsonWrapper):
    def __init__(self, status_info):
        super().__init__(status_info, {
            'online': ('is_online', str, 'False'),
            'temperature_c': ('Status_01', fahrenheitcents_to_celsius, 0.0),
            # setpoint_c is overridden below as a mode-aware @property;
            # this entry only exists so 'setpoint_c' still shows up in
            # field_names -- its json_key/converter here are never
            # actually invoked.
            'setpoint_c': ('User_Setting_04', half_degrees_c_to_celsius, 0.0),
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
        # Defaults to the heat setpoint when mode is off/unknown.
        return 'User_Setting_05' if mode == 'cool' else 'User_Setting_04'

    def setpoint_for_mode(self, mode, default=0.0):
        """Return the stored setpoint for a system mode, in Celsius."""
        return self._safe_get_key(self.setpoint_key(mode), half_degrees_c_to_celsius, default)

    @property
    def setpoint_c(self):
        return self.setpoint_for_mode(self.system_mode)

    @property
    def activity(self):
        """What the equipment is doing: "heating", "cooling", "fan" or "idle".

        None if unknown. Status_07 is a row of flags. Seen live: the third is 1
        while heating and the fifth while the fan runs. The first was 1 while
        cooling, and all were 0 when idle, on another thermostat
        (jahdaic/Braeburn-BlueLink-HA). That would make the first the
        compressor, so it is taken to mean heating in heat mode, as on a heat
        pump. The other flags are unknown.
        """
        flags = str(self._data.get('Status_07', ''))
        if len(flags) != 9 or set(flags) - {'0', '1'}:
            return None
        compressor, _, heat, _, fan = (flag == '1' for flag in flags[:5])
        if heat or (compressor and self.system_mode == 'heat'):
            return 'heating'
        if compressor:
            return 'cooling'
        if '1' in flags[1:4] + flags[5:]:
            return None  # Something unknown is running, so don't guess
        return 'fan' if fan else 'idle'

    @property
    def is_celsius(self):
        """True/False for the thermostat's display unit, None if unknown.

        Installer_Setting_07 is 2 for Celsius and 3 for Fahrenheit
        (ohnx/homebridge-bluelink-smart-connect; 2 also seen live). Setpoints
        are in the display unit, and only the Celsius scaling is confirmed.
        """
        return {'2': True, '3': False}.get(str(self._data.get('Installer_Setting_07')))

    @property
    def setpoint_limits_c(self):
        """(min, max) allowed setpoint in Celsius, or None if unknown.

        Installer_Setting_11 "3207" reads as max 32, min 7. This is an
        inference: 33C was never accepted live.
        """
        value = str(self._data.get('Installer_Setting_11', ''))
        if not self.is_celsius or len(value) != 4 or not value.isdigit():
            return None
        high, low = float(value[:2]), float(value[2:])
        return (low, high) if low < high else None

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
        return {i: DaySchedule(self._data.get(f"PGM_0{i}", "")) for i in range(1, 8)}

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
        self._auth_token = self.get_auth_token()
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
        if not token:
            return self._fail(BluelinkError("Login response had no token"))
        return token

    def load_device_list(self):
        '''Get list of devices.'''
        url = f'{BASE_URL}/devices/'
        resp = self._authed_request("get", url)
        if resp:
            try:
                data = resp.json() or []
                if not isinstance(data, list):
                    raise ValueError("expected a list")
                self._devices = [Device(d) for d in data]
            except ValueError as e:
                self._devices = self._fail(
                    BluelinkError(f"Failed to decode device list JSON: {e}")) or []
        else:
            self._devices = []
        return self._devices

    def get_device_status(self, device):
        url = f'{BASE_URL}/devices/{device.uuid}/'
        resp = self._authed_request("get", url)
        if resp:
            try:
                return self._status_from_response(resp.json())
            except (ValueError, AttributeError) as e:
                return self._fail(
                    BluelinkError(f"Failed to decode device status for {device}: {e}"))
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
        """Set the heat/cool mode to 'off', 'heat', or 'cool'.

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

    def set_setpoint(self, device, celsius: float, mode: str = None):
        """Set the setpoint, in Celsius.

        Confirmed live via several captured setstateattr requests +
        readback that this writes User_Setting_04 as whole degrees C x 2
        (e.g. 21C -> 42, 22C -> 44, 24C -> 48). Confirmed independently
        (ohnx/homebridge-bluelink-smart-connect) that User_Setting_04/05
        are mode-specific -- only the one matching the current
        system_mode is actually live. Pass mode if it's
        already known. Otherwise this method fetches the current status
        first to determine which field to write, and writes nothing if
        that fetch fails or the thermostat is set to Fahrenheit (whose
        setpoint scaling is unconfirmed).

        Setting this also appeared to engage Status_05 ("Override") as a
        side effect when done outside the dedicated Hold menu -- that's
        the real app's behavior, not something this method does
        explicitly.
        """
        if mode is None:
            status = self.get_device_status(device)
            if status is None:
                logger.warning("Setpoint not sent: couldn't read the system mode of %s", device)
                return None
            if status.is_celsius is False:
                return self._fail(BluelinkUnsupportedError(
                    f"Setpoint not sent: {device} is set to Fahrenheit"))
            mode = status.system_mode
        key = ThermostatStatus.setpoint_key(mode)
        return self._set_device_attribute(device, key, celsius_to_half_degrees(celsius))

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
        expected 44) that decodes to the wrong Celsius value if trusted
        at face value. Callers should treat a non-None return as "the
        request was accepted", not as a reliable status snapshot --
        only get_device_status() should be trusted for actual field
        values.
        """
        url = f'{BASE_URL}/manage/{device.uuid}/setstateattr/?wait=True'
        resp = self._authed_request(
            "post", url, session=self._write_session, timeout=self._write_timeout,
            json=attributes)
        if resp:
            try:
                return self._status_from_response(resp.json())
            except (ValueError, AttributeError) as e:
                return self._fail(BluelinkError(
                    f"Failed to decode response for setting {attributes} on {device}: {e}"))
        else:
            return None

    def _status_from_response(self, data: dict) -> ThermostatStatus:
        # Confirmed live: state_data never actually contains an 'online'
        # key; the real indicator is 'is_online' at the top level of the
        # response, so it has to be carried in explicitly here.
        state = dict(data.get('state_data', {}))
        state['is_online'] = data.get('is_online')
        # Likewise top-level: when the thermostat last checked in.
        state['device_last_seen'] = data.get('last_seen')
        return ThermostatStatus(state)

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
                # Another thread may have logged in while this one waited.
                if self._auth_token == token and not self.login():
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
        what = f"{method.upper()} {url}"
        try:
            func = getattr(session or self._session, method.lower())
            resp = func(url, timeout=timeout or self._timeout, **kwargs)
            resp.raise_for_status()
            return resp
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            message = f"HTTP error {what} -> {status}"
            # The login endpoint reports bad credentials as a 400.
            if status == 401 or (status == 400 and url.endswith("/login/")):
                raise BluelinkAuthError(message) from e
            if status == 429:
                retry_after = e.response.headers.get("Retry-After", "")
                raise BluelinkRateLimitError(
                    message, int(retry_after) if retry_after.isdigit() else None) from e
            if status is not None and status >= 500:
                raise BluelinkConnectionError(message) from e
            raise BluelinkError(message) from e
        except requests.RequestException as e:
            raise BluelinkConnectionError(f"Request failed {what} -> {e}") from e
