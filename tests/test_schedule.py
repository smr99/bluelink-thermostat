"""Schedule edits, against the simulated thermostat."""

import asyncio
import json
from pathlib import Path
import re
import time

import pytest
import voluptuous as vol
import yaml

from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as notifications,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.bluelink_thermostat import schedule, writer
from custom_components.bluelink_thermostat.BluelinkClient import (
    CELSIUS,
    DaySchedule,
    TemperatureScale,
)
from custom_components.bluelink_thermostat.schedule import (
    async_request_schedule,
    current_schedule,
)
from tests.conftest import SCALE
from tests.simulator import UUID
from tests.test_writes import bodies, settle

ORIGINAL = "07004000800400180040022003000700500080046018005002200560"
MORNING_0710 = "07104000800400180040022003000710500080046018005002200560"
WEEKDAYS = range(1, 6)
HALF_C = TemperatureScale(CELSIUS, 2)
HOLD = 20  # Shorter than the real one, to save time


@pytest.fixture(autouse=True)
async def reports(sim, monkeypatch):
    """The thermostat reports its settings every 8 seconds."""
    monkeypatch.setattr(writer, "HOLD_FOR", HOLD * SCALE)
    monkeypatch.setattr(writer, "HOLD_POLL_INTERVAL", 3 * SCALE)
    monkeypatch.setattr(writer, "HOLD_GIVE_UP_AFTER", 150 * SCALE)

    async def run():
        while True:
            await asyncio.sleep(8 * SCALE)
            sim.report()

    task = asyncio.create_task(run())
    yield task
    task.cancel()


async def request(entry, days, period, **change):
    """Change one period on some days, as the action does. Returns how long that took."""
    start = time.monotonic()
    coordinator = entry.runtime_data
    current = current_schedule(coordinator, UUID)
    await async_request_schedule(coordinator, UUID, {
        n: current[n] | {period: current[n][period]._replace(**change)} for n in days})
    return (time.monotonic() - start) / SCALE


async def test_weekday_edit_matches_the_app(hass, entry, sim):
    # As captured from the app, less the spaces it put after edited times.
    await request(entry, WEEKDAYS, "morning", time="07:10")
    assert current_schedule(entry.runtime_data, UUID)[1]["morning"].time == "07:10"
    await settle(hass, entry)
    assert bodies(sim) == [{f"PGM_0{n}": MORNING_0710 for n in WEEKDAYS} | {"PGM_08": "1111100"}]
    assert [sim.state[f"PGM_0{n}"] for n in range(1, 8)] == [MORNING_0710] * 5 + [ORIGINAL] * 2
    assert not notifications(hass)


async def test_weekday_setpoint_edit_matches_the_app(hass, entry, sim):
    # Exactly as captured from the app, which put no spaces in this one.
    before = "07104000800400180040022003400710500080046018005002200560"
    after = "07104000800380180040022003400710500080046018005002200560"
    sim.state.update({f"PGM_0{n}": before for n in WEEKDAYS})
    await entry.runtime_data.async_refresh()
    await request(entry, WEEKDAYS, "day", heat=19.0)
    await settle(hass, entry)
    assert bodies(sim) == [{f"PGM_0{n}": after for n in WEEKDAYS} | {"PGM_08": "1111100"}]


async def test_weekend_edit_with_cool_below_heat_matches_the_app(hass, entry, sim):
    before = "07004000800400180040022103200700500080046018005002210560"
    after = "07004000800400180040022103200700500080046018003802210560"
    sim.state.update({f"PGM_0{n}": before for n in (6, 7)})
    await entry.runtime_data.async_refresh()
    await request(entry, [6, 7], "evening", cool=19.0)
    await settle(hass, entry)
    assert bodies(sim) == [{"PGM_06": after, "PGM_07": after, "PGM_08": "0000011"}]


async def test_only_days_that_differ_are_sent(hass, entry, sim):
    await request(entry, [3], "morning", time="07:10")
    await settle(hass, entry)
    await request(entry, [3, 7], "morning", time="07:10")
    await settle(hass, entry)
    assert bodies(sim) == [
        {"PGM_03": MORNING_0710, "PGM_08": "0010000"},
        {"PGM_07": MORNING_0710, "PGM_08": "0000001"},
    ]
    await request(entry, [3, 7], "morning", time="07:10")
    assert await settle(hass, entry) < 1
    assert len(sim.writes) == 2


