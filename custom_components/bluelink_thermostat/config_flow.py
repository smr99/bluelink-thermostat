"""Config flow for the BlueLink thermostat integration."""

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .BluelinkClient import (
    BluelinkAuthError,
    BluelinkClient,
    BluelinkConnectionError,
    BluelinkError,
    BluelinkRateLimitError,
)
from .const import DOMAIN, LOGGER

# BlueLink calls this a username, but only accepts an email address.
USERNAME = TextSelector(
    TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
)
PASSWORD = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)
USER_SCHEMA = vol.Schema(
    {vol.Required(CONF_USERNAME): USERNAME, vol.Required(CONF_PASSWORD): PASSWORD}
)
REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD})


class BluelinkConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handles logging in to a BlueLink account."""

    async def _async_try_login(self, username: str, password: str) -> dict[str, str]:
        """Try to log in, returning form errors."""
        if not username or not password:
            return {"base": "invalid_auth"}

        def login() -> None:
            client = BluelinkClient(username, password, raise_errors=True)
            try:
                client.login()
            finally:
                client.close()

        try:
            await self.hass.async_add_executor_job(login)
        except BluelinkAuthError:
            return {"base": "invalid_auth"}
        except (BluelinkConnectionError, BluelinkRateLimitError):
            return {"base": "cannot_connect"}
        except BluelinkError as err:
            LOGGER.error("Unexpected response while logging in: %s", err)
            return {"base": "unknown"}
        except Exception:
            LOGGER.exception("Unexpected error while logging in")
            return {"base": "unknown"}
        return {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the account's credentials."""
        errors: dict[str, str] = {}
        shown: dict[str, str] = {}  # Not the password: it shouldn't be sent back
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            shown[CONF_USERNAME] = username
            await self.async_set_unique_id(username.lower())
            self._abort_if_unique_id_configured()
            errors = await self._async_try_login(username, user_input[CONF_PASSWORD])
            if not errors:
                return self.async_create_entry(title=username, data=user_input | shown)
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, shown),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start again after the credentials stopped working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        username = entry.data[CONF_USERNAME]
        if user_input is not None:
            errors = await self._async_try_login(username, user_input[CONF_PASSWORD])
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates=user_input
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            description_placeholders={"username": username},
            errors=errors,
        )
