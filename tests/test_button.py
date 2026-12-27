"""The button that cancels a hold, against the simulated thermostat."""

import pytest

from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as notifications,
)

from custom_components.bluelink_thermostat import writer
from tests.test_writes import attr, bodies, call, settle

BUTTON = "button.hallway_cancel_hold"


def available(hass):
    return hass.states.get(BUTTON).state != "unavailable"


async def press(hass):
    await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)


async def report(entry, sim, **state):
    sim.state.update(state)
    await entry.runtime_data.async_refresh()


async def test_only_available_during_a_hold(hass, entry, sim):
    assert not available(hass)
    await report(entry, sim, Status_05="1")  # An override isn't a hold
    assert not available(hass)
    await report(entry, sim, Status_04="1", Status_05="0")
    assert available(hass)
    sim.online = False
    await entry.runtime_data.async_refresh()
    assert not available(hass)


@pytest.mark.parametrize("dropped", [0, 1])
async def test_cancels_hold(hass, entry, sim, dropped):
    await report(entry, sim, Status_04="1")
    sim.plan = ["drop"] * dropped + ["apply"]
    await press(hass)
    # Shown straight away, and can't be pressed twice
    assert attr(hass, "preset_mode") == "schedule"
    assert not available(hass)
    await settle(hass, entry)
    assert bodies(sim) == [{"Status_04": 0}] * (dropped + 1)
    assert sim.state["Status_04"] == "0"
    assert attr(hass, "preset_mode") == "schedule"
    assert not available(hass)
    assert not notifications(hass)


async def test_cancels_hold_that_is_still_being_sent(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    await call(hass, "set_preset_mode", preset_mode="hold")
    assert available(hass)
    await press(hass)
    await settle(hass, entry)
    assert bodies(sim)[-1] == {"Status_04": 0}
    assert attr(hass, "preset_mode") == "schedule"


async def test_button_returns_if_cancelling_fails(hass, entry, sim, monkeypatch):
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 2)
    await report(entry, sim, Status_04="1")
    sim.plan = ["drop"]
    await press(hass)
    await settle(hass, entry)
    assert available(hass)
    assert attr(hass, "preset_mode") == "hold"
    assert len(notifications(hass)) == 1
