"""Config flow: password → code method → code → entry; reauth; privacy of the title."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hollandsnieuwe.api import (
    HollandsnieuweAuthError,
    HollandsnieuweInvalidCode,
    MfaChoice,
    TokenSet,
)
from custom_components.hollandsnieuwe.config_flow import account_title
from custom_components.hollandsnieuwe.const import (
    CONF_CLIENT_UUID,
    CONF_REFRESH_TOKEN,
    CONF_USERNAME,
    DOMAIN,
)

from .fakes import MASKED

USER = {"username": "Robin@Example.com", "password": "hunter2"}
LOGIN = "custom_components.hollandsnieuwe.config_flow.HollandsnieuweLogin"
CLIENT = "custom_components.hollandsnieuwe.config_flow.HollandsnieuweApiClient"
SESSION = "custom_components.hollandsnieuwe.config_flow.async_create_clientsession"
SETUP = "custom_components.hollandsnieuwe.async_setup_entry"


@pytest.fixture
def login():
    with patch(LOGIN) as cls, patch(SESSION) as session:
        session.return_value.close = AsyncMock()
        inst = cls.return_value
        inst.async_submit_password = AsyncMock(return_value=MfaChoice(phones=[MASKED], email=True))
        inst.async_send_code = AsyncMock()
        inst.async_submit_code = AsyncMock(return_value=TokenSet("refresh-1", "access-1", 300))
        yield inst


@pytest.fixture
def status():
    """The title lookup: rotates the token through the TokenManager callback."""

    async def fake_status(self, today):
        self._tokens._on_refresh_token("refresh-rotated")
        return {"100000001": {"label": "Robin"}}

    with patch(f"{CLIENT}.async_get_status", fake_status):
        yield


async def _start(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_full_flow_creates_entry_without_password(hass, login, status) -> None:
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    assert result["step_id"] == "method"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"method": f"SMS:{MASKED}"}
    )
    assert result["step_id"] == "code"
    login.async_send_code.assert_awaited_once_with("SMS", MASKED)

    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Hollandsnieuwe Robin"
    data = result["data"]
    assert "password" not in data
    assert data[CONF_USERNAME] == "Robin@Example.com"
    # The token used for the title lookup was spent; the rotated one is stored.
    assert data[CONF_REFRESH_TOKEN] == "refresh-rotated"
    assert len(data[CONF_CLIENT_UUID]) == 36
    assert result["result"].unique_id == "robin@example.com"


async def test_email_choice(hass, login, status) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"method": "EMAIL"})
    login.async_send_code.assert_awaited_once_with("EMAIL")
    assert result["step_id"] == "code"


async def test_single_option_skips_method_step(hass, login, status) -> None:
    login.async_submit_password.return_value = MfaChoice(phones=[MASKED], email=False)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    assert result["step_id"] == "code"
    login.async_send_code.assert_awaited_once_with("SMS", MASKED)


async def test_invalid_auth(hass, login) -> None:
    login.async_submit_password.side_effect = HollandsnieuweAuthError("no")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_auth"}


async def test_invalid_code_then_success(hass, login, status) -> None:
    login.async_submit_code.side_effect = [HollandsnieuweInvalidCode("x"), TokenSet("refresh-1", "access-1", 300)]
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"method": "EMAIL"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "000000"})
    assert result["step_id"] == "code" and result["errors"] == {"base": "invalid_code"}
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_title_lookup_failure_still_creates_entry(hass, login) -> None:
    with patch(f"{CLIENT}.async_get_status", AsyncMock(side_effect=TimeoutError)), patch(SETUP, return_value=True):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"method": "EMAIL"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "1"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Hollandsnieuwe"
    assert result["data"][CONF_REFRESH_TOKEN] == "refresh-1"


async def test_duplicate_login_aborts(hass, login) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id="robin@example.com", data={}).add_to_hass(hass)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_reauth_replaces_token_keeps_client_uuid(hass, login) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="robin@example.com",
        title="Hollandsnieuwe Robin",
        data={CONF_USERNAME: "Robin@Example.com", CONF_REFRESH_TOKEN: "dead", CONF_CLIENT_UUID: "uuid-keep"},
    )
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "hunter2"})
    login.async_submit_password.assert_awaited_once_with("Robin@Example.com", "hunter2")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"method": "EMAIL"})
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "refresh-1"
    assert entry.data[CONF_CLIENT_UUID] == "uuid-keep"
    assert entry.title == "Hollandsnieuwe Robin"
    assert "password" not in entry.data


@pytest.mark.parametrize(
    ("labels", "existing", "title"),
    [
        (["Robin"], [], "Hollandsnieuwe Robin"),
        (["Robin", "Sam", None], [], "Hollandsnieuwe Robin & Sam"),
        ([], [], "Hollandsnieuwe"),
        (["Robin"], ["Hollandsnieuwe Robin"], "Hollandsnieuwe Robin 2"),
    ],
)
def test_account_title(labels, existing, title) -> None:
    assert account_title(labels, existing) == title
    assert "@" not in account_title(labels, existing)
