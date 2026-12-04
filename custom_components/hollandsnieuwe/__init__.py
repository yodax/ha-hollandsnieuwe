"""The Hollandsnieuwe integration."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import HollandsnieuweApiClient, TokenManager
from .const import CONF_CLIENT_UUID, CONF_REFRESH_TOKEN, DOMAIN
from .coordinator import HollandsnieuweCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one Hollandsnieuwe login (all its mobile subscriptions)."""
    session = async_get_clientsession(hass)

    @callback
    def _store_refresh_token(token: str) -> None:
        # Keycloak rotates the refresh token on every use and revokes the session
        # if a spent one is presented again, so the new one must replace the old in
        # the entry at once. No update listener is registered: this does not reload.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_REFRESH_TOKEN: token}
        )

    tokens = TokenManager(session, entry.data[CONF_REFRESH_TOKEN], _store_refresh_token)
    client = HollandsnieuweApiClient(session, tokens, entry.data[CONF_CLIENT_UUID])
    coordinator = HollandsnieuweCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unloaded
