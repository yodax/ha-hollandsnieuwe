"""Client for the Hollandsnieuwe customer portal (Keycloak login + GraphQL).

Three pieces, each with one job:

* `HollandsnieuweLogin`: the interactive login a config flow walks through:
  password, then a one-time code by SMS or e-mail, then an authorization-code
  exchange for an *offline* refresh token. It drives Keycloak's HTML forms with
  plain aiohttp; no browser. Holds a cookie jar for the duration of one flow.
* `TokenManager`: turns the stored refresh token into short-lived access tokens.
  Keycloak rotates refresh tokens and **revokes the whole session when an old one
  is reused**, so every new refresh token is handed to `on_refresh_token` before
  the access token is used, and refreshes are serialised by a lock.
* `HollandsnieuweApiClient`: the GraphQL query and its parsing into plain values.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import logging
import re
import secrets
import time
import urllib.parse as urlparse
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser
from typing import Any

import aiohttp

from .const import (
    AUTH_URL,
    CLIENT_ID,
    CLIENT_NAME,
    CLIENT_VERSION,
    GRAPHQL_URL,
    METHOD_EMAIL,
    METHOD_SMS,
    REDIRECT_URI,
    SCOPE,
    TOKEN_EXPIRY_MARGIN,
    TOKEN_URL,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class HollandsnieuweError(Exception):
    """Base error."""


class HollandsnieuweApiError(HollandsnieuweError):
    """The portal answered with something this client does not understand."""


class HollandsnieuweAuthError(HollandsnieuweError):
    """Credentials, code or refresh token rejected: a new login is needed."""


class HollandsnieuweInvalidCode(HollandsnieuweError):
    """The one-time code was wrong or expired; the same login may retry."""


# --------------------------------------------------------------------------- login


@dataclass
class _Form:
    form_id: str | None
    action: str
    inputs: list[dict[str, str | None]] = field(default_factory=list)

    def hidden(self) -> dict[str, str]:
        return {
            i["name"]: i.get("value") or ""
            for i in self.inputs
            if i.get("name") and i.get("type") == "hidden"
        }

    def has_input(self, name: str) -> bool:
        return any(i.get("name") == name for i in self.inputs)

    def radios(self, name: str) -> list[str]:
        return [
            i.get("value") or ""
            for i in self.inputs
            if i.get("type") == "radio" and i.get("name") == name
        ]


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[_Form] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "form":
            self.forms.append(_Form(a.get("id"), html.unescape(a.get("action") or "")))
        elif tag in ("input", "button") and self.forms:
            self.forms[-1].inputs.append(a | {"tag": tag})


def parse_forms(body: str) -> list[_Form]:
    parser = _FormParser()
    parser.feed(body)
    return parser.forms


@dataclass(frozen=True)
class TokenSet:
    """What a completed login yields."""

    refresh_token: str
    access_token: str
    expires_in: float


@dataclass
class MfaChoice:
    """What the second login step offers: masked phone numbers and/or e-mail.

    The masked numbers ("06****1234") are only ever shown in the config-flow form;
    they are never stored, logged or used in a title.
    """

    phones: list[str]
    email: bool


class HollandsnieuweLogin:
    """One interactive login. Use a session with its own cookie jar."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._verifier = secrets.token_urlsafe(48)
        self._form: _Form | None = None

    def _auth_url(self) -> str:
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(self._verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        query = {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            # query, not the portal's "fragment": the code then arrives in the
            # Location header of the final redirect, which is never followed.
            "response_mode": "query",
            "scope": SCOPE,
            "state": secrets.token_hex(8),
            "nonce": secrets.token_hex(8),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{AUTH_URL}?{urlparse.urlencode(query)}"

    async def _post_form(self, data: dict[str, str]) -> tuple[int, str, str]:
        assert self._form is not None
        async with self._session.post(
            self._form.action, data=data, allow_redirects=False, timeout=REQUEST_TIMEOUT
        ) as resp:
            return resp.status, resp.headers.get("Location", ""), await resp.text()

    @staticmethod
    def _pick(forms: list[_Form], *names: str) -> _Form | None:
        """The first form carrying one of `names` as an input (not just forms[0])."""
        return next((f for f in forms if any(f.has_input(n) for n in names)), None)

    async def async_submit_password(self, username: str, password: str) -> MfaChoice | TokenSet:
        """Step 1. Returns the MFA choice, or tokens if no MFA was asked."""
        async with self._session.get(self._auth_url(), timeout=REQUEST_TIMEOUT) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise HollandsnieuweApiError(f"login page answered {resp.status}")
        form = self._pick(parse_forms(body), "password")
        if form is None:
            raise HollandsnieuweApiError("login page has no password form")
        self._form = form

        status, location, body = await self._post_form(
            self._form.hidden() | {"username": username, "password": password}
        )
        if status == 302:
            return await self._async_exchange(location)
        forms = parse_forms(body)
        if self._pick(forms, "password"):
            raise HollandsnieuweAuthError("username or password rejected")
        if form := self._pick(forms, "code"):
            # MFA without a choice: the code has already been sent.
            self._form = form
            return MfaChoice(phones=[], email=False)
        form = self._pick(forms, "selectedMethod")
        if form is None:
            raise HollandsnieuweApiError(f"unexpected answer to the password step ({status})")
        self._form = form
        return MfaChoice(
            phones=form.radios("selectedPhone"),
            email=any(i.get("id") == "send-via-email" for i in form.inputs),
        )

    async def async_send_code(self, method: str, phone: str | None = None) -> None:
        """Step 2. Ask Keycloak to send the code by SMS (to `phone`) or e-mail."""
        if self._form is None or not self._form.has_input("selectedMethod"):
            raise HollandsnieuweApiError("no MFA choice pending")
        data = self._form.hidden()
        if method == METHOD_EMAIL:
            data["selectedMethod"] = METHOD_EMAIL
        else:
            data["selectedMethod"] = METHOD_SMS
            if phone is not None:
                data["selectedPhone"] = phone
        status, _location, body = await self._post_form(data)
        form = self._pick(parse_forms(body), "code") if status == 200 else None
        if form is None:
            raise HollandsnieuweApiError(f"code was not requested ({status})")
        self._form = form

    async def async_submit_code(self, code: str) -> TokenSet:
        """Step 3. Submit the code; returns the offline tokens."""
        if self._form is None or not self._form.has_input("code"):
            raise HollandsnieuweApiError("no code pending")
        status, location, body = await self._post_form(
            self._form.hidden() | {"code": code.strip()}
        )
        if status == 302:
            return await self._async_exchange(location)
        if form := self._pick(parse_forms(body), "code"):
            self._form = form
            raise HollandsnieuweInvalidCode("code rejected")
        if status >= 500:
            raise HollandsnieuweApiError(f"code step answered {status}")
        raise HollandsnieuweAuthError(f"login ended unexpectedly ({status})")

    async def _async_exchange(self, location: str) -> TokenSet:
        if not location.startswith(REDIRECT_URI):
            # e.g. a Keycloak required action (accept new terms, update password)
            # that only the portal itself can complete. Not a wrong password.
            raise HollandsnieuweApiError(
                "login needs an action on the website first; log in once at hollandsnieuwe.nl"
            )
        params = urlparse.parse_qs(urlparse.urlparse(location).query)
        if "code" not in params:
            raise HollandsnieuweAuthError(
                "login redirect carried no authorization code"
                + (f" ({params['error'][0]})" if "error" in params else "")
            )
        async with self._session.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": CLIENT_ID,
                "code": params["code"][0],
                "redirect_uri": REDIRECT_URI,
                "code_verifier": self._verifier,
            },
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            payload = await _json_or_empty(resp)
            status = resp.status
        if status in (400, 401):
            raise HollandsnieuweAuthError(f"token exchange rejected ({status})")
        if status != 200 or "refresh_token" not in payload or "access_token" not in payload:
            raise HollandsnieuweApiError(f"token exchange failed ({status})")
        if "offline_access" not in str(payload.get("scope", "")).split():
            # Without it the token dies after 30 idle minutes and every HA restart
            # longer than that would need a new SMS code. Fail loudly at setup.
            raise HollandsnieuweApiError("portal did not grant offline access")
        return TokenSet(
            refresh_token=payload["refresh_token"],
            access_token=payload["access_token"],
            expires_in=float(payload.get("expires_in", 300)),
        )


async def _json_or_empty(resp: aiohttp.ClientResponse) -> dict[str, Any]:
    try:
        data = await resp.json(content_type=None)
    except (ValueError, aiohttp.ContentTypeError):
        return {}
    return data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- tokens


class TokenManager:
    """Access tokens from a rotating offline refresh token.

    Two hazards, both of which would make it present a spent refresh token and so
    revoke the session (forcing a new SMS login):

    * **Cancellation.** HA cancels a poll on reload, reauth or shutdown. If that
      lands after Keycloak rotated the token but before the new one is persisted,
      the stored token is spent. So the refresh-and-persist runs as its own task
      and callers await it through `asyncio.shield()`: cancelling a caller never
      cancels the persist.
    * **Stale copies.** The refresh token is read through `get_refresh_token` at
      refresh time (in HA: from the config entry), never captured once, and one
      manager per entry outlives reloads, so a new setup joins an in-flight
      refresh instead of racing it with the old token.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        get_refresh_token: Callable[[], str],
        on_refresh_token: Callable[[str], None],
    ) -> None:
        self._session = session
        self._get_refresh_token = get_refresh_token
        self._on_refresh_token = on_refresh_token
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._pending: asyncio.Task[str] | None = None

    def seed(self, tokens: TokenSet) -> None:
        """Use the access token from a fresh login, sparing one rotation."""
        self._access_token = tokens.access_token
        self._expires_at = time.monotonic() + tokens.expires_in - TOKEN_EXPIRY_MARGIN

    async def async_get_access_token(self) -> str:
        if self._access_token and time.monotonic() < self._expires_at:
            return self._access_token
        if self._pending is None or self._pending.done():
            self._pending = asyncio.get_running_loop().create_task(self._async_refresh())
            # Retrieve the result even if every caller was cancelled, so a failure
            # is not reported as "Task exception was never retrieved".
            self._pending.add_done_callback(
                lambda t: t.cancelled() or t.exception()
            )
        return await asyncio.shield(self._pending)

    async def _async_refresh(self) -> str:
        async with self._session.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": CLIENT_ID,
                "refresh_token": self._get_refresh_token(),
            },
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            payload = await _json_or_empty(resp)
            status = resp.status
        if status in (400, 401) and payload.get("error") == "invalid_grant":
            self._access_token = None
            raise HollandsnieuweAuthError(
                f"refresh token rejected: {payload.get('error_description', 'invalid_grant')}"
            )
        if status != 200 or "access_token" not in payload or "refresh_token" not in payload:
            raise HollandsnieuweApiError(f"token refresh failed ({status})")
        # Persist the rotated token before anything else can fail: the old one is
        # now spent, and presenting it again revokes the session.
        self._on_refresh_token(payload["refresh_token"])
        self._access_token = payload["access_token"]
        self._expires_at = (
            time.monotonic() + float(payload.get("expires_in", 300)) - TOKEN_EXPIRY_MARGIN
        )
        return self._access_token

    def invalidate_access_token(self) -> None:
        self._access_token = None


# --------------------------------------------------------------------------- data

STATUS_QUERY = """
query hnStatus {
  me {
    subscriptions2 {
      items {
        __typename
        ... on MobileSubscription {
          id
          name
          balance {
            buckets {
              type
              validFor { startDateTime endDateTime }
              reservedAmount { amount units }
              amount { amount units }
            }
          }
          subscription {
            contract { period { startDate endDate } }
            bundle2 { description units }
          }
          usage {
            overview {
              usagePeriodSummaries {
                datePeriod { startDate endDate }
                totals {
                  totalData { units }
                  totalSms { units }
                  totalVoice { units }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


def _dig(obj: Any, *path: str | int) -> Any:
    for key in path:
        if isinstance(key, int):
            if not isinstance(obj, list) or len(obj) <= key:
                return None
        elif not isinstance(obj, dict):
            return None
        obj = obj[key] if isinstance(key, int) else obj.get(key)
    return obj


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).date() if "T" in value else date.fromisoformat(value)
    except ValueError:
        return None


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def parse_subscription(item: dict[str, Any], today: date) -> dict[str, Any]:
    """One MobileSubscription → flat sensor values.

    Balance buckets are data allowances in MB: `reservedAmount.units` is the size,
    `amount.units` what is left. Observed types: MONTHLY_CASH (the bundle) and
    COMBI_CASH (an extra allowance, used first). Totals sum every bucket so an
    unknown future type still counts; the per-bucket split is an attribute.
    """
    buckets = [b for b in (_dig(item, "balance", "buckets") or []) if isinstance(b, dict)]
    parsed = []
    for b in buckets:
        parsed.append(
            {
                "type": str(b.get("type") or "UNKNOWN"),
                "remaining_mb": _num(_dig(b, "amount", "units")),
                "size_mb": _num(_dig(b, "reservedAmount", "units")),
                "valid_until": _parse_date(_dig(b, "validFor", "endDateTime")),
            }
        )
    remaining = [p["remaining_mb"] for p in parsed if p["remaining_mb"] is not None]
    sizes = [p["size_mb"] for p in parsed if p["size_mb"] is not None]
    remaining_mb = sum(remaining) if remaining else None
    size_mb = sum(sizes) if sizes else None
    percentage = (
        round(remaining_mb / size_mb * 100, 1)
        if remaining_mb is not None and size_mb
        else None
    )

    summaries = _dig(item, "usage", "overview", "usagePeriodSummaries")
    if not isinstance(summaries, list):
        summaries = []
    # The current period: the latest one that has started. On a boundary day the
    # new period (starting today) wins over the one ending today.
    started = [
        (start, s)
        for s in summaries
        if (start := _parse_date(_dig(s, "datePeriod", "startDate"))) and start <= today
    ]
    current = max(started, key=lambda pair: pair[0])[1] if started else None
    refresh = _parse_date(_dig(current, "datePeriod", "endDate"))
    if refresh is None:
        ends = [p["valid_until"] for p in parsed if p["valid_until"]]
        refresh = min(ends) if ends else None

    return {
        "remaining_mb": remaining_mb,
        "bundle_size_mb": size_mb,
        "data_percentage": percentage,
        "data_used_mb": _num(_dig(current, "totals", "totalData", "units")),
        "voice_used_min": _num(_dig(current, "totals", "totalVoice", "units")),
        "sms_used": _num(_dig(current, "totals", "totalSms", "units")),
        "bundle_refresh_date": refresh,
        "days_to_bundle_refresh": (
            (refresh - today).days if refresh and refresh >= today else None
        ),
        "contract_end_date": _parse_date(
            _dig(item, "subscription", "contract", "period", "endDate")
        ),
        "bundle_name": _dig(item, "subscription", "bundle2", "description"),
        "buckets": [
            {
                "type": p["type"],
                "remaining_mb": p["remaining_mb"],
                "size_mb": p["size_mb"],
                "valid_until": p["valid_until"].isoformat() if p["valid_until"] else None,
            }
            for p in parsed
        ],
    }


def subscription_label(name: Any) -> str | None:
    """A display label from the subscription's name: its first word only.

    The portal fills `name` with the holder's full name; the surname is dropped so
    entity IDs and friendly names do not carry it. Never returns anything with "@".
    """
    if not isinstance(name, str):
        return None
    first = name.strip().split(" ")[0] if name.strip() else ""
    return first if first and "@" not in first and not re.search(r"\d{4}", first) else None


class HollandsnieuweApiClient:
    """GraphQL calls with a bearer token from `TokenManager`."""

    def __init__(
        self, session: aiohttp.ClientSession, tokens: TokenManager, client_uuid: str
    ) -> None:
        self._session = session
        self._tokens = tokens
        self._client_uuid = client_uuid

    async def _async_query(self, query: str, *, retry: bool = True) -> dict[str, Any]:
        token = await self._tokens.async_get_access_token()
        async with self._session.post(
            GRAPHQL_URL,
            json={"query": query},
            headers={
                "Authorization": f"Bearer {token}",
                "X-Client-Id": self._client_uuid,
                "X-Client-Name": CLIENT_NAME,
                "X-Client-Version": CLIENT_VERSION,
            },
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            status = resp.status
            payload = await _json_or_empty(resp)
        if status == 401 and retry:
            self._tokens.invalidate_access_token()
            return await self._async_query(query, retry=False)
        if status != 200:
            raise HollandsnieuweApiError(f"GraphQL answered {status}")
        if payload.get("errors") and not payload.get("data"):
            codes = {str(_dig(e, "extensions", "code")) for e in payload["errors"]}
            if "AUTH_NOT_AUTHENTICATED" in codes and retry:
                self._tokens.invalidate_access_token()
                return await self._async_query(query, retry=False)
            raise HollandsnieuweApiError(f"GraphQL errors: {sorted(codes)}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise HollandsnieuweApiError("GraphQL answer has no data")
        return data

    async def async_get_status(self, today: date) -> dict[str, dict[str, Any]]:
        """{subscription id: {"label": ..., **values}} for every mobile subscription."""
        data = await self._async_query(STATUS_QUERY)
        items = _dig(data, "me", "subscriptions2", "items")
        if not isinstance(items, list):
            raise HollandsnieuweApiError("unexpected response shape: no subscriptions")
        result: dict[str, dict[str, Any]] = {}
        for item in items:
            if not isinstance(item, dict) or item.get("__typename") != "MobileSubscription":
                continue
            sub_id = item.get("id")
            if not sub_id:
                continue
            result[str(sub_id)] = {
                "label": subscription_label(item.get("name")),
                **parse_subscription(item, today),
            }
        return result
