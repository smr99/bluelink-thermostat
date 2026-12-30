"""The humidity setpoints: those in effect, or that were just requested."""

from homeassistant.core import callback

from .BluelinkClient import HUMIDITY_GAP
from .coordinator import BluelinkCoordinator
from .setpoint import setpoint_in_use
from .writer import Change

HUMIDITY = "humidity"


@callback
def humidity_kind(coordinator: BluelinkCoordinator, uuid: str) -> str | None:
    """Return which setpoint the climate entity has: "humidify" or "dehumidify".

    It only has room for one. If the thermostat uses both, it is the first when
    heating and the second when cooling, and there is none when it is off.
    """
    kinds = coordinator.data[uuid].status.humidity_controls
    if len(kinds) < 2:
        return kinds[0] if kinds else None
    return {"heat": "humidify", "cool": "dehumidify", None: None}[
        setpoint_in_use(coordinator, uuid)
    ]


@callback
def current_humidity_setpoint(
    coordinator: BluelinkCoordinator, uuid: str, kind: str
) -> int | None:
    """Return one of the setpoints, in percent."""
    requested: dict[str, int] = coordinator.writer(uuid).pending(HUMIDITY) or {}
    if kind in requested:
        return requested[kind]
    return coordinator.data[uuid].status.humidity_setpoint(kind)


async def async_request_humidity(
    coordinator: BluelinkCoordinator, uuid: str, kind: str, percent: int
) -> None:
    """Change one setpoint, and the other too if they would be too close.

    The app does the same. They go in one request, so that they are never too close
    in between.
    """
    thermostat = coordinator.data[uuid]
    writer = coordinator.writer(uuid)
    wanted: dict[str, int] = {**(writer.pending(HUMIDITY) or {}), kind: percent}
    if len(thermostat.status.humidity_controls) == 2:
        if kind == "humidify":
            other = current_humidity_setpoint(coordinator, uuid, "dehumidify")
            if other is not None and other < percent + HUMIDITY_GAP:
                wanted["dehumidify"] = percent + HUMIDITY_GAP
        else:
            other = current_humidity_setpoint(coordinator, uuid, "humidify")
            if other is not None and other > percent - HUMIDITY_GAP:
                wanted["humidify"] = percent - HUMIDITY_GAP
    await writer.async_request(
        Change(
            HUMIDITY,
            wanted,
            " and ".join(f"{name} setpoint to {n}%" for name, n in wanted.items()),
            lambda: coordinator.client.set_humidity(thermostat.device, **wanted),
            lambda status: all(
                status.humidity_setpoint(name) == n for name, n in wanted.items()
            ),
        )
    )
