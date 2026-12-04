"""A tiny fake aiohttp session plus synthetic portal fixtures.

aioresponses does not support the aiohttp version Home Assistant pins, and the
client only uses `session.get/post(...)` as async context managers with
`.status`, `.headers`, `.text()` and `.json()`, so faking that directly is
simpler and sturdier.

Every fixture here is synthetic: invented ids, names and numbers shaped like the
real responses. Nothing is copied from a live account.
"""
from __future__ import annotations

import asyncio
import json
import urllib.parse as urlparse
from collections import deque
from typing import Any

LOGIN_ACTION = "https://login.example.invalid/login-actions/password?session_code=abc&execution=1"
MFA_ACTION = "https://login.example.invalid/login-actions/mfa?session_code=def&execution=2"
CODE_ACTION = "https://login.example.invalid/login-actions/otp?session_code=ghi&execution=3"
MASKED = "06****0000"

LOGIN_PAGE = f"""<html><body>
<form id="kc-form-login" action="{LOGIN_ACTION.replace('&', '&amp;')}" method="post">
  <input type="text" id="username" name="username">
  <input type="password" id="password" name="password">
  <button type="button" id="password-show-password"></button>
  <input type="hidden" id="id-hidden-input" name="credentialId" value="">
  <button type="submit" id="kc-login" name="login">inloggen</button>
</form></body></html>"""

LOGIN_PAGE_ERROR = LOGIN_PAGE.replace(
    "<form", '<span id="input-error-span-password">Ongeldige gegevens</span><form'
)

MFA_PAGE = f"""<html><body>
<form id="kc-form-mfa" action="{MFA_ACTION.replace('&', '&amp;')}" method="post">
  <input type="hidden" id="selectedMethod" name="selectedMethod" value="SMS">
  <input type="radio" id="phone_0" name="selectedPhone" value="{MASKED}" checked>
  <input type="submit" value="doorgaan" id="send-code"/>
  <button id="reset-login" type="button">terug</button>
  <button id="send-via-email">stuur een code via e-mail</button>
</form></body></html>"""

CODE_PAGE = f"""<html><body>
<form id="kc-form-otp" action="{CODE_ACTION.replace('&', '&amp;')}" method="post">
  <input type="text" id="code" name="code">
  <input type="submit" id="submit-button">
  <button type="submit" name="back" id="back-button">vorige</button>
  <button type="submit" name="resend" id="resend-button">stuur een nieuwe code</button>
</form></body></html>"""

REDIRECT_WITH_CODE = "https://www.hollandsnieuwe.nl/mijn-hollandsnieuwe?state=x&code=AUTHCODE"


def token_payload(n: int = 1, *, scope: str = "openid profile offline_access email") -> dict:
    return {
        "access_token": f"access-{n}",
        "expires_in": 300,
        "refresh_expires_in": 7776000,
        "refresh_token": f"refresh-{n}",
        "token_type": "Bearer",
        "scope": scope,
    }


def subscription(
    sub_id: str = "100000001",
    name: str = "Robin Example",
    *,
    bundle_left: float = 20000,
    combi_left: float = 4974,
) -> dict:
    return {
        "__typename": "MobileSubscription",
        "id": sub_id,
        "name": name,
        "balance": {
            "buckets": [
                {
                    "type": "MONTHLY_CASH",
                    "validFor": {
                        "startDateTime": "2026-08-06T00:00:00+02:00",
                        "endDateTime": "2027-01-03T00:00:00+01:00",
                    },
                    "reservedAmount": {"amount": 28, "units": 20000},
                    "amount": {"amount": 27.9, "units": bundle_left},
                },
                {
                    "type": "COMBI_CASH",
                    "validFor": {
                        "startDateTime": "2026-12-03T00:00:00+01:00",
                        "endDateTime": "2027-01-03T00:00:00+01:00",
                    },
                    "reservedAmount": {"amount": 50, "units": 5000},
                    "amount": {"amount": 49.7, "units": combi_left},
                },
            ]
        },
        "subscription": {
            "contract": {"period": {"startDate": "2026-12-03", "endDate": "2028-12-03"}},
            "bundle2": {"description": "Sim Only 20000", "units": 20000},
        },
        "usage": {
            "overview": {
                "usagePeriodSummaries": [
                    {
                        "datePeriod": {"startDate": "2026-12-03", "endDate": "2027-01-03"},
                        "totals": {
                            "totalData": {"units": 27},
                            "totalSms": {"units": 1},
                            "totalVoice": {"units": 12},
                        },
                    }
                ]
            }
        },
    }


def status_payload(*items: dict) -> dict:
    return {"data": {"me": {"subscriptions2": {"items": list(items) or [subscription()]}}}}


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        text: str | None = None,
        json_data: Any = None,
        headers: dict[str, str] | None = None,
        raises: BaseException | None = None,
        gate: "asyncio.Event | None" = None,
    ) -> None:
        self._gate = gate
        self.status = status
        self.headers = headers or {}
        self._text = text if text is not None else ("" if json_data is None else json.dumps(json_data))
        self._raises = raises

    async def __aenter__(self) -> FakeResponse:
        if self._gate is not None:
            await self._gate.wait()  # lets a test cancel the caller mid-request
        if self._raises is not None:
            raise self._raises
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def text(self) -> str:
        return self._text

    async def json(self, content_type: str | None = None) -> Any:
        return json.loads(self._text)


class FakeSession:
    """Queues responses per (METHOD, url-without-query) and records every call."""

    def __init__(self) -> None:
        self._queues: dict[tuple[str, str], deque[FakeResponse]] = {}
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    @staticmethod
    def _key(method: str, url: str) -> tuple[str, str]:
        return method, url.split("?", 1)[0]

    def add(self, method: str, url: str, *responses: FakeResponse) -> None:
        self._queues.setdefault(self._key(method, url), deque()).extend(responses)

    def _take(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        queue = self._queues.get(self._key(method, url))
        if not queue:
            raise AssertionError(f"unexpected {method} {url}")
        return queue.popleft()

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._take("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._take("POST", url, **kwargs)

    async def close(self) -> None:
        self.closed = True

    def calls_to(self, url: str) -> list[dict[str, Any]]:
        base = url.split("?", 1)[0]
        return [c for c in self.calls if c["url"].split("?", 1)[0] == base]

    def auth_query(self) -> dict[str, list[str]]:
        get = next(c for c in self.calls if c["method"] == "GET")
        return urlparse.parse_qs(urlparse.urlparse(get["url"]).query)
