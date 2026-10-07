# Collection and API contract

This version collects observations, not live forecasts. All collected events have `forecast_ready=false`. There is no fallback numerical prediction when evidence is absent.

## Coverage

| Adapter | Implemented fields | Not implemented |
| --- | --- | --- |
| MLB StatsAPI schedule | Provider game/team IDs, home/away, game number if present, season/phase, scheduled time, lifecycle, scores, venue, probable pitchers if supplied | Confirmed lineups, detailed boxscores, player form, bullpen workload, injuries, weather, market prices |
| ESPN NBA/WNBA scoreboard | League-scoped game/team IDs, home/away, season/phase, scheduled time, lifecycle, scores, period, clock, venue | Rosters, injuries, rotation minutes, advanced stats, player distributions, prices |

These are public endpoints without an asserted SLA or verified commercial rights. League-specific routing prevents requesting WNBA events through the NBA endpoint. Cross-provider market identity mappings are not yet implemented. A probable pitcher is never labelled confirmed. Unknown game numbers and scores stay null; actual zero scores remain zero.

## Observation history

Each collection stores the provider, adapter version, query, requested/observed UTC times, normalized events, rejected-row count and original parsed JSON in an immutable local record. `published_at=null` means publication time was not provided. `availability_basis=first_local_observation` does not claim historical pregame availability. Raw responses and local SQLite databases are excluded from source control.

`GET /api/slate` reads saved data; it does not fetch or manufacture games. Optional `as_of` selects only observations at or before the UTC cutoff. Later corrections cannot enter earlier views. A failed refresh may retain the previous successful snapshot but marks it stale, exposes the latest failure, and replaces event lifecycle with `unknown` plus `last_known_status`. Treat scores in a stale snapshot as last observed, not current. TTL expiration also marks snapshots stale.

States distinguish `not_collected`, `disabled`, `ok`, `empty`, `partial`, `stale`, `not_found`, `rate_limited`, `unavailable`, and `schema_invalid`. An outage is not an empty schedule. An explicit successful empty schedule does supersede an older nonempty schedule.

## Routes

All API routes use the configured bearer token. Without a configured token the server must stay loopback-only; this is a local development mode, not deployed authentication.

- `GET /api/health`: service capability flags; network enabled does not imply provider availability.
- `GET /api/providers`: adapter coverage/rights and redacted configuration.
- `GET /api/slate?league=NBA&date=2026-10-06`: saved slate; optional URL-encoded `as_of` timestamp.
- `POST /api/collections`: `{ "idempotency_key": "nba-2026-10-06-refresh-1", "league": "NBA", "date": "2026-10-06" }`.
- `GET /api/jobs/{id}`: durable job lifecycle. Successful processing of a failed collection still completes the job: inspect collection/slate status for provider success.
- `POST /api/jobs`: existing synthetic forecast packet queue.
- `GET /api/receipts` and `GET /api/receipts/{id}`: saved synthetic forecasts/decisions.

Run `python -m ninety.cli worker-once` separately to execute one queued job. Collection uses the same idempotent, leased job store; it does not block the HTTP request waiting for network data. The CLI `collect --league ... --date ...` directly calls the same acquisition and persistence implementation.

Reusing an idempotency key reuses the same job, not a fresh provider request. Start one local worker while developing. A production supervised worker, retry scheduling, metrics and rate-limited multi-source orchestration are not yet provided.

## Verification

Unit tests exercise missing vs zero, home/away identity, doubleheaders, wrong leagues, malformed/partial/empty responses, stale fallback, as-of corrections, persistent quotas, private settings, and job idempotency. The HTTP smoke test uses a temporary database and network disabled. None of these tests measure sports prediction accuracy.
