"""Config flow for the Hollandsnieuwe integration.

The portal asks for a one-time code (SMS or e-mail) at every login, so setup is
three steps: credentials, where to send the code, the code. What is stored is
the resulting offline refresh token and the username (for reauth) — never the
password.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.util import dt as dt_util

from .api import (
    HollandsnieuweApiClient,
    HollandsnieuweAuthError,
    HollandsnieuweError,
    HollandsnieuweInvalidCode,
    HollandsnieuweLogin,
    MfaChoice,
    TokenManager,
    TokenSet,
)
from .const import (
    CONF_CLIENT_UUID,
    CONF_CODE,
    CONF_METHOD,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    CONF_USERNAME,
    DEFAULT_ACCOUNT_NAME,
    DOMAIN,
    METHOD_EMAIL,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {vol.Required(CONF_USERNAME): str, vol.Required(CONF_PASSWORD): str}
)
STEP_REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): str})
STEP_CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): str})

_SMS_PREFIX = "SMS:"


def account_title(labels: Iterable[str | None], existing_titles: Iterable[str]) -> str:
    """Entry title from the subscriptions' first-name labels; never the username.

    HA slugifies the title into the device name and from there into entity IDs, so
    an e-mail address there ends up in every dashboard a user shares.
    """
    names = sorted({label for label in labels if label})
    base = f"{DEFAULT_ACCOUNT_NAME} {' & '.join(names)}" if names else DEFAULT_ACCOUNT_NAME
    taken = {t.casefold() for t in existing_titles}
    if base.casefold() not in taken:
        return base
    n = 2
    while f"{base} {n}".casefold() in taken:
        n += 1
    return f"{base} {n}"


class HollandsnieuweConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry per portal login; each mobile subscription becomes a device."""

    VERSION = 1

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._login: HollandsnieuweLogin | None = None
        self._username: str | None = None
        self._choice: MfaChoice | None = None

    # ------------------------------------------------------------------ helpers

    def _new_login(self) -> HollandsnieuweLogin:
        # A private session: the login is a cookie-carrying conversation with
        # Keycloak that must not share a jar with the rest of Home Assistant.
        self._session = async_create_clientsession(self.hass)
        self._login = HollandsnieuweLogin(self._session)
        return self._login

    async def _async_close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _async_start(
        self, step_id: str, schema: vol.Schema, password: str
    ) -> ConfigFlowResult:
        """Run the password step; route to method, code or finish."""
        assert self._username is not None
        login = self._new_login()
        try:
            result = await login.async_submit_password(self._username, password)
        except HollandsnieuweAuthError:
            await self._async_close()
            return self._show(step_id, schema, {"base": "invalid_auth"})
        except (HollandsnieuweError, aiohttp.ClientError, TimeoutError):
            _LOGGER.exception("Hollandsnieuwe login failed")
            await self._async_close()
            return self._show(step_id, schema, {"base": "cannot_connect"})

        if isinstance(result, TokenSet):  # no MFA asked
            return await self._async_finish(result)
        self._choice = result
        if not result.phones and not result.email:
            return await self.async_step_code()  # code already sent
        if len(result.phones) + int(result.email) == 1:
            method = METHOD_EMAIL if result.email else f"{_SMS_PREFIX}{result.phones[0]}"
            return await self.async_step_method({CONF_METHOD: method})
        return await self.async_step_method()

    def _show(self, step_id: str, schema: vol.Schema, errors: dict[str, str]) -> ConfigFlowResult:
        placeholders = {"username": self._username or ""} if step_id == "reauth_confirm" else None
        return self.async_show_form(
            step_id=step_id, data_schema=schema, errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_finish(self, login_tokens: TokenSet) -> ConfigFlowResult:
        """Got offline tokens: create or update the entry."""
        holder = {"token": login_tokens.refresh_token}
        client_uuid = (
            self._get_reauth_entry().data[CONF_CLIENT_UUID]
            if self.source == "reauth"
            else str(uuid.uuid4())
        )
        labels: list[str | None] = []
        if self.source != "reauth":
            # Read the subscriptions once, for the title, with the access token the
            # login just returned: no refresh, so no rotation that a timeout could
            # lose. Should one happen anyway, the rotated token is what gets stored.
            assert self._session is not None
            tokens = TokenManager(
                self._session, lambda: holder["token"], lambda t: holder.__setitem__("token", t)
            )
            tokens.seed(login_tokens)
            client = HollandsnieuweApiClient(self._session, tokens, client_uuid)
            try:
                status = await client.async_get_status(dt_util.now().date())
                labels = [v.get("label") for v in status.values()]
            except (HollandsnieuweError, aiohttp.ClientError, TimeoutError):
                _LOGGER.debug("Could not read subscriptions for the title", exc_info=True)
        await self._async_close()

        data = {
            CONF_USERNAME: self._username,
            CONF_REFRESH_TOKEN: holder["token"],
            CONF_CLIENT_UUID: client_uuid,
        }
        if self.source == "reauth":
            entry = self._get_reauth_entry()
            return self.async_update_reload_and_abort(entry, data={**entry.data, **data})
        return self.async_create_entry(
            title=account_title(labels, [e.title for e in self._async_current_entries()]),
            data=data,
        )

    @callback
    def async_remove(self) -> None:
        """Flow abandoned or finished: drop the private session and its cookies."""
        if self._session is not None:
            self.hass.async_create_task(self._session.close())
            self._session = None

    # ------------------------------------------------------------------ steps

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._show("user", STEP_USER_SCHEMA, {})
        self._username = user_input[CONF_USERNAME].strip()
        # Invisible in the UI; stops the same login being added twice.
        await self.async_set_unique_id(self._username.lower())
        self._abort_if_unique_id_configured()
        return await self._async_start("user", STEP_USER_SCHEMA, user_input[CONF_PASSWORD])

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        self._username = entry_data[CONF_USERNAME]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self._show("reauth_confirm", STEP_REAUTH_SCHEMA, {})
        return await self._async_start(
            "reauth_confirm", STEP_REAUTH_SCHEMA, user_input[CONF_PASSWORD]
        )

    async def async_step_method(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._choice is not None and self._login is not None
        # Labels are the portal's own masked numbers ("06****1234"); shown, never stored.
        options = [
            SelectOptionDict(value=f"{_SMS_PREFIX}{p}", label=f"SMS → {p}")
            for p in self._choice.phones
        ]
        if self._choice.email:
            options.append(SelectOptionDict(value=METHOD_EMAIL, label="E-mail"))
        schema = vol.Schema(
            {
                vol.Required(CONF_METHOD, default=options[0]["value"]): SelectSelector(
                    SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST)
                )
            }
        )
        if user_input is None:
            return self.async_show_form(step_id="method", data_schema=schema)

        method = user_input[CONF_METHOD]
        try:
            if method.startswith(_SMS_PREFIX):
                await self._login.async_send_code("SMS", method[len(_SMS_PREFIX):])
            else:
                await self._login.async_send_code(METHOD_EMAIL)
        except (HollandsnieuweError, aiohttp.ClientError, TimeoutError):
            _LOGGER.exception("Could not request a Hollandsnieuwe login code")
            return self.async_show_form(
                step_id="method", data_schema=schema, errors={"base": "cannot_connect"}
            )
        return await self.async_step_code()

    async def async_step_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._login is not None
        if user_input is None:
            return self.async_show_form(step_id="code", data_schema=STEP_CODE_SCHEMA)
        try:
            token = await self._login.async_submit_code(user_input[CONF_CODE])
        except HollandsnieuweInvalidCode:
            return self.async_show_form(
                step_id="code", data_schema=STEP_CODE_SCHEMA, errors={"base": "invalid_code"}
            )
        except HollandsnieuweAuthError:
            await self._async_close()
            return self.async_abort(reason="login_expired")
        except (HollandsnieuweError, aiohttp.ClientError, TimeoutError):
            _LOGGER.exception("Hollandsnieuwe code step failed")
            return self.async_show_form(
                step_id="code", data_schema=STEP_CODE_SCHEMA, errors={"base": "cannot_connect"}
            )
        return await self._async_finish(token)
