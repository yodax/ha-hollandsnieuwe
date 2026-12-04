# Hollandsnieuwe

Custom Home Assistant integration reporting Hollandsnieuwe (Dutch mobile provider)
subscription status — data remaining (MB and %), bundle size, usage this period,
bundle refresh date/days, contract end date — for every mobile subscription on a
Mijn Hollandsnieuwe login. Talks to the customer portal's own Keycloak login
(`login.hollandsnieuwe.nl`) and GraphQL API (`www.hollandsnieuwe.nl/graphql`).
Distributed via HACS (custom repository).

**This repository is public.** Everything committed here, including commit messages, is
permanent: GitHub keeps force-pushed content reachable by SHA. This file holds only
generic development rules. Anything about the maintainer's own setup (hosts, paths,
accounts, deploy) lives in the gitignored `CLAUDE.local.md`, which Claude Code also loads.

## Privacy: never commit
- Credentials, tokens, cookies, account or customer numbers, IBANs.
- Real names, addresses, phone numbers, email addresses, balances or any figure taken
  from a live account. That includes a config-entry title or entity_id built from an
  account's email. Title entries from something non-identifying.
- Raw API responses. Sanitize by hand into `tests/fakes.py` first. The portal's `me`
  object returns address, birth date, SIM PUK code and a masked IBAN; the integration's
  query deliberately requests none of those. Don't add fields you don't need.
- Private IPs, hostnames, filesystem paths or deploy tooling of any one installation.

## Leak guard
`.githooks/` blocks staged content and commit messages that match generic patterns (in
`leakcheck.py`) or identity patterns (kept outside the repo; see the hook header).
Enable it once per clone with `git config core.hooksPath .githooks` and test it with
`.githooks/test-pre-commit.sh`. Never bypass it with `SKIP_LEAK_CHECK=1` to get a commit
through. If it fires, the string should not be committed.

## Development
```bash
uv venv -p 3.14 .venv && uv pip install -p .venv/bin/python -r requirements_test.txt
.venv/bin/python -m pytest tests -q
```
Tests use a hand-rolled `FakeSession` (`tests/fakes.py`); aioresponses does not support
the aiohttp version HA pins. `tests/test_init.py` drives the real `async_setup_entry`
with only the HTTP layer faked, and asserts that no entity_id or friendly name carries
the login, a surname or the portal's subscription id.

## Authentication (the part that is easy to break)
- **Keycloak, public PKCE client `hn-web-client`.** The portal's SPA uses
  `response_mode=fragment`; this integration uses `response_mode=query` so the
  authorization code arrives in the `Location` header of the final redirect, which is
  never followed (`allow_redirects=False` on every form post).
- **Every login needs a one-time code.** After the password, Keycloak shows
  `kc-form-mfa`: hidden `selectedMethod` (`SMS`, or `EMAIL` — the e-mail button sets it
  with JS), radio `selectedPhone` with masked numbers. Then a form with input `code`.
  A wrong password returns the login form again; a wrong code returns the code form
  again. The config flow is therefore user → method → code.
- **`scope=openid offline_access` is load-bearing.** The browser session's refresh
  token lives 30 minutes (idle); the offline token lives 90 days and the window slides
  on every refresh (`refresh_expires_in` 7776000). Without it every HA downtime longer
  than 30 minutes would need a new code. `async_submit_code` refuses a token response
  whose scope lacks `offline_access`.
- **Refresh tokens rotate, and reuse revokes the session.** Presenting a spent refresh
  token answers `invalid_grant` ("Maximum allowed refresh token reuse exceeded") and
  kills the offline session itself — the next valid token is dead too. Hence:
  `TokenManager` serialises refreshes with a lock and hands every new token to
  `on_refresh_token` (which writes it into the config entry) *before* using it; the
  config flow stores the token rotated by its title lookup, not the original. Never run
  a second client (a script, a second HA instance) on the same entry's token.
- **Cancellation and reloads.** HA cancels a poll on reload, reauth and shutdown. The
  refresh-and-persist runs as its own task that callers await through
  `asyncio.shield()`, so a cancelled caller never loses a rotated token
  (`test_cancelled_caller_does_not_lose_the_rotated_token`). One `TokenManager` per
  entry lives in `hass.data` for the life of HA and reads the refresh token from the
  entry at refresh time, so a reload joins an in-flight refresh instead of racing it.
- The config flow seeds the access token from the code exchange, so its title lookup
  needs no refresh (and no rotation a timeout could lose).
- **Residual, accepted:** a refresh response lost in transit after Keycloak rotated
  (timeout) is unrecoverable, and HA writes entry data with a ~1 s delay, so a hard
  kill in that window keeps the spent token. Both end in a reauth (new code).
- A dead session surfaces as `ConfigEntryAuthFailed` → HA's reauth flow (password +
  new code). The password is never stored; the entry holds `username`,
  `refresh_token` and `client_uuid`.

## The API
- `POST https://www.hollandsnieuwe.nl/graphql`, `Authorization: Bearer <access>`, plus
  required headers `X-Client-Id` (any unique id; one random UUID per entry),
  `X-Client-Name: my`, `X-Client-Version` (the SPA's version; not validated beyond
  presence as far as observed). Missing headers answer 400 `REQUIREDHEADER`.
  Introspection is disabled; field names come from the SPA's own queries.
- `api.STATUS_QUERY` reads, per `MobileSubscription`: `balance.buckets` (data
  allowances in MB: `reservedAmount.units` = size, `amount.units` = left; observed
  types `MONTHLY_CASH` = the bundle, `COMBI_CASH` = an extra allowance consumed first),
  `usage.overview.usagePeriodSummaries` (period dates and data/voice/SMS used),
  `subscription.contract.period.endDate`, `subscription.bundle2.description`.
- Totals sum every bucket so an unknown future bucket type still counts; the split is
  the `buckets` attribute on the data-remaining sensor. Calls and SMS have no allowance
  on the observed bundle, so usage (not remaining) is reported for them.

## Naming and privacy in HA
- One config entry per login; one device per mobile subscription
  (`identifiers = (DOMAIN, subscription id)`), named `Hollandsnieuwe <first name>`.
  The portal fills a subscription's `name` with the holder's full name;
  `subscription_label()` keeps the first word only and rejects anything with `@` or a
  run of digits. Entry title: `Hollandsnieuwe <first names>`, never the username.
- `unique_id` of the entry is the lowercased username (invisible; blocks duplicates).

## Release
Bump `version` in `custom_components/hollandsnieuwe/manifest.json`, push, then
`gh release create vX.Y.Z` — the Validate workflow's `manifest-version` job checks the
tag equals `v` + manifest version (detective: on red, delete release and tag, fix,
re-cut). CI has no schedule (GitHub disables scheduled workflows after 60 idle days), so
act on every push's run result.
