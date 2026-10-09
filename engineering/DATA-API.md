# Collection and API contract

This version collects observations, not live forecasts. All collected events have `forecast_ready=false`. There is no fallback numerical prediction when evidence is absent.

## Coverage

| Adapter | Implemented fields | Not implemented |
| --- | --- | --- |
| MLB StatsAPI schedule and game feed | Game/team/player IDs, home/away, game number/phase/time, scores, venue, probable pitchers, observed game roster/batting order, batting and pitching boxscores, frozen descriptive player histories, game-state and reported weather | Verified pregame lineups/injuries, fitted form/bullpen workload features, issued weather forecasts, matched market prices |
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

Known season, phase and game number must also agree. Supplied provider calendar dates are checked against the requested day without equating a local schedule date with the UTC start date. Saved slate/game reads select bounded latest/latest-usable records with observation-time indexes; equal clocks use insertion order, not content hashes.

The raw feed is archived, but normalized game stats deliberately exclude provider `seasonStats`: those may include the game being examined or later corrections. Do not use a finished game's boxscore as features for predicting that same game. All detail records have `pregame_feature_ready=false` until a separate cutoff-safe feature builder exists.

MLB batting includes AB, PA, H, R, RBI, HR, doubles, triples, walks, hit-by-pitch, strikeouts and steals when present. Pitching includes Ks, BF, pitches, outs, runs/earned runs/hits/HR allowed, walks, hit-by-pitch and game-start indicator. Known mutually exclusive count subsets cannot exceed their supplied BF/PA denominators; missing components are not filled with zero. Intentional walks are not counted twice. Baseball `4.2` innings converts to 14 outs, not 4.2 decimal innings. Conflicting innings/out counts reject the player row. Observed batting orders do not imply verified pregame confirmation. Previously saved normalized records remain unchanged when the adapter gains a field.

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

Downloading a book now does not refresh an old provider quote timestamp. Source-quote age and local observation age are checked independently; backwards acquisition clocks and source timestamps later than the book observation fail closed. Missing source quote times remain explicit blockers.

