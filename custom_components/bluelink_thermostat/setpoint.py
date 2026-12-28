"""The mode and setpoint in effect, or the ones that were just requested."""

from homeassistant.components.climate import HVACMode
from homeassistant.core import callback

from .coordinator import BluelinkCoordinator

MODE = "mode"
# Heat and cool setpoints are separate settings on the thermostat.
SETPOINTS = {HVACMode.HEAT: "heat_setpoint", HVACMode.COOL: "cool_setpoint"}

# The client's mode names are the same as Home Assistant's.
HVAC_MODES = [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL]


@callback
def current_mode(coordinator: BluelinkCoordinator, uuid: str) -> HVACMode | None:
    """Return the system mode."""
    mode = (
        coordinator.writer(uuid).pending(MODE)
        or coordinator.data[uuid].status.system_mode
    )
    return HVACMode(mode) if mode in HVAC_MODES else None


@callback
def current_setpoint(coordinator: BluelinkCoordinator, uuid: str) -> float | None:
    """Return the setpoint for the current mode, in the thermostat's own unit."""
    mode = current_mode(coordinator, uuid)
    if mode in (None, HVACMode.OFF):
        return None
    status = coordinator.data[uuid].status
    if pending := coordinator.writer(uuid).pending(SETPOINTS[mode]):
        degrees, scale = pending
        if scale == status.scale:
            return degrees
    return status.setpoint_for_mode(mode)
