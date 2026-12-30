"""The system mode and setpoints: those in effect, or that were just requested."""

from typing import NamedTuple

from homeassistant.core import callback

from .BluelinkClient import AUTO_MODES, HEATING_MODES, TemperatureScale
from .coordinator import BluelinkCoordinator
from .writer import Change

MODE = "mode"
SETPOINT = "setpoint"


class Setpoints(NamedTuple):
    """Requested setpoints. None is left alone."""

    heat: float | None
    cool: float | None
    scale: TemperatureScale


@callback
def current_mode(coordinator: BluelinkCoordinator, uuid: str) -> str:
    """Return the client's name for the system mode."""
    return (
        coordinator.writer(uuid).pending(MODE)
        or coordinator.data[uuid].status.system_mode
    )


@callback
def setpoint_in_use(coordinator: BluelinkCoordinator, uuid: str) -> str | None:
    """Return whether the "heat" or "cool" setpoint applies now, or None if off."""
    mode = current_mode(coordinator, uuid)
    # The thermostat starts on heat when it is changed to auto.
    if mode in (*HEATING_MODES, "auto"):
        return "heat"
    return "cool" if mode in ("cool", "auto_cool") else None


def _mode_change(coordinator: BluelinkCoordinator, uuid: str, mode: str) -> Change:
    device = coordinator.data[uuid].device
    # The thermostat decides by itself which of the two auto modes it is in.
    expected = AUTO_MODES if mode == "auto" else (mode,)
    return Change(
        MODE,
        mode,
        f"mode to {mode.replace('_', ' ')}",
        lambda: coordinator.client.set_system_mode(device, mode),
        lambda status: status.system_mode in expected,
    )


async def async_request_mode(
    coordinator: BluelinkCoordinator, uuid: str, mode: str
) -> None:
    """Change the system mode."""
    await coordinator.writer(uuid).async_request(_mode_change(coordinator, uuid, mode))


@callback
def current_setpoint(
    coordinator: BluelinkCoordinator, uuid: str, kind: str
) -> float | None:
    """Return the heat or cool setpoint, in the thermostat's own unit."""
    status = coordinator.data[uuid].status
    pending: Setpoints | None = coordinator.writer(uuid).pending(SETPOINT)
    if pending and pending.scale == status.scale:
        degrees = getattr(pending, kind)
        if degrees is not None:
            return degrees
    return status.setpoint_for_mode(kind)


async def async_request_setpoints(
    coordinator: BluelinkCoordinator,
    uuid: str,
    heat: float | None = None,
    cool: float | None = None,
    mode: str | None = None,
) -> None:
    """Change one or both setpoints, once any pending change of mode applies.

    Give the mode too if it has to change first, so that both are undone if it can't.

    The setpoints are one change, so that two never disagree about the same setpoint, and
    so that both go in one request, as from the app. Sent one at a time, the
    first could be too close to the old value of the other.
    """
    device = coordinator.data[uuid].device
    scale = coordinator.data[uuid].status.scale
    writer = coordinator.writer(uuid)
    earlier: Setpoints | None = writer.pending(SETPOINT)
    if earlier and earlier.scale == scale:
        heat = earlier.heat if heat is None else heat
        cool = earlier.cool if cool is None else cool
    wanted = {
        kind: degrees
        for kind, degrees in (("heat", heat), ("cool", cool))
        if degrees is not None
    }
    change = Change(
        SETPOINT,
        Setpoints(heat, cool, scale),
        " and ".join(
            f"{kind} setpoint to {degrees:g} {scale.unit}"
            for kind, degrees in wanted.items()
        ),
        lambda: coordinator.client.set_setpoints(device, scale, **wanted),
        lambda status: (
            status.scale == scale
            and all(
                status.setpoint_for_mode(kind) == degrees
                for kind, degrees in wanted.items()
            )
        ),
        after=MODE,
        # The same numbers would mean something else in another unit.
        conflicts=lambda status: status.scale != scale,
    )
    if mode is None:
        await writer.async_request(change)
    else:
        await writer.async_request(_mode_change(coordinator, uuid, mode), change)
