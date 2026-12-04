"""Unit tests for the login, token rotation and parsing in api.py."""
from __future__ import annotations

import asyncio
import base64
import hashlib
from datetime import date

import pytest

from custom_components.hollandsnieuwe.api import (
    HollandsnieuweApiClient,
    HollandsnieuweApiError,
    HollandsnieuweAuthError,
    HollandsnieuweInvalidCode,
    HollandsnieuweLogin,
    MfaChoice,
    TokenManager,
    TokenSet,
    parse_subscription,
    subscription_label,
)
from custom_components.hollandsnieuwe.const import AUTH_URL, GRAPHQL_URL, TOKEN_URL

from .fakes import (
    CODE_ACTION,
    CODE_PAGE,
    LOGIN_ACTION,
    LOGIN_PAGE,
    LOGIN_PAGE_ERROR,
    MASKED,
    MFA_ACTION,
    MFA_PAGE,
    REDIRECT_WITH_CODE,
    FakeResponse,
    FakeSession,
    status_payload,
    subscription,
    token_payload,
)

TODAY = date(2026, 12, 4)


def login_session(*, code_pages: tuple[FakeResponse, ...] = ()) -> FakeSession:
    s = FakeSession()
    s.add("GET", AUTH_URL, FakeResponse(text=LOGIN_PAGE))
    s.add("POST", LOGIN_ACTION, FakeResponse(text=MFA_PAGE))
    s.add("POST", MFA_ACTION, FakeResponse(text=CODE_PAGE))
    s.add(
        "POST",
        CODE_ACTION,
        *code_pages,
        FakeResponse(status=302, headers={"Location": REDIRECT_WITH_CODE}),
    )
    s.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload()))
    return s


# ------------------------------------------------------------------ login


async def test_full_login_with_sms() -> None:
    s = login_session()
    login = HollandsnieuweLogin(s)

    choice = await login.async_submit_password("user@example.com", "hunter2")
    assert choice == MfaChoice(phones=[MASKED], email=True)
    await login.async_send_code("SMS", MASKED)
    token = await login.async_submit_code(" 123456 ")

    assert token == TokenSet("refresh-1", "access-1", 300.0)
    query = s.auth_query()
    assert query["scope"] == ["openid offline_access"]
    assert query["response_mode"] == ["query"]
    pw_post = s.calls_to(LOGIN_ACTION)[0]["data"]
    assert pw_post == {"credentialId": "", "username": "user@example.com", "password": "hunter2"}
    assert s.calls_to(MFA_ACTION)[0]["data"] == {"selectedMethod": "SMS", "selectedPhone": MASKED}
    assert s.calls_to(CODE_ACTION)[0]["data"] == {"code": "123456"}
    # The final redirect is never followed: the code is read from Location.
    assert all(c.get("allow_redirects") is False for c in s.calls if "login-actions" in c["url"])
    # PKCE: the verifier sent to the token endpoint matches the challenge sent first.
    exchange = s.calls_to(TOKEN_URL)[0]["data"]
    assert exchange["code"] == "AUTHCODE"
    digest = hashlib.sha256(exchange["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == query["code_challenge"][0]


async def test_email_method_posts_email() -> None:
    s = login_session()
    login = HollandsnieuweLogin(s)
    await login.async_submit_password("user@example.com", "pw")
    await login.async_send_code("EMAIL")
    assert s.calls_to(MFA_ACTION)[0]["data"]["selectedMethod"] == "EMAIL"


async def test_wrong_password_raises_auth_error() -> None:
    s = FakeSession()
    s.add("GET", AUTH_URL, FakeResponse(text=LOGIN_PAGE))
    s.add("POST", LOGIN_ACTION, FakeResponse(text=LOGIN_PAGE_ERROR))
    with pytest.raises(HollandsnieuweAuthError):
        await HollandsnieuweLogin(s).async_submit_password("user@example.com", "wrong")


async def test_wrong_code_can_be_retried() -> None:
    s = login_session(code_pages=(FakeResponse(text=CODE_PAGE),))
    login = HollandsnieuweLogin(s)
    await login.async_submit_password("user@example.com", "pw")
    await login.async_send_code("SMS", MASKED)
    with pytest.raises(HollandsnieuweInvalidCode):
        await login.async_submit_code("000000")
    assert (await login.async_submit_code("123456")).refresh_token == "refresh-1"


async def test_login_without_offline_access_fails_loudly() -> None:
    s = login_session()
    s._queues[("POST", TOKEN_URL)].clear()
    s.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload(scope="openid profile email")))
    login = HollandsnieuweLogin(s)
    await login.async_submit_password("user@example.com", "pw")
    await login.async_send_code("SMS", MASKED)
    with pytest.raises(HollandsnieuweApiError, match="offline"):
        await login.async_submit_code("123456")


