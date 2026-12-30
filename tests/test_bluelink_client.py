import requests
from unittest.mock import Mock
import pytest

from custom_components.bluelink_thermostat.BluelinkClient import (
    BASE_URL,
    CELSIUS,
    WRITE_TIMEOUT,
    BluelinkAuthError,
    BluelinkClient,
    BluelinkConnectionError,
    BluelinkError,
    BluelinkRateLimitError,
    BluelinkRefusedError,
    Device,
    TemperatureScale,
)

HALF_DEGREE_SERIAL = "BL04000001"


class DummyResponse:
    def __init__(self, json_data=None, status_code=200, json_error=None, headers=None):
        self.headers = headers or {}
        self._json = json_data
        self._json_error = json_error
        self.status_code = status_code

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            # attach response for HTTPError
            raise requests.HTTPError("HTTP error", response=self)


def make_device_payload(uuid="u1", name="thermo1", serial="s1", state_data=None):
    return {
        "uuid": uuid,
        "name": name,
        "serial_number": serial,
        "state_data": state_data or {},
    }


# ---------------------------------------------------------------------------
# get_auth_token / login
# ---------------------------------------------------------------------------

def test_get_auth_token_success():
    session = Mock()
    session.post.return_value = DummyResponse({"key": "tok123"}, status_code=200)

    client = BluelinkClient("u", "p", session=session)
    token = client.get_auth_token()

    assert token == "tok123"
    expected_url = f"{BASE_URL}/rest-auth/login/"
    session.post.assert_called_once()
    called_url = session.post.call_args[0][0]
    assert called_url == expected_url
    # ensure timeout and json payload passed
    assert "timeout" in session.post.call_args[1]
    assert session.post.call_args[1]["json"] == {"username": "u", "password": "p"}


def test_get_auth_token_request_exception():
    session = Mock()
    session.post.side_effect = requests.RequestException("conn error")

    client = BluelinkClient("u", "p", session=session)
    token = client.get_auth_token()

    assert token is None


def test_get_auth_token_handles_malformed_json_response():
    session = Mock()
    session.post.return_value = DummyResponse(json_error=ValueError("not json"))

    client = BluelinkClient("u", "p", session=session)
    token = client.get_auth_token()

    assert token is None


@pytest.mark.parametrize("reply", [{}, {"key": ""}, {"key": 5}, {"key": {"a": 1}}, [], "key", None])
def test_login_reply_without_a_token_is_an_error(reply):
    session = Mock()
    session.post.return_value = DummyResponse(reply)

    client = BluelinkClient("u", "p", session=session, raise_errors=True)
    with pytest.raises(BluelinkError):
        client.login()
    assert client.auth_token is None


def test_login_success_sets_auth_token():
    session = Mock()
    session.post.return_value = DummyResponse({"key": "tok123"}, status_code=200)

    client = BluelinkClient("u", "p", session=session)

    assert client.login() is True
    assert client.auth_token == "tok123"


def test_login_failure_leaves_auth_token_none():
    session = Mock()
    session.post.return_value = DummyResponse({}, status_code=401)

    client = BluelinkClient("u", "p", session=session)

    assert client.login() is False
    assert client.auth_token is None


# ---------------------------------------------------------------------------
# load_device_list
# ---------------------------------------------------------------------------

def test_load_device_list_parses_devices():
    device_payload = [
        make_device_payload("u1", "thermo1", "s1"),
        make_device_payload("u2", "thermo2", "s2"),
    ]
    session = Mock()
    session.get.return_value = DummyResponse(device_payload, status_code=200)

    client = BluelinkClient("u", "p", session=session)
    devices = client.load_device_list()

    assert isinstance(devices, list)
    assert len(devices) == 2
    assert isinstance(devices[0], Device)
    assert devices[0].uuid == "u1"
    assert devices[0].name == "thermo1"


def test_load_device_list_handles_request_failure():
    session = Mock()
    session.get.return_value = DummyResponse({"err": "fail"}, status_code=500)

    client = BluelinkClient("u", "p", session=session)
    devices = client.load_device_list()

    assert devices == []
    assert client.device_list == []


