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
_TOKEN_MANAGERS = f"{DOMAIN}_token_managers"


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

    # One manager per entry for the life of HA, not per setup: a reload or a reauth
    # reload then joins a refresh still in flight from before, instead of racing it
    # with a token that refresh is about to spend. The token itself is always read
    # from the entry, so a reauth's new token is picked up.
    managers: dict[str, TokenManager] = hass.data.setdefault(_TOKEN_MANAGERS, {})
    tokens = managers.get(entry.entry_id)
    if tokens is None:
        tokens = managers[entry.entry_id] = TokenManager(
            session, lambda: entry.data[CONF_REFRESH_TOKEN], _store_refresh_token
        )
    else:
        tokens.invalidate_access_token()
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


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the entry's token manager when the entry is deleted."""
    hass.data.get(_TOKEN_MANAGERS, {}).pop(entry.entry_id, None)