async def test_login_page_without_form_is_api_error() -> None:
    s = FakeSession()
    s.add("GET", AUTH_URL, FakeResponse(text="<html>maintenance</html>"))
    with pytest.raises(HollandsnieuweApiError):
        await HollandsnieuweLogin(s).async_submit_password("u", "p")


# ------------------------------------------------------------------ tokens


async def test_refresh_rotates_and_persists_before_use() -> None:
    s = FakeSession()
    s.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload(2)))
    stored: list[str] = []
    tm = TokenManager(s, lambda: "refresh-1", stored.append)

    assert await tm.async_get_access_token() == "access-2"
    assert stored == ["refresh-2"]
    assert s.calls_to(TOKEN_URL)[0]["data"]["refresh_token"] == "refresh-1"
    # Cached: no second refresh while the access token is valid.
    assert await tm.async_get_access_token() == "access-2"
    assert len(s.calls_to(TOKEN_URL)) == 1


async def test_next_refresh_uses_the_rotated_token() -> None:
    s = FakeSession()
    s.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload(2)), FakeResponse(json_data=token_payload(3)))
    stored: list[str] = ["refresh-1"]
    tm = TokenManager(s, lambda: stored[-1], stored.append)
    await tm.async_get_access_token()
    tm.invalidate_access_token()
    await tm.async_get_access_token()
    sent = [c["data"]["refresh_token"] for c in s.calls_to(TOKEN_URL)]
    assert sent == ["refresh-1", "refresh-2"]  # never a spent token twice
    assert stored == ["refresh-1", "refresh-2", "refresh-3"]


async def test_concurrent_callers_refresh_once() -> None:
    s = FakeSession()
    s.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload(2)))
    tm = TokenManager(s, lambda: "refresh-1", lambda t: None)
    results = await asyncio.gather(*(tm.async_get_access_token() for _ in range(5)))
    assert results == ["access-2"] * 5
    assert len(s.calls_to(TOKEN_URL)) == 1


async def test_invalid_grant_is_auth_error_and_nothing_stored() -> None:
    s = FakeSession()
    s.add(
        "POST",
        TOKEN_URL,
        FakeResponse(status=400, json_data={"error": "invalid_grant", "error_description": "Session not active"}),
    )
    stored: list[str] = []
    with pytest.raises(HollandsnieuweAuthError):
        await TokenManager(s, lambda: "refresh-1", stored.append).async_get_access_token()
    assert stored == []


async def test_server_error_on_refresh_is_api_error() -> None:
    s = FakeSession()
    s.add("POST", TOKEN_URL, FakeResponse(status=503, text="down"))
    with pytest.raises(HollandsnieuweApiError):
        await TokenManager(s, lambda: "refresh-1", lambda t: None).async_get_access_token()


# ------------------------------------------------------------------ data


def test_parse_subscription_values() -> None:
    v = parse_subscription(subscription(), TODAY)
    assert v["remaining_mb"] == 24974
    assert v["bundle_size_mb"] == 25000
    assert v["data_percentage"] == 99.9
    assert v["data_used_mb"] == 27
    assert v["voice_used_min"] == 12
    assert v["sms_used"] == 1
    assert v["bundle_refresh_date"] == date(2027, 1, 3)
    assert v["days_to_bundle_refresh"] == 30
    assert v["contract_end_date"] == date(2028, 12, 3)
    assert v["bundle_name"] == "Sim Only 20000"
    assert [b["type"] for b in v["buckets"]] == ["MONTHLY_CASH", "COMBI_CASH"]


def test_parse_subscription_tolerates_missing_parts() -> None:
    v = parse_subscription({"id": "1", "__typename": "MobileSubscription"}, TODAY)
    assert v["remaining_mb"] is None
    assert v["data_percentage"] is None
    assert v["bundle_refresh_date"] is None
    assert v["days_to_bundle_refresh"] is None
    assert v["buckets"] == []


def test_refresh_date_falls_back_to_bucket_validity() -> None:
    item = subscription()
    item["usage"] = None
    assert parse_subscription(item, TODAY)["bundle_refresh_date"] == date(2027, 1, 3)


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("Robin Example", "Robin"),
        ("Robin", "Robin"),
        ("  ", None),
        (None, None),
        ("robin@example.com", None),
        ("1234567 Line", None),
    ],
)
def test_subscription_label_is_first_name_only(name, label) -> None:
    assert subscription_label(name) == label


def api_client(s: FakeSession) -> HollandsnieuweApiClient:
    s.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload(2)), FakeResponse(json_data=token_payload(3)))
    return HollandsnieuweApiClient(s, TokenManager(s, lambda: "refresh-1", lambda t: None), "uuid-1")


