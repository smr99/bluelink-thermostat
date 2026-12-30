"""Humidity setpoints, against the simulator. None has been tried live."""

import pytest

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as notifications,
)
from homeassistant.exceptions import ServiceNotSupported, ServiceValidationError

from custom_components.bluelink_thermostat import writer
from custom_components.bluelink_thermostat.BluelinkClient import (
    BluelinkClient,
    ThermostatStatus,
)
from tests.conftest import SCALE
from tests.simulator import AUTO, HEAT_PUMP, HUMIDITY, PASSWORD
from tests.test_modes import report
from tests.test_writes import CLIMATE, attr, bodies, call, settle

HUMIDIFY, DEHUMIDIFY = "User_Setting_06", "User_Setting_08"
MODES = {"off": "0", "heat": "1", "cool": "2", "emergency_heat": "3", "auto_heat": "4", "auto_cool": "5"}


def supported(hass):
    return bool(attr(hass, "supported_features") & ClimateEntityFeature.TARGET_HUMIDITY)


def target(hass):
    """The climate entity's humidity setpoint, with the lowest and highest it can be."""
    return tuple(attr(hass, name) for name in ("humidity", "min_humidity", "max_humidity"))


# What is reported

@pytest.mark.parametrize("option, controls", [
    ("00", ()), ("10", ("humidify",)), ("01", ("dehumidify",)),
    ("11", ("humidify", "dehumidify")), ("32", ("humidify", "dehumidify")),
    (None, ()), ("", ()), ("1", ()), ("111", ()), (11, ("humidify", "dehumidify")), ("on", ()),
])
def test_which_setpoints_are_in_use(option, controls):
    raw = {"Installer_Setting_10": option, "Status_03": "45"}
    assert ThermostatStatus(raw).humidity_controls == controls
    # The app doesn't offer them without a humidity sensor.
    assert ThermostatStatus({**raw, "Status_03": "200"}).humidity_controls == ()


@pytest.mark.parametrize("raw, percent", [
    ("35", 35), (35, 35), ("0", 0), ("200", None), ("-1", None), ("", None), ("x", None), (None, None)])
def test_setpoints(raw, percent):
    status = ThermostatStatus({HUMIDIFY: raw, DEHUMIDIFY: "60"})
    assert status.humidity_setpoint("humidify") == percent
    assert status.humidity_setpoint("dehumidify") == 60


# Which thermostats have a setpoint

async def test_no_humidity(hass, entry, sim):
    assert not supported(hass)
    assert not [name for name in hass.states.get(CLIMATE).attributes if "humidity" in name]
    with pytest.raises(ServiceNotSupported):
        await call(hass, "set_humidity", humidity=40)
    assert not bodies(sim)


async def test_only_a_humidity_sensor(hass, entry, sim):
    await report(hass, entry, sim, Status_03="45")
    assert attr(hass, "current_humidity") == 45
    assert not supported(hass)


@pytest.mark.parametrize("mode", MODES.values(), ids=MODES)
@pytest.mark.parametrize("option, shown, key", [
    ("10", (35, 10, 50), HUMIDIFY), ("01", (50, 40, 80), DEHUMIDIFY)])
async def test_one_setpoint_in_every_mode(hass, entry, sim, option, shown, key, mode):
    await report(hass, entry, sim, HUMIDITY, AUTO, HEAT_PUMP,
                 Installer_Setting_10=option, User_Setting_02=mode, User_Setting_08="50")
    assert supported(hass)
    assert attr(hass, "current_humidity") == 38
    assert target(hass) == shown
    await call(hass, "set_humidity", humidity=44)
    assert target(hass) == (44, *shown[1:])  # Before it is confirmed
    await settle(hass, entry)
    # The other one stays, although it is less than 10% away, because it isn't in use.
    assert bodies(sim) == [{key: 44}]
    assert target(hass) == (44, *shown[1:])
    assert not notifications(hass)


# Both setpoints

@pytest.mark.parametrize("mode, shown", [
    ("heat", (35, 10, 50)), ("emergency_heat", (35, 10, 50)), ("auto_heat", (35, 10, 50)),
    ("cool", (60, 40, 80)), ("auto_cool", (60, 40, 80)), ("off", (None, 10, 80))])
async def test_the_mode_decides_between_both(hass, entry, sim, mode, shown):
    # 23 °C, so that auto stays as it is.
    await report(hass, entry, sim, HUMIDITY, AUTO, HEAT_PUMP,
                 User_Setting_02=MODES[mode], Status_01="7340")
    assert supported(hass)
    assert target(hass) == shown


async def test_changing_the_mode_changes_the_setpoint_at_once(hass, entry, sim):
    await report(hass, entry, sim, HUMIDITY, AUTO)
    sim.plan = ["drop", "apply"]
    for mode, humidity in (("cool", 60), ("heat_cool", 35), ("off", None), ("heat", 35)):
        await call(hass, "set_hvac_mode", hvac_mode=mode)
        assert attr(hass, "humidity") == humidity


async def test_neither_can_be_set_when_off(hass, entry, sim):
    await report(hass, entry, sim, HUMIDITY, User_Setting_02="0")
    with pytest.raises(ServiceValidationError) as error:
        await call(hass, "set_humidity", humidity=45)
    assert error.value.translation_key == "no_humidity_when_off"
    assert "Choose heat or cool" in str(error.value)
    assert not bodies(sim)


