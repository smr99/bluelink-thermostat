"""Calendar showing a BlueLink thermostat's schedule."""

from datetime import datetime, time, timedelta

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .BluelinkClient import AUTO_MODES, EMERGENCY_HEAT, SchedulePeriod
from .const import DOMAIN
from .coordinator import BluelinkConfigEntry, BluelinkCoordinator
from .entity import BluelinkEntity, async_add_per_thermostat

PARALLEL_UPDATES = 0

# Home Assistant doesn't limit what can be asked for, and a century of events would
# stop everything else for several seconds.
MAX_DAYS = 366


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BluelinkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the calendars."""
    async_add_per_thermostat(entry, async_add_entities, BluelinkScheduleCalendar)


class BluelinkScheduleCalendar(BluelinkEntity, CalendarEntity):
    """The thermostat's weekly schedule, with an event for each period.

    Read-only, and always the schedule itself: a hold or override isn't shown.
    Times are by the thermostat's own clock, which is taken to agree with Home
    Assistant's.
    """

    _attr_translation_key = "schedule"

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the calendar."""
        super().__init__(coordinator, uuid)
        self._attr_unique_id = f"{uuid}_schedule_calendar"

    @property
    def event(self) -> CalendarEvent | None:
        """Return the current period."""
        now = dt_util.now()
        events = self._events(now, now + timedelta(seconds=1))
        return events[0] if events else None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return the periods within a time range."""
        if end_date - start_date > timedelta(days=MAX_DAYS):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="calendar_range",
                translation_placeholders={"days": str(MAX_DAYS)},
            )
        try:
            return self._events(start_date, end_date)
        except OverflowError as err:  # At the start of year 1 or the end of 9999
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="calendar_date"
            ) from err

    def _events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        """Return the periods that overlap a time range, in order."""
        programs = {
            number: day.periods
            for number, day in self.thermostat.status.schedules.items()
        }
        if not all(programs.values()):
            return []  # Without every day, some periods would have no known end

        # Each period lasts until the next one starts, which for the last one
        # is on the following day. So look a day further each way.
        starts: list[tuple[datetime, str, SchedulePeriod]] = []
        date = dt_util.as_local(start).date() - timedelta(days=1)
        last = dt_util.as_local(end).date() + timedelta(days=1)
        while date <= last:
            # Programmes 1 to 7 are Monday to Sunday.
            starts += sorted(
                (
                    datetime.combine(
                        date,
                        time.fromisoformat(period.time),
                        dt_util.get_default_time_zone(),
                    ),
                    name,
                    period,
                )
                for name, period in programs[date.isoweekday()].items()
            )
            date += timedelta(days=1)

        return [
            CalendarEvent(
                start=begins,
                end=ends,
                summary=self._summary(name, period),
                description=self._setpoints(period),
            )
            for (begins, name, period), (ends, _, _) in zip(starts, starts[1:])
            if begins < ends and begins < end and ends > start
        ]

    def _summary(self, name: str, period: SchedulePeriod) -> str:
        """Return the period's name, and its setpoints in the current mode."""
        status = self.thermostat.status
        mode = status.system_mode
        shown = []
        if mode in ("heat", EMERGENCY_HEAT, *AUTO_MODES):
            shown.append(("heat", period.heat))
        if mode in ("cool", *AUTO_MODES):
            shown.append(("cool", period.cool))
        if not shown or any(setpoint is None for _, setpoint in shown):
            return name.capitalize()
        setpoints = ", ".join(f"{kind} {setpoint:g}" for kind, setpoint in shown)
        return f"{name.capitalize()}: {setpoints} {status.unit}"

    def _setpoints(self, period: SchedulePeriod) -> str | None:
        """Return both of the period's setpoints."""
        if period.heat is None or period.cool is None:
            return None
        unit = self.thermostat.status.unit
        return f"Heat {period.heat:g} {unit}, cool {period.cool:g} {unit}"