References: [Kalshi market data](https://docs.kalshi.com/api-reference/market/get-market), [Kalshi book semantics](https://docs.kalshi.com/api-reference/market/get-market-orderbook), [Polymarket US metadata](https://docs.polymarket.us/api-reference/markets/get-market-by-slug), [Polymarket US book](https://docs.polymarket.us/api-reference/markets/get-market-book).
# Offline history and benchmark

These operations run through the Python CLI, not inside a Rust HTTP request. Pass a JSON object on standard input and use `--db` to select a private research database. Public network access remains opt-in.

- `history-backfill`: `league`, `start`, `end`, optional `max_requests` (1–90). Date range is at most 366 days and must end before acquisition day. Reuse successful terminal snapshots acquired after their query day; earlier previews/live slates and prospectively empty dates are refreshed. Retry failed dates on a later invocation and stop on disabled/throttled access. Rerun to resume an incomplete range. A finalized snapshot cache is not a source-refresh mechanism; a new collection/revised manifest is needed to study corrections.
- `history-dataset`: `history_id`, optional `min_team_games` (default 5), `embargo_days` (default 2). Require all dates collected successfully, freeze exact source IDs, deduplicate games, reject conflicting revisions, nonregular/nonfinal games, known resumption/rescheduling, neutral sites and missing final scores. Include only earlier scheduled dates beyond the embargo in team averages; retain every rejected event in the universe.
- `benchmark`: `experiment_id`, `dataset_id`, `train_end`, `tune_end`, `calibration_end`, using `YYYY-MM-DD`. Boundaries start the next block. All games on a date share a block. Screening minimums are 50/20/20/20 games, not evidence of maturity. Select logistic/ridge penalties on tuning data, keep trained coefficients frozen, fit optional logistic probability scaling and empirical total residuals on calibration data, and score the later test once. Save the plan before fitting and prevent a different experiment from reusing final test games. An identical completed request reads its original plan/artifact/report even after a code upgrade, without refitting or rescoring. A changed request or an unfinished plan under changed code is rejected. Original frozen hashes remain authoritative.
- `research-record`: `record_id`. Read a saved history manifest, dataset, plan, model artifact, report, prediction or review. These are explicitly separate research record kinds; they never enter the app's prospective receipt ledger.

The four features are lagged margin difference, scored-points/runs sum, conceded-points/runs sum and the difference in days since each team's last **included** result. The latter is not actual rest because recent results are embargoed. Train-only standardization prevents future information from affecting scaling. Coefficients, training/tuning/calibration IDs, code hash and input hashes are saved. The small standard-library logistic/ridge solvers expose objectives and convergence; they require comparison with established tooling before broader modeling expansion. [Linear-model reference](https://scikit-learn.org/stable/modules/linear_model.html), [chronological validation reference](https://scikit-learn.org/stable/modules/cross_validation.html).

Report binary Brier score as `mean((p_home-y_home)^2)`, winner log loss, accuracy, AUC and full-support reliability bins. Marginal totals use earlier calibration residuals with explicit integer rounding/lower bound; report CRPS, MAE, bias and 80% interval coverage. Day-cluster bootstrap intervals compare paired losses, but small day counts and repeated teams limit interpretation. All eligible test forecasts are scored; there is no selected top-pick performance claim.

Final revisions fetched now have unknown original publication/completion times. Calendar lags prevent self/same-day feature use, not every late correction or unknown resumption. Consequently the cohort is `retrospective_exploratory`, **not** exact replay or prospective validation. No historical injuries/lineups, dated roster availability, possession normalization, pitcher workload or prices are invented. Market and frozen legacy comparisons are explicitly unavailable in this initial benchmark. No ROI, CLV, player props or betting recommendations result. Winner and marginal-total candidates are separate and must not be served as a coherent joint forecast.

Correct and incorrect predictions receive the same cached deterministic residual review. Reviews do not invent causes or change weights. This is an initial single-time-fold benchmark; multi-season/rolling-origin testing, fuller inputs, exact market matching and prospective approval remain required.

## Historical player evidence

- `history-details`: `history_id`, optional `start`, `end`, `max_games` (1–50, default 20), `retry_partial` (default false). Use a complete saved schedule manifest; the chosen range must be inside it and precede acquisition day. Only final regular-season events are collected. Cache usable final details, explicitly retain failed/excluded/uncollected events, and stop on disabled/throttled access. A partial boxscore is reused unless retry is requested; a live detail cannot become a final-history cache hit.
- `player-evidence`: `detail_history_id`. Freeze exact detail/schedule lineage, player/game observations, game-observed team membership and observed pitching roles. Version 2 also retains opponent, provider schedule-day, phase, game number, known resumption/change flags, final period, and supplied handedness/order/status context. Preserve separate field denominators, known zeros, unknowns, nested shot counts, partial/empty games and rejected-row counts. These are descriptive evidence summaries, not opportunity forecasts, current-roster assertions or player distributions. Rebuilding appends a new corpus; earlier version-1 records are not rewritten.
- `research-record` also accepts `detail-history:` and `player-evidence:` IDs.

All player evidence is `retrospective_exploratory`, `forecast_ready=false` and `production_eligible=false`. Final participation does not prove past pregame availability. No new probabilities or recommendations result from these commands.

## Cutoff-safe player snapshots

`player-features` is a local research CLI operation. Send JSON on stdin, selecting a private database with `--db`:

```json
{
  "player_evidence_id": "player-evidence:EXACT_SAVED_HASH",
  "target_collection_id": "collection:EXACT_SAVED_HASH",
  "event_id": "mlb:game:EXACT_PROVIDER_ID",
  "player_ids": ["mlb:player:EXACT_PROVIDER_ID"],
  "cutoff": "2026-10-10T12:00:00Z",
  "mode": "local_asof",
  "embargo_days": 2
}
```

Use a version-2 corpus. Candidate IDs must be explicitly supplied; the operation never selects them from the target's final lineup or boxscore. IDs alone do not verify a current roster, participation or future starting role. `local_asof` (default) requires a scheduled target observed by the cutoff and includes only sources observed by that cutoff. Publication clocks remain unknown when not supplied; availability means first **local** observation, not complete provider publication history.

`lagged_final_reconstruction` explicitly permits later-acquired revisions of eligible earlier games and later-observed target schedule identity. It cannot establish historical availability and is not exact replay. Both modes exclude the target event, same provider/UTC day, future and calendar-embargoed events, known changed/resumed schedules and unmodeled neutral-site context. The cutoff must precede the scheduled target start. Missing history returns `insufficient_history`, not default player numbers.

Immutable snapshots verify source hashes and normalized row lineage, retain exclusions and source clocks, and include a recipe hash. MLB rates use paired sums (Ks/BF, walks/BF, hits/PA or hits/AB), not ratios of separate field means. Observed starter/relief/unknown histories stay separate; complete empirical BF/outs/pitches tuples are observations, not future workload projections. NBA/WNBA count-per-minute rates require positive exposure with second precision; coarse whole-minute stats remain descriptive counts. DNP, unlisted and unknown participation are distinct. No regulation/possession normalization is invented.

Read a snapshot with `research-record` using its `player-features:` ID. Every snapshot remains `forecast_ready=false`, `pregame_feature_ready=false` and `production_eligible=false`. Roster verification, fuller history, fitted opportunity/rate models, fresh held-out evaluation and live serving integration remain pending.

Research opportunity helpers implement a Beta-Binomial challenger over supplied shared-workload scenarios and an explicit provenance-bearing rate prior. No prior is fitted automatically and no hidden league rate is supplied. Integrating random BF and rate uncertainty is a model assumption, not evidence of a betting edge; manager-removal dependence and game heterogeneity need separate evaluation. [Beta-Binomial reference](https://mc-stan.org/docs/functions-reference/bounded_discrete_distributions.html).

## Resource and failure boundaries

CLI JSON input is capped at 256 KiB; duplicate keys, nonfinite numbers and deep structures are rejected before storage. Default public HTTP calls use a stdlib-only isolated helper with a whole-request deadline, bounded responses, fixed HTTPS host allowlist, no redirects/retries/proxy credentials, and owned-child cleanup. Injected openers/transports are test boundaries, not the default production transport. Loopback HTTP is supported only by the internal transport for isolated fixture tests; no app query accepts arbitrary URLs.

The Rust bridge bounds streaming worker output and applies one deadline to input, output and exit. Invalid queued packets fail with a sanitized code instead of crashing; expired/reclaimed leases cannot publish or modify a new owner's job. Storage failures are distinguished from invalid requests. These checks improve reliability, not forecasting accuracy or commercial readiness.