def test_load_device_list_handles_malformed_json():
    session = Mock()
    session.get.return_value = DummyResponse(json_error=ValueError("bad json"))

    client = BluelinkClient("u", "p", session=session)
    devices = client.load_device_list()

    assert devices == []


# ---------------------------------------------------------------------------
# get_device_status
# ---------------------------------------------------------------------------

def test_get_device_status_success():
    # Confirmed live: state_data never actually contains an 'online' key;
    # the real indicator is 'is_online' at the top level of the response.
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    session.get.return_value = DummyResponse(
        {"is_online": True, "state_data": {"Status_01": "7300"}}
    )

    client = BluelinkClient("u", "p", session=session)
    status = client.get_device_status(device)

    assert status is not None
    assert status.online == "True"
    assert round(status.temperature_c, 2) == 22.78
    called_url = session.get.call_args[0][0]
    assert called_url == f"{BASE_URL}/devices/u1/"


def test_get_device_status_returns_none_on_request_failure():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    session.get.return_value = DummyResponse({}, status_code=404)

    client = BluelinkClient("u", "p", session=session)
    status = client.get_device_status(device)

    assert status is None


def test_get_device_status_returns_none_on_malformed_json():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    session.get.return_value = DummyResponse(json_error=ValueError("bad json"))

    client = BluelinkClient("u", "p", session=session)
    status = client.get_device_status(device)

    assert status is None


# ---------------------------------------------------------------------------
# set_fan_mode
# ---------------------------------------------------------------------------

def test_set_fan_mode_posts_to_setstateattr_with_confirmed_value():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    session.post.return_value = DummyResponse(
        {"is_online": True, "state_data": {"User_Setting_03": "3"}}
    )

    client = BluelinkClient("u", "p", session=session)
    status = client.set_fan_mode(device, "circulate")

    assert status is not None
    assert status.fan_mode == "circulate"
    called_url = session.post.call_args[0][0]
    assert called_url == f"{BASE_URL}/manage/u1/setstateattr/?wait=True"
    assert session.post.call_args[1]["json"] == {"User_Setting_03": 3}


def test_set_fan_mode_rejects_unknown_mode():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    client = BluelinkClient("u", "p", session=session)

    with pytest.raises(ValueError):
        client.set_fan_mode(device, "turbo")
    session.post.assert_not_called()


def test_set_fan_mode_returns_none_on_request_failure():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    session.post.return_value = DummyResponse({}, status_code=500)

    client = BluelinkClient("u", "p", session=session)
    status = client.set_fan_mode(device, "on")

    assert status is None


def test_set_fan_mode_returns_none_on_malformed_json():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    session.post.return_value = DummyResponse(json_error=ValueError("bad json"))

    client = BluelinkClient("u", "p", session=session)
    status = client.set_fan_mode(device, "on")

    assert status is None


# ---------------------------------------------------------------------------
# set_system_mode
# ---------------------------------------------------------------------------

def test_set_system_mode_posts_to_setstateattr_with_confirmed_value():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    session.post.return_value = DummyResponse(
        {"is_online": True, "state_data": {"User_Setting_02": "1"}}
    )

    client = BluelinkClient("u", "p", session=session)
    status = client.set_system_mode(device, "heat")

    assert status is not None
    assert status.system_mode == "heat"
    called_url = session.post.call_args[0][0]
    assert called_url == f"{BASE_URL}/manage/u1/setstateattr/?wait=True"
    assert session.post.call_args[1]["json"] == {"User_Setting_02": 1}


def test_set_system_mode_rejects_unknown_mode():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    client = BluelinkClient("u", "p", session=session)

    with pytest.raises(ValueError):
        client.set_system_mode(device, "auto_heat")  # It chooses this itself
    session.post.assert_not_called()


def test_set_system_mode_returns_none_on_request_failure():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    session.post.return_value = DummyResponse({}, status_code=500)

    client = BluelinkClient("u", "p", session=session)
    status = client.set_system_mode(device, "off")

    assert status is None


