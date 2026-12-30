"""Cancelling a hold with the Schedule preset, against the simulated thermostat."""

import pytest

from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as notifications,
)
from homeassistant.helpers import entity_registry

from custom_components.bluelink_thermostat import writer
from custom_components.bluelink_thermostat.const import DOMAIN
from tests.simulator import UUID
from tests.test_writes import attr, bodies, call, settle


async def cancel(hass):
    await call(hass, "set_preset_mode", preset_mode="schedule")


async def report(entry, sim, **state):
    sim.state.update(state)
    await entry.runtime_data.async_refresh()


@pytest.mark.parametrize("dropped", [0, 1])
async def test_cancels_hold(hass, entry, sim, dropped):
    await report(entry, sim, Status_04="1")
    sim.plan = ["drop"] * dropped + ["apply"]
    await cancel(hass)
    # Shown straight away
    assert attr(hass, "preset_mode") == "schedule"
    await settle(hass, entry)
    assert bodies(sim) == [{"Status_04": 0}] * (dropped + 1)
    assert sim.state["Status_04"] == "0"
    assert attr(hass, "preset_mode") == "schedule"
    assert not notifications(hass)


async def test_cancels_hold_that_is_still_being_sent(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    await call(hass, "set_preset_mode", preset_mode="hold")
    await cancel(hass)
    await settle(hass, entry)
    assert bodies(sim)[-1] == {"Status_04": 0}
    assert attr(hass, "preset_mode") == "schedule"


async def test_hold_returns_if_cancelling_fails(hass, entry, sim, monkeypatch):
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 2)
    await report(entry, sim, Status_04="1")
    sim.plan = ["drop"]
    await cancel(hass)
    await settle(hass, entry)
    assert attr(hass, "preset_mode") == "hold"
    assert len(notifications(hass)) == 1


async def test_old_button_is_removed(hass, entry):
    # Versions before 0.17.0 had a button for this, which existing setups still have.
    registry = entity_registry.async_get(hass)
    others = set(registry.entities)
    registry.async_get_or_create("button", DOMAIN, f"{UUID}_cancel_hold", config_entry=entry)
    unrelated = registry.async_get_or_create("button", "other", "1").entity_id
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert set(registry.entities) == others | {unrelated}
