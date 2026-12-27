"""Sends setting changes to a thermostat and confirms that they apply.

The cloud accepts changes that the thermostat then never applies, and its
response to a write can't be trusted to say which happened. So each change is
sent, polled for, resent, and eventually given up on. It is also resent as soon
as the thermostat is seen to check in, because that is when it is listening.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import callback

from .BluelinkClient import BluelinkAuthError, BluelinkError, ThermostatStatus
from .const import (
    CONFIRM_POLL_INTERVAL,
    DOMAIN,
    GIVE_UP_AFTER,
    HOLD_FOR,
    HOLD_GIVE_UP_AFTER,
    HOLD_POLL_INTERVAL,
    LOGGER,
    RESEND_INTERVAL,
)

if TYPE_CHECKING:
    from .coordinator import BluelinkCoordinator


@dataclass(eq=False)
class Change:
    """A requested change to one setting."""

    field: str
    value: Any
    description: str
    # Sends the change. Runs in a worker thread.
    send: Callable[[], object]
    matches: Callable[[ThermostatStatus], bool]
    # Field whose pending change has to be applied before this one is sent.
    after: str | None = None
    # Whether the setting was changed elsewhere, so resending would undo that.
    conflicts: Callable[[ThermostatStatus], bool] | None = None
    # Whether to confirm the change only once it has lasted for a while.
    must_hold: bool = False

    first_sent: float | None = None
    # When the change was first sent, or was last undone.
    unapplied_since: float = 0.0
    # Since when the thermostat has reported the change, if it must hold.
    held_since: float | None = None
    held_version: int = 0
    next_send: float = 0.0
    sends_started: int = 0
    sends_finished: int = 0
    # The thermostat already reported this value when it was requested, so a
    # match means nothing until the change has actually been sent.
    already_matched: bool = False

    def confirmed(self, status: ThermostatStatus, now: float) -> bool:
        """Return whether a status, along with any earlier ones, confirms this."""
        if not self.matches(status):
            self.held_since = None
            return False
        if not self.must_hold:
            return True
        if self.held_since is None:
            self.held_since = now
            self.held_version = status.state_version
        # The version doesn't change when a write first shows in the cloud,
        # but goes up when the thermostat later reports its own state.
        return (
            now >= self.held_since + HOLD_FOR
            and status.state_version > self.held_version
        )


class DeviceWriter:
    """Applies setting changes to one thermostat."""

    def __init__(self, coordinator: BluelinkCoordinator, uuid: str) -> None:
        """Initialize the writer."""
        self._coordinator = coordinator
        self._hass = coordinator.hass
        self._uuid = uuid
        self._pending: dict[str, Change] = {}
        self._failed: dict[str, Change] = {}
        self._worker: asyncio.Task[None] | None = None
        self._send_task: asyncio.Task[None] | None = None
        self._sending = False
        self._last_seen: str | None = None
        self._wake = asyncio.Event()

    @callback
    def pending(self, field: str) -> Any | None:
        """Return the requested value of a setting that isn't confirmed yet."""
        change = self._pending.get(field)
        return change.value if change else None

    @callback
    def progress(self, field: str) -> str | None:
        """Return how a requested change is going, or None if it's finished."""
        if change := self._pending.get(field):
            return "waiting" if change.held_since is None else "checking"
        return "failed" if field in self._failed else None

    @callback
    def async_request(self, change: Change) -> None:
        """Start applying a change, replacing any pending one to the same setting."""
        self._clear_failure(change.field)
        status = self._coordinator.data[self._uuid].status
        change.already_matched = change.matches(status)
        if not self._pending:
            self._last_seen = status.raw.get("device_last_seen")
        self._pending[change.field] = change
        self._coordinator.async_update_listeners()
        self._wake.set()
        if self._worker is None or self._worker.done():
            self._worker = self._coordinator.config_entry.async_create_background_task(
                self._hass, self._async_run(), f"{DOMAIN} write {self._uuid}"
            )

    async def _async_run(self) -> None:
        last_poll = self._hass.loop.time()
        while self._pending:
            self._wake.clear()
            self._start_due_send()
            holding = all(c.held_since is not None for c in self._pending.values())
            next_poll = last_poll + (
                HOLD_POLL_INTERVAL if holding else CONFIRM_POLL_INTERVAL
            )
            try:
                async with asyncio.timeout_at(next_poll):
                    await self._wake.wait()
                continue  # There may be something new to send
            except TimeoutError:
                last_poll = self._hass.loop.time()

            status = await self._coordinator.async_poll_device(self._uuid)
            now = self._hass.loop.time()
            checked_in = False
            if status is not None:
                last_seen = status.raw.get("device_last_seen")
                checked_in = last_seen != self._last_seen
                self._last_seen = last_seen
            for change in list(self._pending.values()):
                if change.field not in self._pending:
                    continue  # Given up on along with an earlier one
                was_held = change.held_since is not None
                if (
                    status is not None
                    and change.sends_started
                    and (change.sends_finished or not change.already_matched)
                    and change.confirmed(status, now)
                ):
                    LOGGER.debug("%s applied", change.description)
                    del self._pending[change.field]
                elif (
                    status is not None
                    and change.conflicts is not None
                    and change.conflicts(status)
                ):
                    self._give_up(change, "it was changed elsewhere meanwhile")
                elif was_held and change.held_since is None:
                    LOGGER.debug("%s was undone", change.description)
                    change.unapplied_since = now
                    change.next_send = now
                elif change.first_sent is not None and (
                    now >= change.first_sent + HOLD_GIVE_UP_AFTER
                    or (
                        change.held_since is None
                        and now >= change.unapplied_since + GIVE_UP_AFTER
                    )
                ):
                    self._give_up(change)
                elif checked_in:
                    change.next_send = now
            self._coordinator.async_update_listeners()

    def _start_due_send(self) -> None:
        """Send the next due change, unless a send is still running."""
        if self._sending:
            return
        now = self._hass.loop.time()
        for change in sorted(self._pending.values(), key=lambda c: c.next_send):
            if now < change.next_send or change.held_since is not None:
                continue
            if change.first_sent is None:
                if change.after in self._pending:
                    continue
                change.first_sent = change.unapplied_since = now
            change.next_send = now + RESEND_INTERVAL
            change.sends_started += 1
            self._sending = True
            self._send_task = (
                self._coordinator.config_entry.async_create_background_task(
                    self._hass, self._async_send(change), f"{DOMAIN} send {self._uuid}"
                )
            )
            return

    async def _async_send(self, change: Change) -> None:
        LOGGER.debug("Sending %s (%s)", change.description, change.sends_started)
        try:
            await self._hass.async_add_executor_job(change.send)
        except BluelinkAuthError:
            self._coordinator.async_start_reauth()
        except BluelinkError as err:
            LOGGER.debug("Sending %s failed: %s", change.description, err)
        else:
            change.sends_finished += 1
        finally:
            self._sending = False
            self._wake.set()  # Another change may be waiting to be sent

    def _give_up(self, change: Change, reason: str | None = None) -> None:
        """Drop a change, and any waiting on it, and tell the user."""
        because = f", because {reason}" if reason else ""
        dropped = [change] + [
            other
            for other in self._pending.values()
            if other.after == change.field and other.first_sent is None
        ]
        name = self._name
        for item in dropped:
            del self._pending[item.field]
            self._failed[item.field] = item
            LOGGER.warning(
                "%s did not apply: %s%s", name, item.description, because
            )
            persistent_notification.async_create(
                self._hass,
                f"{name} did not apply this change: {item.description}{because}. "
                "Home Assistant is showing the thermostat's actual setting.",
                title="Thermostat change failed",
                notification_id=self._notification_id(item.field),
            )

    @callback
    def async_check_late(self, status: ThermostatStatus) -> None:
        """Clear the notification for any change that applied after all."""
        now = self._hass.loop.time()
        for change in list(self._failed.values()):
            if change.confirmed(status, now):
                self._clear_failure(change.field)

    def _clear_failure(self, field: str) -> None:
        if self._failed.pop(field, None):
            persistent_notification.async_dismiss(
                self._hass, self._notification_id(field)
            )

    def _notification_id(self, field: str) -> str:
        return f"{DOMAIN}_{self._uuid}_{field}"

    @property
    def _name(self) -> str:
        thermostat = self._coordinator.data.get(self._uuid)
        return thermostat.device.name if thermostat else "Thermostat"
