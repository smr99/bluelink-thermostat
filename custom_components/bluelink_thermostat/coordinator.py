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
)
from .const import (
    DOMAIN,
    LOGGER,
    OFFLINE_GRACE,
    RATE_LIMIT_MAX_WAIT,
    RATE_LIMIT_WAIT,
    SCAN_INTERVAL,
)
from .writer import DeviceWriter

type BluelinkConfigEntry = ConfigEntry[BluelinkCoordinator]


@dataclass(frozen=True)
class Thermostat:
    """The latest known state of one thermostat."""

    device: Device
    status: ThermostatStatus
    # If not, this is what was known when it was last there.
    on_account: bool = True
    # Whether it only went offline a moment ago.
    brief_drop: bool = False

    @property
    def online(self) -> bool:
        """Return whether the cloud can reach the thermostat."""
        return self.status.raw.get("is_online") is True

    @property
    def available(self) -> bool:
        """Return whether to show its state and allow changes."""
        return self.on_account and (self.online or self.brief_drop)

    @property
    def last_seen(self) -> datetime | None:
        """Return when the thermostat last checked in with the cloud."""
        # From the status, which is polled more often than the device record.
        return self.status.last_seen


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
        # When each offline thermostat was first found to be, if it was available before.
        self._offline_since: dict[str, float] = {}
        # Thermostats that have been logged as unavailable.
        self._unavailable: set[str] = set()

    def writer(self, uuid: str) -> DeviceWriter:
        """Return the object that sends setting changes to a thermostat."""
        if uuid not in self._writers:
            self._writers[uuid] = DeviceWriter(self, uuid)
        return self._writers[uuid]

    async def _async_setup(self) -> None:
        await self._read(self.client.login)

    async def _async_update_data(self) -> dict[str, Thermostat]:
        devices = await self._read(self.client.load_device_list)
        data = {
            device.uuid: self._allow_brief_drop(Thermostat(device, device.status))
            for device in devices
        }
        for uuid, writer in self._writers.items():
            if uuid in data:
                writer.async_check_late(data[uuid].status)
        # Entities still need the state of a thermostat that has gone.
        gone = {
            uuid: replace(thermostat, on_account=False)
            for uuid, thermostat in (self.data or {}).items()
            if uuid not in data
        }
        for uuid in gone:
            self._offline_since.pop(uuid, None)
        data = gone | data
        for thermostat in data.values():
            self._log_availability(thermostat)
        return data

    def _allow_brief_drop(self, thermostat: Thermostat) -> Thermostat:
        """Keep a thermostat available until it has been offline for a while."""
        device, status = thermostat.device, thermostat.status
        if thermostat.online:
            self._offline_since.pop(device.uuid, None)
            return thermostat
        now = self.hass.loop.time()
        before = (self.data or {}).get(device.uuid)
        if before and before.available:
            self._offline_since.setdefault(device.uuid, now)
        since = self._offline_since.get(device.uuid)
        if before is None or since is None or now - since >= OFFLINE_GRACE:
            return thermostat
        # It isn't known whether BlueLink still reports everything meanwhile.
        reported = {k: v for k, v in status.raw.items() if v is not None}
        status = ThermostatStatus(
            before.status.raw | reported | {"is_online": False}, device.serial_number
        )
        return replace(thermostat, status=status, brief_drop=True)

    def _log_availability(self, thermostat: Thermostat) -> None:
        """Log once when a thermostat becomes unavailable, and once when it is back."""
        device = thermostat.device
        if thermostat.available:
            if device.uuid in self._unavailable:
                self._unavailable.remove(device.uuid)
                LOGGER.info("%s is back online", device.name)
        elif device.uuid not in self._unavailable:
            self._unavailable.add(device.uuid)
            LOGGER.info(
                "%s is unavailable: %s",
                device.name,
                "BlueLink reports it as offline"
                if thermostat.on_account
                else "it is no longer on the account",
            )

    async def async_call_client[T](self, func: Callable[[], T]) -> T:
        """Run a client request, unless BlueLink has asked us to slow down.

        Reads and writes share the wait, as the limit is taken to be for both.
        """
        wait = self._rate_limited_until - self.hass.loop.time()
        if wait > 0:
            raise BluelinkRateLimitError("Waiting after being rate limited", wait)
        try:
            return await self.hass.async_add_executor_job(func)
        except BluelinkRateLimitError as err:
            err.retry_after = min(
                err.retry_after or RATE_LIMIT_WAIT, RATE_LIMIT_MAX_WAIT
            )
            self._rate_limited_until = self.hass.loop.time() + err.retry_after
            raise

    async def _read[T](self, func: Callable[[], T]) -> T:
        """Run a client read, translating its errors for the coordinator."""
        async with self._read_lock:
            try:
                return await self.async_call_client(func)
            except BluelinkAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except BluelinkRateLimitError as err:
                raise UpdateFailed(str(err), retry_after=err.retry_after) from err
            except BluelinkError as err:
                raise UpdateFailed(str(err)) from err

    async def async_poll_device(self, uuid: str) -> ThermostatStatus | None:
        """Poll one thermostat now. Returns None if that fails.

        Raises ConfigEntryAuthFailed if the password is no longer accepted.
        """
        device = self.data[uuid].device
        try:
            status = await self._read(lambda: self.client.get_device_status(device))
        except UpdateFailed as err:
            LOGGER.debug("Polling %s failed: %s", device.name, err)
            return None
        thermostat = self._allow_brief_drop(
            replace(self.data[uuid], status=status, brief_drop=False)
        )
        self.data[uuid] = thermostat
        self._log_availability(thermostat)
        return thermostat.status

    @callback
    def async_start_reauth(self) -> None:
        """Ask the user to log in again."""
        self.config_entry.async_start_reauth(self.hass)
