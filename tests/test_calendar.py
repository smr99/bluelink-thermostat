"""The schedule calendar, against the simulated thermostat."""

from datetime import datetime, timedelta

import pytest

from homeassistant.components.calendar import DATA_COMPONENT
from homeassistant.util import dt as dt_util

from tests.simulator import AUTO, FAHRENHEIT_STATE

CALENDAR = "calendar.hallway_schedule"
# As the real thermostat has it: weekends have a later, cooler night.
WEEKEND = "07004000800400180040022103200700500080046018005002210560"
WEEKDAY = "07004000800400180040022003400700500080046018005002200560"


def local(day, hour=0, minute=0):
    """A time in the week from Monday, December 28, 2026."""
    return datetime(2026, 12, 28, hour, minute,
                    tzinfo=dt_util.get_default_time_zone()) + timedelta(days=day)


@pytest.fixture
async def calendar(hass, entry, sim):
    await hass.config.async_set_time_zone("America/Winnipeg")
    sim.state.update({f"PGM_0{n}": WEEKDAY if n < 6 else WEEKEND for n in range(1, 8)})
    await entry.runtime_data.async_refresh()
    return hass.data[DATA_COMPONENT].get_entity(CALENDAR)


async def events(hass, calendar, start, end):
    return [(e.start, e.end, e.summary) for e in await calendar.async_get_events(hass, start, end)]


async def test_one_day(hass, calendar):
    assert await events(hass, calendar, local(0), local(1)) == [
        # Sunday's night period runs into Monday
        (local(-1, 22, 10), local(0, 7), "Night: heat 16 °C"),
        (local(0, 7), local(0, 8), "Morning: heat 20 °C"),
        (local(0, 8), local(0, 18), "Day: heat 20 °C"),
        (local(0, 18), local(0, 22), "Evening: heat 20 °C"),
        (local(0, 22), local(1, 7), "Night: heat 17 °C"),
    ]


async def test_week_has_no_gaps_and_weekend_is_saturday_and_sunday(hass, calendar):
    week = await events(hass, calendar, local(0), local(7))
    assert len(week) == 29
    assert all(a[1] == b[0] for a, b in zip(week, week[1:]))
    nights = [e for e in week if e[2].startswith("Night")][1:]
    assert [(s.strftime("%a %H:%M"), name[-5:]) for s, _, name in nights] == [
        ("Mon 22:00", "17 °C"), ("Tue 22:00", "17 °C"), ("Wed 22:00", "17 °C"),
        ("Thu 22:00", "17 °C"), ("Fri 22:00", "17 °C"),
        ("Sat 22:10", "16 °C"), ("Sun 22:10", "16 °C"),
    ]


async def test_range_ends_are_exclusive(hass, calendar):
    [only] = await events(hass, calendar, local(0, 8), local(0, 18))
    assert only[2].startswith("Day")


@pytest.mark.parametrize("now, expected", [
    ((0, 6, 59), "Night"), ((0, 7), "Morning"), ((0, 12), "Day"),
    ((0, 21, 59), "Evening"), ((0, 22), "Night"), ((5, 22, 5), "Evening"),
])
async def test_current_period(calendar, monkeypatch, now, expected):
    monkeypatch.setattr(dt_util, "now", lambda tz=None: local(*now))
    assert calendar.event.summary.startswith(expected)
    assert calendar.state == "on"


async def test_state(hass, calendar):
    state = hass.states.get(CALENDAR)
    assert state.state == "on"
    assert state.attributes["message"].endswith("°C")
    assert state.attributes["description"].startswith("Heat ")


@pytest.mark.parametrize("change, summary, description", [
    ({"User_Setting_02": "2"}, "Day: cool 23 °C", "Heat 20 °C, cool 23 °C"),
    ({"User_Setting_02": "0"}, "Day", "Heat 20 °C, cool 23 °C"),
    ({"Installer_Setting_09": ""}, "Day", None),
    (AUTO | {"User_Setting_02": "4"}, "Day: heat 20, cool 23 °C", "Heat 20 °C, cool 23 °C"),
    (AUTO | {"User_Setting_02": "5"}, "Day: heat 20, cool 23 °C", "Heat 20 °C, cool 23 °C"),
    ({"User_Setting_02": "3"}, "Day: heat 20 °C", "Heat 20 °C, cool 23 °C"),
    ({"User_Setting_02": "4", "Installer_Setting_09": ""}, "Day", None),
    (FAHRENHEIT_STATE, "Day: heat 62 °F", "Heat 62 °F, cool 85 °F"),
])
async def test_setpoints_shown(hass, entry, sim, calendar, change, summary, description):
    sim.state.update(change)
    await entry.runtime_data.async_refresh()
    [event] = await calendar.async_get_events(hass, local(0, 9), local(0, 10))
    assert (event.summary, event.description) == (summary, description)


async def test_unreadable_schedule_is_empty(hass, entry, sim, calendar):
    sim.state["PGM_03"] = "garbage"
    await entry.runtime_data.async_refresh()
    assert await events(hass, calendar, local(0), local(7)) == []
    assert hass.states.get(CALENDAR).state == "off"