def test_set_system_mode_returns_none_on_malformed_json():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1"))
    session.post.return_value = DummyResponse(json_error=ValueError("bad json"))

    client = BluelinkClient("u", "p", session=session)
    status = client.set_system_mode(device, "off")

    assert status is None


# ---------------------------------------------------------------------------
# set_setpoint
# ---------------------------------------------------------------------------

def test_set_setpoint_writes_heat_setpoint_when_mode_is_heat():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.get.return_value = DummyResponse(
        {"is_online": True, "state_data": {"User_Setting_02": "1", "Installer_Setting_09": "0"}}
    )
    session.post.return_value = DummyResponse(
        {"is_online": True, "state_data": {"User_Setting_04": "44", "Installer_Setting_09": "0"}}
    )

    client = BluelinkClient("u", "p", session=session)
    status = client.set_setpoint(device, 22)

    assert status is not None
    assert status.setpoint == 22.0
    called_url = session.post.call_args[0][0]
    assert called_url == f"{BASE_URL}/manage/u1/setstateattr/?wait=True"
    assert session.post.call_args[1]["json"] == {"User_Setting_04": "44"}


def test_set_setpoint_writes_cool_setpoint_when_mode_is_cool():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.get.return_value = DummyResponse(
        {"is_online": True, "state_data": {"User_Setting_02": "2", "Installer_Setting_09": "0"}}
    )
    session.post.return_value = DummyResponse(
        {"is_online": True, "state_data": {"User_Setting_02": "2", "User_Setting_05": "50"}}
    )

    client = BluelinkClient("u", "p", session=session)
    status = client.set_setpoint(device, 25)

    assert status is not None
    assert session.post.call_args[1]["json"] == {"User_Setting_05": "50"}


def test_set_setpoint_writes_nothing_when_status_fetch_fails():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.get.return_value = DummyResponse({}, status_code=500)

    client = BluelinkClient("u", "p", session=session)

    assert client.set_setpoint(device, 22) is None
    session.post.assert_not_called()


def test_set_setpoint_writes_nothing_when_unit_is_unknown():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.get.return_value = DummyResponse(
        {"is_online": True, "state_data": {"User_Setting_02": "1", "Installer_Setting_07": "2"}}
    )

    client = BluelinkClient("u", "p", session=session)

    assert client.set_setpoint(device, 22) is None
    session.post.assert_not_called()


@pytest.mark.parametrize("serial, unit, mode, degrees, sent", [
    ("BL03000001", "0", "1", 21, {"User_Setting_04": "21"}),
    ("BL03000001", "0", "2", 7, {"User_Setting_05": "07"}),
    ("BL03000001", "1", "1", 68, {"User_Setting_04": "68"}),
    (HALF_DEGREE_SERIAL, "1", "2", 78, {"User_Setting_05": "78"}),
])
def test_set_setpoint_in_whole_degrees(serial, unit, mode, degrees, sent):
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", serial))
    session.get.return_value = DummyResponse({"is_online": True, "state_data": {
        "User_Setting_02": mode, "Installer_Setting_09": unit}})
    session.post.return_value = DummyResponse({"is_online": True, "state_data": {}})

    BluelinkClient("u", "p", session=session).set_setpoint(device, degrees)

    assert session.post.call_args[1]["json"] == sent


def test_set_setpoint_with_known_mode_and_scale_skips_status_fetch():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.post.return_value = DummyResponse({"is_online": True, "state_data": {}})

    client = BluelinkClient("u", "p", session=session)
    client.set_setpoint(device, 24.5, mode="cool", scale=TemperatureScale(CELSIUS, 2))

    session.get.assert_not_called()
    assert session.post.call_args[1]["json"] == {"User_Setting_05": "49"}
    assert session.post.call_args[1]["timeout"] == WRITE_TIMEOUT


def test_set_setpoint_returns_none_on_request_failure():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.get.return_value = DummyResponse(
        {"is_online": True, "state_data": {"User_Setting_02": "1", "Installer_Setting_09": "0"}}
    )
    session.post.return_value = DummyResponse({}, status_code=500)

    client = BluelinkClient("u", "p", session=session)
    status = client.set_setpoint(device, 22)

    assert status is None


