# Collection and API contract

This version collects observations, not live forecasts. All collected events have `forecast_ready=false`. There is no fallback numerical prediction when evidence is absent.

## Coverage

| Adapter | Implemented fields | Not implemented |
| --- | --- | --- |
| MLB StatsAPI schedule and game feed | Game/team/player IDs, home/away, game number/phase/time, scores, venue, probable pitchers, observed game roster/batting order, batting and pitching boxscores, game-state and reported weather | Verified pregame lineups/injuries, historical form, bullpen workload features, issued weather forecasts, matched market prices |
| ESPN NBA/WNBA scoreboard and summary | League-scoped game/team/player IDs, schedule, scores/period/clock, observed game roster, player minutes/points/rebounds/assists/shooting/counts, DNP, starter flags, team stat displays | Verified dated pregame injury reports, full roster history, projected rotation minutes, fitted distributions, matched prices |
| Kalshi and Polymarket US | Selected-instrument metadata, rules/side labels where supplied, timestamped depth snapshots, normalized bid/ask levels | Full discovery/pagination, verified event/outcome/rules crosswalk, fees and stake-specific execution; no sportsbook coverage implied |

These are public endpoints without an asserted SLA or verified commercial rights. League-specific routing prevents requesting WNBA events through the NBA endpoint. Cross-provider market identity mappings are not yet implemented. A probable pitcher is never labelled confirmed. Unknown game numbers and scores stay null; actual zero scores remain zero. Player rows present in a game feed are game-time roster observations, not a claim of complete current or historical roster availability.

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

## Game details and coverage

First collect a schedule. Use its `collection_id` and one of its exact `event_id` values:

```sh
python -m ninety.cli collect-game --collection-id COLLECTION_ID --event-id EVENT_ID
python -m ninety.cli game --event-id EVENT_ID
python -m ninety.cli coverage --league MLB --date 2026-10-06
```

Alternatively, `POST /api/game-collections` accepts `idempotency_key`, `collection_id`, and `event_id`; execute through the shared worker. `GET /api/games/{event_id}` and `GET /api/coverage?league=...&date=...` support optional `as_of`. An event not present in the saved schedule is rejected before network access. Returned event IDs, leagues and home/away team IDs must agree; a schedule-time correction is retained and flagged.

The raw feed is archived, but normalized game stats deliberately exclude provider `seasonStats`: those may include the game being examined or later corrections. Do not use a finished game's boxscore as features for predicting that same game. All detail records have `pregame_feature_ready=false` until a separate cutoff-safe feature builder exists.

MLB batting includes AB, PA, H, R, RBI, HR, doubles, triples, walks, strikeouts and steals when present. Pitching includes Ks, BF, pitches, outs, runs/earned runs/hits/HR allowed, walks and game-start indicator. Baseball `4.2` innings converts to 14 outs, not 4.2 decimal innings. Conflicting innings/out counts reject the player row. Observed batting orders do not imply verified pregame confirmation.

Basketball stats join by column keys, not fixed offsets; missing columns stay null. Minutes retain provider precision. DNP without stats stays unknown rather than becoming a zero-performance game. Generic DNP reason fields on players who actually played are not interpreted as injuries. Summary injury sections remain unverified, not authoritative complete availability reports.

Coverage reports include stale/error/partial status, rejected rows, observed field counts and explicit remaining blockers. Row counts are not completeness percentages or evidence of forecast readiness. Field counts include listed players with known values; a field can be not applicable to other players.

## Read-only venue snapshots

```sh
python -m ninety.cli collect-market --venue kalshi --instrument EXACT_TICKER
python -m ninety.cli collect-market --venue polymarket_us --instrument EXACT_US_SLUG
python -m ninety.cli market --venue polymarket_us --instrument EXACT_US_SLUG
```

`POST /api/market-collections` accepts `idempotency_key`, `venue`, `instrument`; a worker makes the requests. `GET /api/market` takes `venue`, `instrument` and optional `as_of`. This is selected-instrument acquisition, not a complete automatic market scanner. It never requests account data, creates orders or follows arbitrary supplied URLs. Public authorization failures are recorded without bypass attempts.

Kalshi YES asks derive from opposite-side NO bids, and vice versa, using fixed-point prices and quantities. US long offers and complementary short prices are stored separately. A title, last trade or midpoint is never promoted to an executable quote. Metadata and book calls are separately timestamped and are not atomic; source quote time, where supplied, remains distinct from observation time. Creation/closing timestamps are not game start or quote timestamps. Missing fees stay unknown. Books may be closed, empty, stale or crossed; they remain non-executable.

Every normalized snapshot has `matched_event_id=null`, `executable=false`, `recommendation_ready=false` until identity/rules/fee/size checks are implemented. Polymarket US is not substituted with international Gamma/CLOB data. A successful futures-market read does not prove daily game or prop coverage.

References: [Kalshi market data](https://docs.kalshi.com/api-reference/market/get-market), [Kalshi book semantics](https://docs.kalshi.com/api-reference/market/get-market-orderbook), [Polymarket US metadata](https://docs.polymarket.us/api-reference/markets/get-market-by-slug), [Polymarket US book](https://docs.polymarket.us/api-reference/markets/get-market-book).