async def test_second_edit_keeps_the_pending_one(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    await request(entry, [1, 2], "morning", time="07:10")
    await asyncio.sleep(SCALE)
    await request(entry, [2, 3], "evening", heat=21.0)
    await settle(hass, entry)
    days = current_schedule(entry.runtime_data, UUID)
    assert [(days[n]["morning"].time, days[n]["evening"].heat) for n in (1, 2, 3)] == [
        ("07:10", 20.0), ("07:10", 21.0), ("07:00", 21.0)]
    assert not notifications(hass)


async def test_replaced_edit_landing_late_is_not_a_conflict(hass, entry, sim):
    sim.plan = [8, "drop", "apply"]
    await request(entry, [1], "morning", time="07:10")
    await asyncio.sleep(SCALE)
    await request(entry, [1], "morning", time="07:20")
    await settle(hass, entry)
    assert DaySchedule(sim.state["PGM_01"], HALF_C).periods["morning"].time == "07:20"
    assert not notifications(hass)


async def test_partly_applied_edit_is_resent(hass, entry, sim):
    # Seen live: after a Mon-Fri edit in the app, only Wed-Fri had changed.
    sim.plan = ["drop", "apply"]
    await request(entry, WEEKDAYS, "morning", time="07:10")
    await asyncio.sleep(3 * SCALE)
    sim.apply({f"PGM_0{n}": MORNING_0710 for n in (3, 4, 5)} | {"PGM_08": "0011100"})
    await settle(hass, entry)
    assert len(sim.writes) == 2
    assert [sim.state[f"PGM_0{n}"] for n in WEEKDAYS] == [MORNING_0710] * 5
    assert not notifications(hass)


async def test_change_made_elsewhere_is_not_overwritten(hass, entry, sim):
    sim.plan = ["drop"]
    elsewhere = ORIGINAL.replace("0700", "0650")
    await request(entry, [1, 2], "morning", time="07:10")
    await asyncio.sleep(SCALE)
    sim.apply({"PGM_02": elsewhere, "PGM_08": "0100000"})
    assert await settle(hass, entry) < 10
    await asyncio.sleep(15 * SCALE)
    assert len(sim.writes) == 1
    assert sim.state["PGM_02"] == elsewhere
    [note] = notifications(hass).values()
    assert "schedule for Mon, Tue, because it was changed elsewhere" in note["message"]


async def test_edit_fails_if_home_assistant_was_behind(hass, entry, sim):
    # Changed elsewhere just before, which the first check finds out.
    sim.plan = ["drop"]
    elsewhere = ORIGINAL.replace("0700", "0650")
    sim.apply({"PGM_02": elsewhere, "PGM_08": "0100000"})
    with pytest.raises(HomeAssistantError) as error:
        await request(entry, [1, 2], "morning", time="07:10")
    assert str(error.value) == (
        "The setting was changed elsewhere meanwhile, so Home Assistant stopped this change "
        "to Hallway: schedule for Mon, Tue. Check it and try again")
    assert current_schedule(entry.runtime_data, UUID)[2]["morning"].time == "06:50"
    await asyncio.sleep(15 * SCALE)
    assert len(sim.writes) == 1
    assert not notifications(hass)


async def test_refused_edit_leaves_the_earlier_one(hass, entry, sim):
    # An edit includes any that is still pending, but refusing it only undoes the new part.
    await request(entry, [1], "morning", time="07:10")
    await asyncio.sleep(3 * SCALE)
    writer_ = entry.runtime_data.writer(UUID)
    assert writer_.progress("schedule") == "checking"
    sim.fail_writes = 404
    with pytest.raises(HomeAssistantError, match="refused .* schedule for Mon, Tue"):
        await request(entry, [2], "morning", time="07:20")
    sim.fail_writes = None
    days = current_schedule(entry.runtime_data, UUID)
    assert [days[n]["morning"].time for n in (1, 2)] == ["07:10", "07:00"]
    assert writer_.progress("schedule") == "checking"
    await settle(hass, entry)
    assert bodies(sim) == [{"PGM_01": MORNING_0710, "PGM_08": "1000000"}]
    assert not notifications(hass)


async def test_idle_thermostat_gets_all_days_at_check_in(hass, entry, sim):
    sim.plan = ["checkin"]
    sim.check_in_after(30)
    await request(entry, range(1, 8), "night", cool=27.0)
    assert await settle(hass, entry) <= 45 + HOLD
    assert {sim.state[f"PGM_0{n}"][-3:] for n in range(1, 8)} == {"540"}


@pytest.mark.parametrize("period, change, key", [
    ("morning", {"time": "08:00"}, "schedule_order"),
    ("night", {"time": "17:00"}, "schedule_order"),
    ("morning", {"time": "07:05"}, "schedule_time_step"),
    ("morning", {"heat": 6.5}, "schedule_setpoint"),
    ("morning", {"cool": 32.5}, "schedule_setpoint"),
    ("morning", {"heat": 20.25}, "schedule_setpoint"),
])
async def test_invalid_edit_is_refused(hass, entry, sim, period, change, key):
    with pytest.raises(ServiceValidationError) as error:
        await request(entry, [1], period, **change)
    assert error.value.translation_key == key
    assert not entry.runtime_data.writer(UUID)._pending


@pytest.mark.parametrize("state", [
    {"Installer_Setting_09": ""}, {"Installer_Setting_11": ""}, {"PGM_05": "garbage"}])
async def test_schedule_not_editable(hass, entry, sim, state):
    sim.state.update(state)
    await entry.runtime_data.async_refresh()
    with pytest.raises(ServiceValidationError) as error:
        await request(entry, [1], "morning", time="07:10")
    assert error.value.translation_key == "schedule_not_editable"


@pytest.mark.parametrize("days", [{}, {0: DaySchedule(ORIGINAL, HALF_C)}, {8: DaySchedule(ORIGINAL, HALF_C)},
                                  {1: DaySchedule("garbage", HALF_C)}])
async def test_client_refuses_nonsense(entry, sim, days):
    coordinator = entry.runtime_data
    with pytest.raises(ValueError):
        coordinator.client.set_schedules(coordinator.data[UUID].device, days)
    assert not sim.writes


async def test_edit_is_confirmed_only_after_holding(hass, entry, sim):
    took = await request(entry, [3], "night", time="22:10")
    assert HOLD <= took + await settle(hass, entry) <= HOLD + 12
    assert len(sim.writes) == 1  # Not resent while it holds


async def test_edit_that_is_undone_is_sent_again(hass, entry, sim):
    # Seen live: confirmed after 2 seconds, and undone within 4 minutes.
    sim.plan = ["undone", "apply"]
    await request(entry, [3], "night", time="22:10")
    await settle(hass, entry)
    assert len(sim.writes) == 2
    assert DaySchedule(sim.state["PGM_03"], HALF_C).periods["night"].time == "22:10"
    assert not notifications(hass)


async def test_late_resend_of_earlier_edit_is_corrected(hass, entry, sim):
    await request(entry, [3], "night", time="22:10")
    await settle(hass, entry)
    edited = sim.state["PGM_03"]
    await request(entry, [3], "night", time="22:00")
    await asyncio.sleep(10 * SCALE)
    assert sim.state["PGM_03"] == ORIGINAL
    sim.apply({"PGM_03": edited, "PGM_08": "0010000"})
    await settle(hass, entry)
    assert sim.state["PGM_03"] == ORIGINAL
    assert len(sim.writes) == 3
    assert not notifications(hass)


async def test_edit_that_is_always_undone_is_given_up_on(hass, entry, sim):
    sim.plan = ["undone"]
    took = await request(entry, [3], "night", time="22:10")
    assert 145 <= took + await settle(hass, entry) <= 165
    assert len(sim.writes) > 3
    assert len(notifications(hass)) == 1


async def test_edit_never_reported_by_the_thermostat_is_not_confirmed(hass, entry, sim, reports):
    reports.cancel()
    took = await request(entry, [3], "night", time="22:10")
    assert 145 <= took + await settle(hass, entry) <= 165
    assert len(sim.writes) == 1
    await entry.runtime_data.async_refresh()
    assert len(notifications(hass)) == 1  # Showing the new value isn't enough
    sim.report()
    await entry.runtime_data.async_refresh()
    assert not notifications(hass)


async def test_other_settings_are_not_held_up(hass, entry, sim):
    await request(entry, [3], "night", time="22:10")
    await asyncio.sleep(5 * SCALE)
    await hass.services.async_call(
        "climate", "set_fan_mode", {"entity_id": "climate.hallway", "fan_mode": "on"}, blocking=True)
    await asyncio.sleep(8 * SCALE)
    pending = entry.runtime_data.writer(UUID).pending
    assert pending("fan") is None
    assert pending("schedule") is not None
    await settle(hass, entry)
    assert bodies(sim)[1:] == [{"User_Setting_03": 1}]


SENSOR = "sensor.hallway_schedule_period"


async def set_schedule(hass, **data):
    await hass.services.async_call("bluelink_thermostat", "set_schedule", {
        "entity_id": "climate.hallway", "days": ["wed"], "period": "night", **data}, blocking=True)


def attrs(hass):
    return hass.states.get(SENSOR).attributes


async def test_action_changes_only_what_is_given(hass, entry, sim):
    await set_schedule(hass, days=["mon", "sun"], start_time="22:10:00", cool=27)
    await settle(hass, entry)
    edited = ORIGINAL.replace("2200300", "2210300").replace("2200560", "2210540")
    assert bodies(sim) == [{"PGM_01": edited, "PGM_07": edited, "PGM_08": "1000001"}]
    await set_schedule(hass, days="wed", period="day", heat=19)
    await settle(hass, entry)
    assert bodies(sim)[1:] == [
        {"PGM_03": ORIGINAL.replace("0800400", "0800380"), "PGM_08": "0010000"}]


async def test_progress_is_shown(hass, entry, sim):
    sim.plan = ["drop", "apply"]
    assert (attrs(hass)["edit_status"], attrs(hass)["edited_days"]) == (None, [])
    await set_schedule(hass, days=["wed", "mon"], heat=16)
    assert (attrs(hass)["edit_status"], attrs(hass)["edited_days"]) == ("waiting", ["mon", "wed"])
    assert attrs(hass)["program_3"]["night"]["heat"] == 16
    assert attrs(hass)["program_2"]["night"]["heat"] == 15
    await asyncio.sleep(18 * SCALE)
    assert attrs(hass)["edit_status"] == "checking"
    await settle(hass, entry)
    assert (attrs(hass)["edit_status"], attrs(hass)["edited_days"]) == (None, [])
    assert attrs(hass)["program_3"]["night"]["heat"] == 16


async def test_failure_is_shown_until_the_next_edit(hass, entry, sim, monkeypatch):
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", 15 * SCALE)
    sim.plan = ["drop"]
    await set_schedule(hass, heat=16)
    await settle(hass, entry)
    assert attrs(hass)["edit_status"] == "failed"
    assert attrs(hass)["program_3"]["night"]["heat"] == 15
    sim.plan = ["apply"]
    await set_schedule(hass, heat=16)
    await settle(hass, entry)
    assert attrs(hass)["edit_status"] is None
    assert not notifications(hass)


async def test_stale_edit_is_refused(hass, entry, sim):
    based_on = {"program_3": attrs(hass)["program_3"]}
    sim.state["PGM_03"] = MORNING_0710
    await entry.runtime_data.async_refresh()
    with pytest.raises(ServiceValidationError) as error:
        await set_schedule(hass, heat=16, based_on=based_on)
    assert error.value.translation_key == "schedule_changed"
    assert not sim.writes
    await set_schedule(hass, heat=16, based_on={"program_3": attrs(hass)["program_3"]})
    await settle(hass, entry)
    assert len(sim.writes) == 1


@pytest.mark.parametrize("data, key", [
    ({}, "schedule_no_change"),
    ({"start_time": "22:05"}, "schedule_time_step"),
    ({"start_time": "22:10:30"}, "schedule_time_step"),
    ({"start_time": "17:00"}, "schedule_order"),
    ({"heat": 40}, "schedule_setpoint"),
])
async def test_action_refuses_invalid_edit(hass, entry, sim, data, key):
    with pytest.raises(ServiceValidationError) as error:
        await set_schedule(hass, **data)
    assert error.value.translation_key == key
    assert attrs(hass)["edit_status"] is None


@pytest.mark.parametrize("data", [
    {"days": [], "heat": 16}, {"days": ["someday"], "heat": 16}, {"period": "noon", "heat": 16},
])
async def test_action_refuses_malformed_data(hass, entry, sim, data):
    with pytest.raises(vol.Invalid):
        await set_schedule(hass, **data)


def test_action_is_fully_described():
    folder = Path(schedule.__file__).parent
    text = json.loads((folder / "translations/en.json").read_text())
    [(name, action)] = yaml.safe_load((folder / "services.yaml").read_text()).items()
    assert set(text["services"][name]["fields"]) == set(action["fields"])
    for field in action["fields"].values():
        if select := field["selector"].get("select"):
            assert set(text["selector"][select["translation_key"]]["options"]) == set(select["options"])
    keys = set(re.findall(r'_invalid\(\s*"(\w+)"', Path(schedule.__file__).read_text()))
    assert keys <= set(text["exceptions"])
