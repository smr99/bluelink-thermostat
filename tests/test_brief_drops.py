"""Staying available while the thermostat's connection drops for a moment.

Seen live: 107 of 111 offline periods lasted about 15 seconds.
"""

import asyncio
import logging

import pytest

from homeassistant.config_entries import SOURCE_USER
from homeassistant.exceptions import HomeAssistantError

from custom_components.bluelink_thermostat import const, coordinator
from custom_components.bluelink_thermostat.const import DOMAIN
from tests.conftest import SCALE
from tests.simulator import PASSWORD
from tests.test_integration import BACK, CLIMATE, GONE, OFFLINE, logged, online_id  # noqa: F401
from tests.test_writes import attr, bodies, call, settle

GRACE = 1.0


@pytest.fixture(autouse=True)
def grace(sim, monkeypatch):
    assert const.OFFLINE_GRACE == 60
    monkeypatch.setattr(coordinator, "OFFLINE_GRACE", GRACE)


async def poll(entry, sim, online):
    sim.online = online
    await entry.runtime_data.async_refresh()


def unavailable(hass):
    return {s.entity_id for s in hass.states.async_all() if s.state == "unavailable"}


async def test_short_drop_only_shows_on_the_connectivity_sensor(hass, entry, sim, logged):
    normally = unavailable(hass)
    for online, shown in ((False, "off"), (False, "off"), (True, "on")):
        await poll(entry, sim, online)
        assert hass.states.get(online_id(hass)).state == shown
        assert unavailable(hass) == normally
    assert logged() == []


async def test_long_outage(hass, entry, sim, logged):
    await poll(entry, sim, False)
    await asyncio.sleep(GRACE)
    await poll(entry, sim, False)
    assert hass.states.get(CLIMATE).state == "unavailable"
    await poll(entry, sim, False)
    assert hass.states.get(CLIMATE).state == "unavailable"  # Doesn't start again
    assert logged() == [OFFLINE]
    await poll(entry, sim, True)
    assert hass.states.get(CLIMATE).state == "heat"
    assert logged() == [OFFLINE, BACK]
    await poll(entry, sim, False)  # The next one gets its own time
    assert hass.states.get(CLIMATE).state == "heat"


async def test_each_drop_is_timed_separately(hass, entry, sim, logged):
    for _ in range(4):
        await poll(entry, sim, False)
        await asyncio.sleep(GRACE * 0.4)
        await poll(entry, sim, False)
        assert hass.states.get(CLIMATE).state == "heat"
        await poll(entry, sim, True)
    assert logged() == []


async def test_new_values_show_and_missing_ones_stay(hass, entry, sim):
    before = dict(sim.state)
    sim.state = {"Status_01": "7700", "User_Setting_02": None}  # 25 °C
    await poll(entry, sim, False)
    assert hass.states.get(CLIMATE).state == "heat"
    assert (attr(hass, "current_temperature"), attr(hass, "temperature")) == (25, 21)
    await asyncio.sleep(GRACE)
    await poll(entry, sim, False)
    assert hass.states.get(CLIMATE).state == "unavailable"
    sim.state = before
    await poll(entry, sim, True)
    assert attr(hass, "current_temperature") == 20


async def test_missing_values_are_not_kept_once_online(hass, entry, sim):
    await poll(entry, sim, False)
    del sim.state["Status_01"]
    await poll(entry, sim, True)
    assert attr(hass, "current_temperature") is None


async def test_unknown_online_status_counts_as_offline(hass, entry, sim):
    await poll(entry, sim, None)
    assert hass.states.get(online_id(hass)).state == "off"
    assert hass.states.get(CLIMATE).state == "heat"


async def test_action_during_a_drop_is_sent(hass, entry, sim):
    await poll(entry, sim, False)
    sim.plan = ["drop", "apply"]
    await call(hass, "set_temperature", temperature=22)
    assert bodies(sim)
    sim.online = True
    await settle(hass, entry)
    assert attr(hass, "temperature") == 22


async def test_action_refused_during_a_drop_fails(hass, entry, sim):
    await poll(entry, sim, False)
    sim.fail_writes = 404
    with pytest.raises(HomeAssistantError, match="refused"):
        await call(hass, "set_temperature", temperature=22)
    assert attr(hass, "temperature") == 21


@pytest.mark.parametrize("state", [None, {}])  # Everything, or nothing, is still reported
async def test_drop_while_a_change_is_pending(hass, entry, sim, logged, state):
    sim.plan = ["drop", "apply"]
    await call(hass, "set_temperature", temperature=22)
    everything = sim.state
    sim.online = False
    if state is not None:
        sim.state = state
    await asyncio.sleep(3 * SCALE)
    assert hass.states.get(online_id(hass)).state == "off"
    assert (hass.states.get(CLIMATE).state, attr(hass, "temperature")) == ("heat", 22)
    sim.online, sim.state = True, everything
    await settle(hass, entry)
    assert attr(hass, "temperature") == 22
    assert logged() == []


async def test_long_outage_while_a_change_is_pending(hass, entry, sim, logged):
    sim.plan = ["drop"]
    await call(hass, "set_temperature", temperature=22)
    sim.online = False
    await asyncio.sleep(GRACE + 6 * SCALE)
    assert hass.states.get(CLIMATE).state == "unavailable"
    assert logged() == [OFFLINE]


async def test_offline_at_startup_does_not_wait(hass, sim, logged):
    sim.online = False
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER},
        data={"username": "me@example.com", "password": PASSWORD})
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).state == "unavailable"
    await result["result"].runtime_data.async_refresh()
    assert hass.states.get(CLIMATE).state == "unavailable"
    assert logged() == [OFFLINE]


async def test_leaving_the_account_does_not_wait(hass, entry, sim, logged):
    everything = sim.devices
    await poll(entry, sim, False)
    sim.devices = list
    await poll(entry, sim, False)
    assert hass.states.get(CLIMATE).state == "unavailable"
    sim.devices = everything
    await poll(entry, sim, False)  # Back, but offline
    assert hass.states.get(CLIMATE).state == "unavailable"
    assert logged() == [GONE]


async def test_bluelink_outage_does_not_wait(hass, entry, sim):
    sim.fail_status = 503
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE).state == "unavailable"
