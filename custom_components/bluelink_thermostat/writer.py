"""Sends setting changes to a thermostat and confirms that they apply.

The cloud accepts changes that the thermostat then never applies, and its
response to a write can't be trusted to say which happened. So each change is
sent, polled for, resent, and eventually given up on. It is also resent as soon
as the thermostat is seen to check in, because that is when it is listening.

An action waits a few seconds for the cloud's first answer, and fails if that is a
refusal. It doesn't fail if the cloud can't be reached, or is slow to answer. Seen
live: the cloud goes offline for short times, and the thermostat only checks in
every few minutes. So the change is still likely to apply, and a notification says
if it doesn't.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field as dataclass_field
from math import ceil
import re
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from .BluelinkClient import (
    BluelinkAuthError,
    BluelinkError,
    BluelinkRateLimitError,
    BluelinkRefusedError,
    ThermostatStatus,
)
from .const import (
    CONFIRM_POLL_INTERVAL,
    DOMAIN,
    FIRST_REPLY_WAIT,
    GIVE_UP_AFTER,
    HOLD_FOR,
    HOLD_GIVE_UP_AFTER,
    HOLD_POLL_INTERVAL,
    LOGGER,
    RESEND_INTERVAL,
)

if TYPE_CHECKING:
    from .coordinator import BluelinkCoordinator

# Why a change can be dropped, by the translation key of the error for its action, and as
# a notification says it if the action has already finished.
BECAUSE = {
    "changed_elsewhere": "it was changed elsewhere meanwhile",
    "login_refused": "BlueLink no longer accepts the password",
    "unexpected_error": "of an unexpected error",
}


def _plain(text: str) -> str:
    """Escape anything that a notification would show as a link, image or format."""
    return re.sub(r"([\\`*_~\[\]<>])", r"\\\1", " ".join(text.split()))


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

    # Set once the action that asked for this can finish, and why it fails if it does.
    action_done: asyncio.Event = dataclass_field(default_factory=asyncio.Event)
    error: HomeAssistantError | None = None
    # The pending change that this one replaced, to go back to if the action fails.
    replaced: Change | None = None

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

    async def async_request(self, *changes: Change) -> None:
        """Start applying changes, each replacing any pending one to the same setting.

        This waits a few seconds at most for BlueLink's answer to the first one. The rest
        happens in the background. If the first one fails before then, this undoes them
        all and raises HomeAssistantError.
        """
        status = self._coordinator.data[self._uuid].status
        if not self._pending:
            self._last_seen = status.raw.get("device_last_seen")
        for change in changes:
            self._clear_failure(change.field)
            change.already_matched = change.matches(status)
            change.replaced = self._pending.get(change.field)
            self._pending[change.field] = change
        self._coordinator.async_update_listeners()
        self._wake.set()
        if self._worker is None or self._worker.done():
            self._worker = self._coordinator.config_entry.async_create_background_task(
                self._hass, self._async_run(), f"{DOMAIN} write {self._uuid}"
            )

        try:
            async with asyncio.timeout(FIRST_REPLY_WAIT):
                await changes[0].action_done.wait()
        except TimeoutError:
            pass
        finally:
            for change in changes:
                change.action_done.set()
                if not change.error:
                    change.replaced = None
        for change in changes:
            if change.error:
                self._coordinator.async_update_listeners()
                raise change.error

    async def _async_run(self) -> None:
        try:
            await self._async_apply()
        except ConfigEntryAuthFailed:
            self._password_refused()
        except Exception:
            self._unexpected_error()

    async def _async_apply(self) -> None:
        """Send, check and resend changes until none are pending."""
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
                    self._give_up(change, "changed_elsewhere")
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
            await self._coordinator.async_call_client(change.send)
        except BluelinkAuthError:
            self._password_refused()
        except BluelinkError as err:
            LOGGER.debug("Sending %s failed: %s", change.description, err)
            if isinstance(err, BluelinkRateLimitError):
                self._refuse(change, "rate_limited", seconds=str(ceil(err.retry_after)))
            elif isinstance(err, BluelinkRefusedError):
                self._refuse(change, "change_refused")
            else:  # Not a refusal, so leave it to be sent again
                change.action_done.set()
        except Exception:
            self._unexpected_error()
        else:
            change.sends_finished += 1
            change.action_done.set()
        finally:
            self._sending = False
            self._wake.set()  # Another change may be waiting to be sent

    def _password_refused(self) -> None:
        """Ask for the new password, and drop every change: resending can't help."""
        self._coordinator.async_start_reauth()
        self._give_up_on_all("login_refused")

    def _unexpected_error(self) -> None:
        """Drop every change, or they would be shown as if they had been made."""
        LOGGER.exception("Unexpected error while changing settings")
        self._give_up_on_all("unexpected_error")

    def _give_up_on_all(self, reason: str) -> None:
        while self._pending:
            self._give_up(next(iter(self._pending.values())), reason)
        self._coordinator.async_update_listeners()

    def _waiting_for(self, change: Change) -> list[Change]:
        """Return the changes that won't be sent until another one has applied."""
        return [
            other
            for other in self._pending.values()
            if other.after == change.field and other.first_sent is None
        ]

    def _refuse(self, change: Change, reason: str, **details: str) -> None:
        """Undo a change and make its action fail, if that is still waiting.

        Otherwise the change stays, to be sent again.
        """
        if change.action_done.is_set():
            return
        change.error = HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=reason,
            translation_placeholders={
                "name": self._coordinator.data[self._uuid].device.name,
                "change": change.description,
                **details,
            },
        )
        change.action_done.set()
        if self._pending.get(change.field) is not change:
            return  # A newer one has replaced it
        earlier = change.replaced
        while earlier and earlier.error:
            earlier = earlier.replaced
        if earlier:
            self._pending[change.field] = earlier
        else:
            del self._pending[change.field]
        for other in self._waiting_for(change):
            self._refuse(other, reason, **details)

    def _give_up(self, change: Change, reason: str | None = None) -> None:
        """Drop a change, and any waiting for it, and tell the user.

        For a known reason, the action fails if it is still waiting. Otherwise there is a
        notification.
        """
        because = f", because {BECAUSE[reason]}" if reason else ""
        name = self._coordinator.data[self._uuid].device.name
        for item in [change, *self._waiting_for(change)]:
            if reason and not item.action_done.is_set():
                self._refuse(item, reason)
                continue
            if self._pending.get(item.field) is not item:
                continue  # Refused along with the first
            del self._pending[item.field]
            self._failed[item.field] = item
            LOGGER.warning(
                "%s did not apply: %s%s", name, item.description, because
            )
            persistent_notification.async_create(
                self._hass,
                f"{_plain(name)} did not apply this change: "
                f"{item.description}{because}. "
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
