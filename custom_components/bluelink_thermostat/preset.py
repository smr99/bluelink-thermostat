"""Following the schedule, or a hold or override of it."""

from homeassistant.core import callback

from .BluelinkClient import ThermostatStatus
from .const import PRESET_HOLD, PRESET_OVERRIDE, PRESET_SCHEDULE
from .coordinator import BluelinkCoordinator
from .writer import Change

PRESET = "preset"


def preset_of(status: ThermostatStatus) -> str | None:
    """Return which preset a status corresponds to."""
    if "Status_04" not in status.raw:
        return None
    if status.hold_active:
        return PRESET_HOLD
    if status.override_active:
        return PRESET_OVERRIDE
    return PRESET_SCHEDULE


@callback
def current_preset(coordinator: BluelinkCoordinator, uuid: str) -> str | None:
    """Return the preset in effect, or the one that was just requested."""
    return coordinator.writer(uuid).pending(PRESET) or preset_of(
        coordinator.data[uuid].status
    )


async def async_request_preset(
    coordinator: BluelinkCoordinator, uuid: str, preset: str
) -> None:
    """Follow the schedule, or engage a hold or override."""
    device = coordinator.data[uuid].device
    writer = coordinator.writer(uuid)
    replaced = writer.pending(PRESET)

    def send() -> None:
        client = coordinator.client
        if preset == PRESET_HOLD:
            client.set_hold(device, True)
        elif preset == PRESET_OVERRIDE:
            client.set_override(device, True)
        else:
            # Release whichever is active, or was about to be.
            active = preset_of(coordinator.data[uuid].status)
            if active == PRESET_SCHEDULE:
                active = replaced
            if active == PRESET_OVERRIDE:
                client.set_override(device, False)
            else:
                client.set_hold(device, False)

    await writer.async_request(
        Change(
            PRESET,
            preset,
            f"preset to {preset}",
            send,
            lambda status: preset_of(status) == preset,
        )
    )