async def test_get_status_sends_required_headers_and_skips_other_types() -> None:
    s = FakeSession()
    other = {"__typename": "InternetSubscription", "id": "999"}
    s.add("POST", GRAPHQL_URL, FakeResponse(json_data=status_payload(subscription(), other)))
    result = await api_client(s).async_get_status(TODAY)
    assert list(result) == ["100000001"]
    assert result["100000001"]["label"] == "Robin"
    headers = s.calls_to(GRAPHQL_URL)[0]["headers"]
    assert headers["Authorization"] == "Bearer access-2"
    assert headers["X-Client-Id"] == "uuid-1"
    assert headers["X-Client-Name"] == "my"
    assert headers["X-Client-Version"]


async def test_get_status_retries_once_on_401() -> None:
    s = FakeSession()
    s.add("POST", GRAPHQL_URL, FakeResponse(status=401, text=""), FakeResponse(json_data=status_payload()))
    result = await api_client(s).async_get_status(TODAY)
    assert "100000001" in result
    assert [c["headers"]["Authorization"] for c in s.calls_to(GRAPHQL_URL)] == [
        "Bearer access-2",
        "Bearer access-3",
    ]


async def test_get_status_graphql_error_is_api_error() -> None:
    s = FakeSession()
    s.add(
        "POST",
        GRAPHQL_URL,
        FakeResponse(json_data={"errors": [{"message": "x", "extensions": {"code": "REQUIREDHEADER"}}]}),
    )
    with pytest.raises(HollandsnieuweApiError, match="REQUIREDHEADER"):
        await api_client(s).async_get_status(TODAY)


async def test_get_status_bad_shape_is_api_error() -> None:
    s = FakeSession()
    s.add("POST", GRAPHQL_URL, FakeResponse(json_data={"data": {"me": None}}))
    with pytest.raises(HollandsnieuweApiError):
        await api_client(s).async_get_status(TODAY)


async def test_cancelled_caller_does_not_lose_the_rotated_token() -> None:
    """HA cancels polls on reload/shutdown; the persist must still happen."""
    gate = asyncio.Event()
    s = FakeSession()
    s.add("POST", TOKEN_URL, FakeResponse(json_data=token_payload(2), gate=gate))
    stored: list[str] = ["refresh-1"]
    tm = TokenManager(s, lambda: stored[-1], stored.append)

    caller = asyncio.ensure_future(tm.async_get_access_token())
    await asyncio.sleep(0)
    caller.cancel()  # mid-request, after Keycloak has (notionally) rotated
    with pytest.raises(asyncio.CancelledError):
        await caller
    gate.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert stored[-1] == "refresh-2"
    # A later caller (e.g. the next setup) reuses the result: no second refresh.
    assert await tm.async_get_access_token() == "access-2"
    assert len(s.calls_to(TOKEN_URL)) == 1


async def test_seeded_access_token_spares_a_rotation() -> None:
    s = FakeSession()
    tm = TokenManager(s, lambda: "refresh-1", lambda t: None)
    tm.seed(TokenSet("refresh-1", "access-1", 300))
    assert await tm.async_get_access_token() == "access-1"
    assert s.calls == []


async def test_redirect_elsewhere_is_api_error_not_wrong_password() -> None:
    s = FakeSession()
    s.add("GET", AUTH_URL, FakeResponse(text=LOGIN_PAGE))
    s.add(
        "POST",
        LOGIN_ACTION,
        FakeResponse(status=302, headers={"Location": "https://login.example.invalid/required-action"}),
    )
    with pytest.raises(HollandsnieuweApiError, match="website"):
        await HollandsnieuweLogin(s).async_submit_password("u", "p")


async def test_token_endpoint_5xx_is_api_error() -> None:
    s = login_session()
    s._queues[("POST", TOKEN_URL)].clear()
    s.add("POST", TOKEN_URL, FakeResponse(status=502, text="bad gateway"))
    login = HollandsnieuweLogin(s)
    await login.async_submit_password("u", "p")
    await login.async_send_code("EMAIL")
    with pytest.raises(HollandsnieuweApiError):
        await login.async_submit_code("1")


def test_boundary_day_picks_the_new_period() -> None:
    item = subscription()
    old = item["usage"]["overview"]["usagePeriodSummaries"][0]
    new = {
        "datePeriod": {"startDate": "2027-01-03", "endDate": "2027-02-03"},
        "totals": {"totalData": {"units": 0}, "totalSms": {"units": 0}, "totalVoice": {"units": 0}},
    }
    item["usage"]["overview"]["usagePeriodSummaries"] = [new, old]
    v = parse_subscription(item, date(2027, 1, 3))
    assert v["bundle_refresh_date"] == date(2027, 2, 3)
    assert v["data_used_mb"] == 0


def test_stale_period_gives_no_negative_days() -> None:
    v = parse_subscription(subscription(), date(2027, 3, 1))
    assert v["days_to_bundle_refresh"] is None


def test_non_list_summaries_do_not_crash() -> None:
    item = subscription()
    item["usage"]["overview"]["usagePeriodSummaries"] = {"oops": 1}
    assert parse_subscription(item, TODAY)["data_used_mb"] is None