def test_set_setpoint_returns_none_on_malformed_json():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.get.return_value = DummyResponse(
        {"is_online": True, "state_data": {"User_Setting_02": "1", "Installer_Setting_09": "0"}}
    )
    session.post.return_value = DummyResponse(json_error=ValueError("bad json"))

    client = BluelinkClient("u", "p", session=session)
    status = client.set_setpoint(device, 22)

    assert status is None


# ---------------------------------------------------------------------------
# set_hold
# ---------------------------------------------------------------------------

def test_set_hold_posts_to_setstateattr_with_confirmed_value():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.post.return_value = DummyResponse(
        {"is_online": True, "state_data": {"Status_04": "1"}}
    )

    client = BluelinkClient("u", "p", session=session)
    status = client.set_hold(device, True)

    assert status is not None
    assert status.hold_active is True
    called_url = session.post.call_args[0][0]
    assert called_url == f"{BASE_URL}/manage/u1/setstateattr/?wait=True"
    assert session.post.call_args[1]["json"] == {"Status_04": 1}


def test_set_hold_false_sends_zero():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.post.return_value = DummyResponse(
        {"is_online": True, "state_data": {"Status_04": "0"}}
    )

    client = BluelinkClient("u", "p", session=session)
    status = client.set_hold(device, False)

    assert status is not None
    assert status.hold_active is False
    assert session.post.call_args[1]["json"] == {"Status_04": 0}


def test_set_hold_returns_none_on_request_failure():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.post.return_value = DummyResponse({}, status_code=500)

    client = BluelinkClient("u", "p", session=session)
    status = client.set_hold(device, True)

    assert status is None


def test_set_hold_returns_none_on_malformed_json():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.post.return_value = DummyResponse(json_error=ValueError("bad json"))

    client = BluelinkClient("u", "p", session=session)
    status = client.set_hold(device, True)

    assert status is None


# ---------------------------------------------------------------------------
# set_override
# ---------------------------------------------------------------------------

def test_set_override_cancels_with_confirmed_value():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.post.return_value = DummyResponse(
        {"is_online": True, "state_data": {"Status_05": "0"}}
    )

    client = BluelinkClient("u", "p", session=session)
    status = client.set_override(device, False)

    assert status is not None
    assert status.override_active is False
    called_url = session.post.call_args[0][0]
    assert called_url == f"{BASE_URL}/manage/u1/setstateattr/?wait=True"
    assert session.post.call_args[1]["json"] == {"Status_05": 0}


def test_set_override_true_sends_one():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.post.return_value = DummyResponse(
        {"is_online": True, "state_data": {"Status_05": "1"}}
    )

    client = BluelinkClient("u", "p", session=session)
    status = client.set_override(device, True)

    assert status is not None
    assert status.override_active is True
    assert session.post.call_args[1]["json"] == {"Status_05": 1}


def test_set_override_returns_none_on_request_failure():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.post.return_value = DummyResponse({}, status_code=500)

    client = BluelinkClient("u", "p", session=session)
    status = client.set_override(device, False)

    assert status is None


def test_set_override_returns_none_on_malformed_json():
    session = Mock()
    device = Device(make_device_payload("u1", "thermo1", HALF_DEGREE_SERIAL))
    session.post.return_value = DummyResponse(json_error=ValueError("bad json"))

    client = BluelinkClient("u", "p", session=session)
    status = client.set_override(device, False)

    assert status is None


# ---------------------------------------------------------------------------
# _request
# ---------------------------------------------------------------------------

def test_request_returns_response_on_success():
    session = Mock()
    session.get.return_value = DummyResponse({"ok": True}, status_code=200)

    client = BluelinkClient("u", "p", session=session, timeout=7)
    resp = client._request("get", "http://does.not/matter")

    assert resp is not None
    assert resp.json() == {"ok": True}
    assert session.get.call_args[1].get("timeout") == 7


