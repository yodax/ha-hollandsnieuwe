"""Setup end to end through the real entry point, with the HTTP layer faked."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hollandsnieuwe.const import (
    CONF_CLIENT_UUID,
    CONF_REFRESH_TOKEN,
    CONF_USERNAME,
    DOMAIN,
    GRAPHQL_URL,
    TOKEN_URL,
)

from .fakes import FakeResponse, FakeSession, status_payload, subscription, token_payload

USERNAME = "robin.private@example.com"


def make_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=USERNAME,
        title="Hollandsnieuwe Robin",
        data={CONF_USERNAME: USERNAME, CONF_REFRESH_TOKEN: "refresh-1", CONF_CLIENT_UUID: "uuid-1"},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def session():
    s = FakeSession()
    with patch("custom_components.hollandsnieuwe.async_get_clientsession", return_value=s):
        yield s


async def test_setup_creates_sensors_and_persists_rotated_token(hass, session) -> None:
    session.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload(2)))
    session.add(
        "POST",
        GRAPHQL_URL,
        FakeResponse(json_data=status_payload(subscription(), subscription("100000002", "Sam Other"))),
    )
    entry = make_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_REFRESH_TOKEN] == "refresh-2"

    state = hass.states.get("sensor.hollandsnieuwe_robin_data_remaining")
    assert state is not None and float(state.state) == 24974
    assert state.attributes["buckets"][0]["type"] == "MONTHLY_CASH"
    assert hass.states.get("sensor.hollandsnieuwe_robin_data_remaining_percentage").state == "99.9"
    assert hass.states.get("sensor.hollandsnieuwe_robin_bundle_refresh_date").state == "2027-01-03"
    assert hass.states.get("sensor.hollandsnieuwe_sam_data_remaining") is not None

    # Privacy: nothing user-visible carries the login, the surname or the portal id.
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert len(entities) == 18
    for ent in entities:
        state = hass.states.get(ent.entity_id)
        visible = f"{ent.entity_id} {state.attributes.get('friendly_name')}".lower()
        for secret in ("robin.private", "example.com", "@", "100000001", "example", "other"):
            assert secret not in visible, (secret, visible)


async def test_dead_refresh_token_starts_reauth(hass, session) -> None:
    session.add(
        "POST",
        TOKEN_URL,
        FakeResponse(status=400, json_data={"error": "invalid_grant", "error_description": "Offline session not active"}),
    )
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)
    assert entry.data[CONF_REFRESH_TOKEN] == "refresh-1"


async def test_portal_down_is_retry(hass, session) -> None:
    session.add("POST", TOKEN_URL, FakeResponse(status=503, text="down"))
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_unload(hass, session) -> None:
    session.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload(2)))
    session.add("POST", GRAPHQL_URL, FakeResponse(json_data=status_payload()))
    entry = make_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_reload_uses_the_rotated_token_from_the_entry(hass, session) -> None:
    session.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload(2)), FakeResponse(json_data=token_payload(3)))
    session.add("POST", GRAPHQL_URL, FakeResponse(json_data=status_payload()), FakeResponse(json_data=status_payload()))
    entry = make_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    sent = [c["data"]["refresh_token"] for c in session.calls_to(TOKEN_URL)]
    assert sent == ["refresh-1", "refresh-2"]  # never the spent one again
    assert entry.data[CONF_REFRESH_TOKEN] == "refresh-3"
