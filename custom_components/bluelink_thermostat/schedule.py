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
    TemperatureScale,
    ThermostatStatus,
)
from .const import DOMAIN
from .coordinator import BluelinkCoordinator
from .writer import Change

SCHEDULE = "schedule"

# Smaller steps haven't been seen.
TIME_STEP_MINUTES = 10

type DayPeriods = dict[str, SchedulePeriod]


@dataclass(frozen=True)
class ScheduleEdit:
    """New schedules for some days, numbered 1 to 7 from Monday."""

    days: dict[int, DayPeriods]
    # What each day may report before the edit applies: what it was before,
    # and any earlier edit that this one replaced but which could still land.
    before: dict[int, tuple[DayPeriods, ...]]
    # What the setpoints are in.
    scale: TemperatureScale

    def matches(self, status: ThermostatStatus) -> bool:
        """Return whether every day has its new schedule."""
        current = status.schedules
        return status.scale == self.scale and all(
            current[n].periods == new for n, new in self.days.items()
        )

    def conflicts(self, status: ThermostatStatus) -> bool:
        """Return whether a day, or the unit, has changed to something unexpected."""
        current = status.schedules
        return status.scale != self.scale or any(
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


def _validate(
    periods: DayPeriods, scale: TemperatureScale, limits: dict[str, tuple[float, float]]
) -> None:
    """Raise if the thermostat might not accept a day's schedule.

    Cool may be below heat, unless auto changeover is enabled: the thermostat
    accepts that from the app.
    """
    ordered = [periods[name] for name in SCHEDULE_PERIODS]
    if any(a.time >= b.time for a, b in pairwise(ordered)):
        raise _invalid("schedule_order")
    for period in ordered:
        if int(period.time[3:]) % TIME_STEP_MINUTES:
            raise _invalid("schedule_time_step", step=str(TIME_STEP_MINUTES))
        for mode, setpoint in (("heat", period.heat), ("cool", period.cool)):
            low, high = limits[mode]
            if not low <= setpoint <= high or setpoint % scale.step:
                raise _invalid(
                    "schedule_setpoint",
                    mode=mode.capitalize(),
                    low=f"{low:g}",
                    high=f"{high:g}",
                    step=f"{scale.step:g}",
                    unit=scale.unit,
                )


@callback
def current_schedule(
    coordinator: BluelinkCoordinator, uuid: str
) -> dict[int, DayPeriods]:
    """Return every day's schedule, including edits that aren't confirmed yet."""
    status = coordinator.data[uuid].status
    days = {n: day.periods for n, day in status.schedules.items()}
    edit: ScheduleEdit | None = coordinator.writer(uuid).pending(SCHEDULE)
    if edit and edit.scale == status.scale:
        days |= edit.days
    return days


async def async_request_schedule(
    coordinator: BluelinkCoordinator, uuid: str, days: dict[int, DayPeriods]
) -> None:
    """Replace the schedule of some days, sending only those that differ.

    Base the new days on current_schedule, so as not to undo a pending edit.
    """
    thermostat = coordinator.data[uuid]
    status = thermostat.status
    reported = {n: day.periods for n, day in status.schedules.items()}
    scale = status.scale
    limits = {mode: status.setpoint_limits(mode) for mode in ("heat", "cool")}
    if scale is None or not all(limits.values()) or not all(reported.values()):
        raise _invalid("schedule_not_editable")

    current = current_schedule(coordinator, uuid)
    changed = {n: new for n, new in days.items() if new != current[n]}
    gap = status.setpoint_gap
    for n, new in changed.items():
        _validate(new, scale, limits)
        # The thermostat would move one that is too close, undoing the edit. Any
        # that were already like that are its own business.
        if gap is not None and any(
            period.cool - period.heat < gap and period != current[n][name]
            for name, period in new.items()
        ):
            raise _invalid("setpoint_gap", gap=str(gap), unit=scale.unit)
    if not changed:
        return

    # There is only one pending change to the schedule, so include the days
    # of the one that this replaces.
    writer = coordinator.writer(uuid)
    earlier: ScheduleEdit | None = writer.pending(SCHEDULE)
    if earlier and earlier.scale != scale:
        earlier = None
    before = dict(earlier.before) if earlier else {}
    for n in changed:
        before[n] = (*before.get(n, ()), reported[n], current[n])
    edit = ScheduleEdit((earlier.days if earlier else {}) | changed, before, scale)

    encoded = {n: DaySchedule.from_periods(new, scale) for n, new in edit.days.items()}
    names = ", ".join(WEEKDAYS[n - 1].capitalize() for n in sorted(edit.days))
    await writer.async_request(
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


def schedule_attributes(days: dict[int, DayPeriods]) -> dict[str, Any]:
    """Return schedules as state attributes, leaving out unreadable days."""
    return {
        f"program_{number}": {
            name: {"time": period.time, "heat": period.heat, "cool": period.cool}
            for name, period in periods.items()
        }
        for number, periods in days.items()
        if periods
    }


async def async_edit_period(
    coordinator: BluelinkCoordinator,
    uuid: str,
    days: list[str],
    period: str,
    *,
    start_time: time | None = None,
    heat: float | None = None,
    cool: float | None = None,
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
    if heat is not None:
        changes["heat"] = heat
    if cool is not None:
        changes["cool"] = cool
    if not changes:
        raise _invalid("schedule_no_change")

    current = current_schedule(coordinator, uuid)
    if not all(current.values()):
        raise _invalid("schedule_not_editable")
    shown = schedule_attributes(current)
    if based_on and any(shown.get(day) != was for day, was in based_on.items()):
        raise _invalid("schedule_changed")

    await async_request_schedule(
        coordinator,
        uuid,
        {
            n: current[n] | {period: current[n][period]._replace(**changes)}
            for n in (WEEKDAYS.index(day) + 1 for day in days)
        },
    )
