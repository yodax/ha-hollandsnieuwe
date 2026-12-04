"""Constants for the Hollandsnieuwe integration."""
from datetime import timedelta

DOMAIN = "hollandsnieuwe"

# Keycloak realm behind https://www.hollandsnieuwe.nl/mijn-hollandsnieuwe. The client
# is the portal's own public (secretless) PKCE client; its id and redirect URI are read
# from the portal's login redirect, not secrets.
AUTH_BASE = "https://login.hollandsnieuwe.nl/realms/hollandsnieuwe/protocol/openid-connect"
AUTH_URL = f"{AUTH_BASE}/auth"
TOKEN_URL = f"{AUTH_BASE}/token"
CLIENT_ID = "hn-web-client"
REDIRECT_URI = "https://www.hollandsnieuwe.nl/mijn-hollandsnieuwe"
# offline_access turns the login into a Keycloak *offline* session: a refresh token
# that survives for 90 days of inactivity (sliding) instead of the browser session's
# 30 minutes. That is what lets the integration poll without asking for a new SMS
# code every half hour. See CLAUDE.md "Authentication".
SCOPE = "openid offline_access"

GRAPHQL_URL = "https://www.hollandsnieuwe.nl/graphql"
# The GraphQL gateway rejects requests without these headers. X-Client-Id must be a
# unique identifier per client; one random UUID per config entry is stored in the entry.
CLIENT_NAME = "my"
CLIENT_VERSION = "11.56.2"

CONF_REFRESH_TOKEN = "refresh_token"
CONF_CLIENT_UUID = "client_uuid"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_METHOD = "method"
CONF_CODE = "code"

METHOD_EMAIL = "EMAIL"
METHOD_SMS = "SMS"

DEFAULT_SCAN_INTERVAL = timedelta(hours=1)
# Phase shift applied once per install to the first scheduled poll; see poll_jitter().
MAX_POLL_JITTER = timedelta(minutes=15)

# Access tokens live 5 minutes; refresh this long before expiry.
TOKEN_EXPIRY_MARGIN = 30

DEFAULT_ACCOUNT_NAME = "Hollandsnieuwe"