def test_request_handles_http_error_and_timeout_passed():
    session = Mock()
    session.get.return_value = DummyResponse({"err": "fail"}, status_code=500)

    client = BluelinkClient("u", "p", session=session, timeout=7)
    resp = client._request("get", "http://does.not/matter")

    assert resp is None
    session.get.assert_called_once()
    # ensure timeout forwarded
    assert session.get.call_args[1].get("timeout") == 7


def test_request_handles_request_exception():
    session = Mock()
    session.get.side_effect = requests.ConnectionError("unreachable")

    client = BluelinkClient("u", "p", session=session)
    resp = client._request("get", "http://does.not/matter")

    assert resp is None


# ---------------------------------------------------------------------------
# default session / retry configuration
# ---------------------------------------------------------------------------

def test_default_session_retries_post_on_5xx():
    """Regression test: urllib3's default allowed_methods excludes POST, which
    previously meant a transient 5xx on login was never retried."""
    client = BluelinkClient("u", "p")

    adapter = client._session.get_adapter("https://example.com")

    assert "POST" in adapter.max_retries.allowed_methods
    assert adapter.max_retries.status_forcelist == [500, 502, 503, 504]


# ---------------------------------------------------------------------------
# raise_errors / re-login
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status_code, error", [
    (400, BluelinkAuthError),
    (401, BluelinkAuthError),
    (404, BluelinkRefusedError),
    (429, BluelinkRateLimitError),
    (503, BluelinkConnectionError),
])
def test_login_raises_typed_errors(status_code, error):
    session = Mock()
    session.post.return_value = DummyResponse({}, status_code=status_code)

    with pytest.raises(error) as caught:
        BluelinkClient("u", "p", session=session, raise_errors=True).login()
    assert type(caught.value) is error


def test_rate_limit_error_carries_retry_after():
    session = Mock()
    session.get.return_value = DummyResponse({}, 429, headers={"Retry-After": "42"})

    with pytest.raises(BluelinkRateLimitError) as caught:
        BluelinkClient("u", "p", session=session, raise_errors=True).load_device_list()
    assert caught.value.retry_after == 42


@pytest.mark.parametrize("header", ["", "soon", "-5", "3.5", "\u00b2", "9" * 5000])
def test_odd_retry_after_is_ignored(header):
    session = Mock()
    session.get.return_value = DummyResponse({}, 429, headers={"Retry-After": header})

    with pytest.raises(BluelinkRateLimitError) as caught:
        BluelinkClient("u", "p", session=session, raise_errors=True).load_device_list()
    assert caught.value.retry_after is None


def test_connection_failure_raises_instead_of_looking_like_no_devices():
    session = Mock()
    session.get.side_effect = requests.ConnectionError("unreachable")

    with pytest.raises(BluelinkConnectionError):
        BluelinkClient("u", "p", session=session, raise_errors=True).load_device_list()


def test_expired_token_logs_in_again_and_retries():
    session = Mock()
    session.post.side_effect = [DummyResponse({"key": "old"}), DummyResponse({"key": "new"})]
    session.get.side_effect = [DummyResponse({}, 401), DummyResponse([make_device_payload()])]

    client = BluelinkClient("u", "p", session=session, raise_errors=True)
    client.login()

    assert len(client.load_device_list()) == 1
    assert [c[1]["headers"]["Authorization"] for c in session.get.call_args_list] == [
        "Token old", "Token new"]


def test_repeated_401_raises_after_one_login():
    session = Mock()
    session.post.return_value = DummyResponse({"key": "tok"})
    session.get.return_value = DummyResponse({}, 401)

    client = BluelinkClient("u", "p", session=session, raise_errors=True)
    with pytest.raises(BluelinkAuthError):
        client.load_device_list()
    assert session.post.call_count == 1
    assert session.get.call_count == 2


def test_default_write_session_has_no_retries_and_shares_cookies():
    client = BluelinkClient("u", "p")

    assert client._write_session is not client._session
    assert client._write_session.cookies is client._session.cookies
    assert client._write_session.get_adapter("https://x").max_retries.total == 0
