"""Editing the thermostat's weekly schedule."""

from dataclasses import dataclass
from datetime import time
from itertools import pairwise
from typing import Any

from homeassistant.const import WEEKDAYS
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError

from .BluelinkClient import (
    SCHEDULE_PERIODS,
    DaySchedule,
    SchedulePeriod,
    ThermostatStatus,
)
from .const import DOMAIN
from .coordinator import BluelinkCoordinator
from .writer import Change

SCHEDULE = "schedule"

# Smaller steps haven't been seen.
TIME_STEP_MINUTES = 10
SETPOINT_STEP = 0.5

type DayPeriods = dict[str, SchedulePeriod]


@dataclass(frozen=True)
class ScheduleEdit:
    """New schedules for some days, numbered 1 to 7 from Monday."""

    days: dict[int, DayPeriods]
    # What each day may report before the edit applies: what it was before,
    # and any earlier edit that this one replaced but which could still land.
    before: dict[int, tuple[DayPeriods, ...]]

    def matches(self, status: ThermostatStatus) -> bool:
        """Return whether every day has its new schedule."""
        current = status.schedules
        return all(current[n].periods == new for n, new in self.days.items())

    def conflicts(self, status: ThermostatStatus) -> bool:
        """Return whether a day has changed to something unexpected."""
        current = status.schedules
        return any(
            current[n].periods
            and current[n].periods != new
            and current[n].periods not in self.before[n]
            for n, new in self.days.items()
        )


def _invalid(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )


def _validate(periods: DayPeriods, limits: tuple[float, float]) -> None:
    """Raise if the thermostat might not accept a day's schedule.

    Cool may be below heat: the thermostat accepts that from the app.
    """
    low, high = limits
    ordered = [periods[name] for name in SCHEDULE_PERIODS]
    if any(a.time >= b.time for a, b in pairwise(ordered)):
        raise _invalid("schedule_order")
    for period in ordered:
        if int(period.time[3:]) % TIME_STEP_MINUTES:
            raise _invalid("schedule_time_step", step=str(TIME_STEP_MINUTES))
        for celsius in (period.heat_c, period.cool_c):
            if not low <= celsius <= high or celsius % SETPOINT_STEP:
                raise _invalid(
                    "schedule_setpoint",
                    low=f"{low:g}",
                    high=f"{high:g}",
                    step=f"{SETPOINT_STEP:g}",
                )


@callback
def current_schedule(
    coordinator: BluelinkCoordinator, uuid: str
) -> dict[int, DayPeriods]:
    """Return every day's schedule, including edits that aren't confirmed yet."""
    reported = coordinator.data[uuid].status.schedules
    edit: ScheduleEdit | None = coordinator.writer(uuid).pending(SCHEDULE)
    return {n: day.periods for n, day in reported.items()} | (edit.days if edit else {})


@callback
def async_request_schedule(
    coordinator: BluelinkCoordinator, uuid: str, days: dict[int, DayPeriods]
) -> None:
    """Replace the schedule of some days, sending only those that differ.

    Base the new days on current_schedule, so as not to undo a pending edit.
    """
    thermostat = coordinator.data[uuid]
    status = thermostat.status
    reported = {n: day.periods for n, day in status.schedules.items()}
    limits = status.setpoint_limits_c  # None unless in Celsius
    if limits is None or not all(reported.values()):
        raise _invalid("schedule_not_editable")

    current = current_schedule(coordinator, uuid)
    changed = {n: new for n, new in days.items() if new != current[n]}
    for new in changed.values():
        _validate(new, limits)
    if not changed:
        return

    # There is only one pending change to the schedule, so include the days
    # of the one that this replaces.
    writer = coordinator.writer(uuid)
    earlier: ScheduleEdit | None = writer.pending(SCHEDULE)
    before = dict(earlier.before) if earlier else {}
    for n in changed:
        before[n] = (*before.get(n, ()), reported[n], current[n])
    edit = ScheduleEdit((earlier.days if earlier else {}) | changed, before)

    encoded = {n: DaySchedule.from_periods(new) for n, new in edit.days.items()}
    names = ", ".join(WEEKDAYS[n - 1].capitalize() for n in sorted(edit.days))
    writer.async_request(
        Change(
            SCHEDULE,
            edit,
            f"schedule for {names}",
            lambda: coordinator.client.set_schedules(thermostat.device, encoded),
            edit.matches,
            conflicts=edit.conflicts,
            must_hold=True,
        )
    )


def schedule_attributes(
    days: dict[int, DayPeriods], celsius: bool = True
) -> dict[str, Any]:
    """Return schedules as state attributes, leaving out unreadable days."""
    return {
        f"program_{number}": {
            name: {
                "time": period.time,
                "heat_c": period.heat_c if celsius else None,
                "cool_c": period.cool_c if celsius else None,
            }
            for name, period in periods.items()
        }
        for number, periods in days.items()
        if periods
    }


@callback
def async_edit_period(
    coordinator: BluelinkCoordinator,
    uuid: str,
    days: list[str],
    period: str,
    *,
    start_time: time | None = None,
    heat_c: float | None = None,
    cool_c: float | None = None,
    based_on: dict[str, Any] | None = None,
) -> None:
    """Change one period on some days, keeping whatever isn't given.

    With based_on, refuse if any day in it, given as in the schedule sensor's
    attributes, is no longer like that.
    """
    changes: dict[str, Any] = {}
    if start_time is not None:
        if start_time.second or start_time.microsecond:
            raise _invalid("schedule_time_step", step=str(TIME_STEP_MINUTES))
        changes["time"] = start_time.strftime("%H:%M")
    if heat_c is not None:
        changes["heat_c"] = heat_c
    if cool_c is not None:
        changes["cool_c"] = cool_c
    if not changes:
        raise _invalid("schedule_no_change")

    current = current_schedule(coordinator, uuid)
    if not all(current.values()):
        raise _invalid("schedule_not_editable")
    shown = schedule_attributes(current)
    if based_on and any(shown.get(day) != was for day, was in based_on.items()):
        raise _invalid("schedule_changed")

    async_request_schedule(
        coordinator,
        uuid,
        {
            n: current[n] | {period: current[n][period]._replace(**changes)}
            for n in (WEEKDAYS.index(day) + 1 for day in days)
        },
    )