@pytest.mark.parametrize("mode, humidity, sent", [
    ("heat", 40, {HUMIDIFY: 40}), ("heat", 50, {HUMIDIFY: 50}),
    ("heat", 10, {HUMIDIFY: 10}), ("cool", 80, {DEHUMIDIFY: 80}),
    ("cool", 45, {DEHUMIDIFY: 45}),  # Exactly 10% above the other
    ("cool", 44, {DEHUMIDIFY: 44, HUMIDIFY: 34}),
    ("cool", 40, {DEHUMIDIFY: 40, HUMIDIFY: 30}),
])
async def test_the_other_setpoint_moves_if_too_close(hass, entry, sim, mode, humidity, sent):
    await report(hass, entry, sim, HUMIDITY, User_Setting_02=MODES[mode])
    await call(hass, "set_humidity", humidity=humidity)
    await settle(hass, entry)
    assert bodies(sim) == [sent]
    assert attr(hass, "humidity") == humidity
    assert not notifications(hass)


async def test_dehumidify_moves_out_of_the_way_too(hass, entry, sim):
    await report(hass, entry, sim, HUMIDITY, User_Setting_08="50")
    await call(hass, "set_humidity", humidity=40)  # Exactly 10% below the other
    await settle(hass, entry)
    await call(hass, "set_humidity", humidity=41)
    await settle(hass, entry)
    assert bodies(sim) == [{HUMIDIFY: 40}, {HUMIDIFY: 41, DEHUMIDIFY: 51}]


async def test_other_setpoint_unknown(hass, entry, sim):
    await report(hass, entry, sim, HUMIDITY, User_Setting_08="")
    await call(hass, "set_humidity", humidity=50)
    await settle(hass, entry)
    assert bodies(sim) == [{HUMIDIFY: 50}]


@pytest.mark.parametrize("plan", [["drop", "apply"], ["apply", "drop", "apply"]])
async def test_second_change_keeps_what_the_first_one_moved(hass, entry, sim, plan):
    await report(hass, entry, sim, HUMIDITY, User_Setting_08="50")
    sim.plan = plan
    await call(hass, "set_humidity", humidity=45)
    await call(hass, "set_humidity", humidity=43)
    assert attr(hass, "humidity") == 43
    await settle(hass, entry)
    # The first moved the other to 55. Seeing only that doesn't confirm the second.
    first, *more = bodies(sim)
    assert first == {HUMIDIFY: 45, DEHUMIDIFY: 55}
    assert more == [{HUMIDIFY: 43, DEHUMIDIFY: 55}] * (len(plan) - 1)
    assert (sim.state[HUMIDIFY], sim.state[DEHUMIDIFY]) == ("43", "55")


# Limits, resending and giving up

@pytest.mark.parametrize("mode, humidity", [("heat", 9), ("heat", 51), ("cool", 39), ("cool", 81)])
async def test_out_of_range(hass, entry, sim, mode, humidity):
    await report(hass, entry, sim, HUMIDITY, User_Setting_02=MODES[mode])
    with pytest.raises(ServiceValidationError) as error:
        await call(hass, "set_humidity", humidity=humidity)
    assert error.value.translation_key == "humidity_out_of_range"
    assert not bodies(sim)


@pytest.mark.parametrize("setpoints, sent", [
    ({"humidify": 10}, True), ({"humidify": 50, "dehumidify": 80}, True),
    ({"humidify": 9}, False), ({"humidify": 51}, False), ({"dehumidify": 39}, False),
    ({"humidify": 40, "dehumidify": 81}, False), ({"humidify": float("nan")}, False)])
def test_client_checks_the_limits(sim, setpoints, sent):
    client = BluelinkClient("me", PASSWORD, raise_errors=True)
    [device] = client.load_device_list()
    if sent:
        client.set_humidity(device, **setpoints)
    else:
        with pytest.raises(ValueError):
            client.set_humidity(device, **setpoints)
    client.close()
    assert len(sim.writes) == sent


async def test_humidity_is_resent_until_it_applies(hass, entry, sim):
    await report(hass, entry, sim, HUMIDITY)
    sim.plan = ["drop", "drop", "apply"]
    await call(hass, "set_humidity", humidity=40)
    assert attr(hass, "humidity") == 40
    await settle(hass, entry)
    assert bodies(sim) == [{HUMIDIFY: 40}] * 3
    assert attr(hass, "humidity") == 40


async def test_humidity_that_never_applies(hass, entry, sim, monkeypatch):
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 25 * SCALE)
    await report(hass, entry, sim, HUMIDITY, User_Setting_08="50")
    sim.plan = ["drop"]
    await call(hass, "set_humidity", humidity=45)
    await settle(hass, entry)
    assert attr(hass, "humidity") == 35
    (notification,) = notifications(hass).values()
    assert "humidify setpoint to 45% and dehumidify setpoint to 55%" in notification["message"]


async def test_sensor_lost_during_a_change(hass, entry, sim):
    await report(hass, entry, sim, HUMIDITY)
    sim.plan = ["drop", "apply"]
    await call(hass, "set_humidity", humidity=40)
    await report(hass, entry, sim, Status_03="200")
    assert not supported(hass)
    assert "current_humidity" not in hass.states.get(CLIMATE).attributes
    with pytest.raises(ServiceNotSupported):
        await call(hass, "set_humidity", humidity=45)
    await settle(hass, entry)
    assert sim.state[HUMIDIFY] == "40"
    assert not notifications(hass)


async def test_changed_together_with_the_temperature(hass, entry, sim):
    await report(hass, entry, sim, HUMIDITY)
    await call(hass, "set_temperature", temperature=20)
    await call(hass, "set_humidity", humidity=40)
    await settle(hass, entry)
    assert bodies(sim) == [{"User_Setting_04": "40"}, {HUMIDIFY: 40}]
    assert (attr(hass, "temperature"), attr(hass, "humidity")) == (20, 40)
