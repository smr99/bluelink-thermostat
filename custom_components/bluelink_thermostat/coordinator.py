"""Polling for the BlueLink thermostat integration."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .BluelinkClient import (
    BluelinkAuthError,
    BluelinkClient,
    BluelinkError,
    BluelinkRateLimitError,
    Device,
    ThermostatStatus,
    to_datetime,
)
from .const import DOMAIN, LOGGER, RATE_LIMIT_WAIT, SCAN_INTERVAL
from .writer import DeviceWriter

type BluelinkConfigEntry = ConfigEntry[BluelinkCoordinator]


@dataclass(frozen=True)
class Thermostat:
    """The latest known state of one thermostat."""

    device: Device
    status: ThermostatStatus

    @property
    def online(self) -> bool:
        """Return whether the cloud can reach the thermostat."""
        return self.status.raw.get("is_online") is True

    @property
    def last_seen(self) -> datetime | None:
        """Return when the thermostat last checked in with the cloud."""
        # From the status, which is polled more often than the device record.
        value = self.status.raw.get("device_last_seen")
        return to_datetime(value) if value else None


class BluelinkCoordinator(DataUpdateCoordinator[dict[str, Thermostat]]):
    """Polls every thermostat on an account with a single request."""

    config_entry: BluelinkConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: BluelinkConfigEntry, client: BluelinkClient
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        # Reads run one at a time so that an old response can't replace a newer one.
        self._read_lock = asyncio.Lock()
        self._rate_limited_until = 0.0
        self._writers: dict[str, DeviceWriter] = {}

    def writer(self, uuid: str) -> DeviceWriter:
        """Return the object that sends setting changes to a thermostat."""
        if uuid not in self._writers:
            self._writers[uuid] = DeviceWriter(self, uuid)
        return self._writers[uuid]

    async def _async_setup(self) -> None:
        await self._read(self.client.login)

    async def _async_update_data(self) -> dict[str, Thermostat]:
        devices = await self._read(self.client.load_device_list)
        data = {device.uuid: Thermostat(device, device.status) for device in devices}
        for uuid, writer in self._writers.items():
            if uuid in data:
                writer.async_check_late(data[uuid].status)
        return data

    async def _read[T](self, func: Callable[[], T]) -> T:
        """Run a client read, translating its errors for the coordinator."""
        async with self._read_lock:
            wait = self._rate_limited_until - self.hass.loop.time()
            if wait > 0:
                raise UpdateFailed("Waiting after being rate limited", retry_after=wait)
            try:
                return await self.hass.async_add_executor_job(func)
            except BluelinkAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except BluelinkRateLimitError as err:
                wait = err.retry_after or RATE_LIMIT_WAIT
                self._rate_limited_until = self.hass.loop.time() + wait
                raise UpdateFailed(str(err), retry_after=wait) from err
            except BluelinkError as err:
                raise UpdateFailed(str(err)) from err

    async def async_poll_device(self, uuid: str) -> ThermostatStatus | None:
        """Poll one thermostat now. Returns None if that isn't possible."""
        if (thermostat := self.data.get(uuid)) is None:
            return None
        try:
            status = await self._read(
                lambda: self.client.get_device_status(thermostat.device)
            )
        except ConfigEntryAuthFailed:
            self.async_start_reauth()
            return None
        except UpdateFailed as err:
            LOGGER.debug("Polling %s failed: %s", thermostat.device, err)
            return None
        if uuid in self.data:
            self.data[uuid] = replace(self.data[uuid], status=status)
        return status

    @callback
    def async_start_reauth(self) -> None:
        """Ask the user to log in again."""
        self.config_entry.async_start_reauth(self.hass)
