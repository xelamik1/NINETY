# Changes

## 2026-10-09 — cutoff-safe player research

- Added version-2 descriptive player evidence with provider dates, opponent/phase/game identity, source clocks, known schedule/resumption flags and supplied player context. Old corpora and consumed benchmark outcomes remain immutable.
- Added separate locally observed-as-of and retrospective reconstruction snapshots with own-game/same-day/future/embargo exclusions, explicit candidate IDs, source checksums, missingness and paired exposure rates.
- Added isolated uncertainty-integrated pitcher count math with explicit rate-prior provenance; it is not a fitted or promoted player model.
- Hardened impossible combined MLB count validation while allowing legitimate inherited-runner outs and zero-pitch intentional-walk workload cases.

No player model, executable pick, paid AI or live forecasting promotion is enabled. Passing tests and expanded historical inputs do not establish prediction accuracy.

## 2026-10-08 — runtime fixes and player evidence

- Fixed malformed quote/result containers and ledger IDs, controlled CLI JSON/storage errors, and expired/reclaimed worker lease handling. Rejections do not publish partial forecasts.
- Bounded Rust child input/output/exit handling; added public HTTP whole-request deadlines, child cleanup, strict JSON/size/schema boundaries and fixed-host transport.
- Added provider calendar/season/phase/game-number validation, independent source-quote freshness checks, indexed bounded evidence reads and acquisition-order tie handling.
- Fixed historical cache reuse of previews/live/early-empty responses. Completed benchmarks replay frozen plans/artifacts across code upgrades without refitting; changed or overlapping experiments remain blocked.
- Added bounded historical boxscore batches and frozen descriptive MLB/NBA/WNBA player evidence with role, missingness, partial-feed and source-lineage tests.

Existing benchmark outcomes remain frozen. These changes do not enable trained production forecasts, player probabilities, market-matched picks or paid AI.

## 2026-10-08 — offline historical benchmark

- Added quota-bounded, resumable historical schedule acquisition, immutable source manifests, final-score dataset freezes and prior-game feature lineage. Own-game, same-day and embargoed recent outcomes are excluded from features; known resumed/rescheduled and neutral games are quarantined.
- Added separate NBA/WNBA/MLB offline logistic winner and ridge marginal-total baselines, training-only scaling, earlier-block parameter selection, separate calibration and later test blocks. No cross-league pooling or production promotion.
- Added full-universe coverage, proper scores, reliability bins, paired day-cluster screening intervals, versioned artifacts, cached correct/wrong reviews and a guard against consuming the same final holdout in a different experiment.
- Historical final revisions remain explicitly retrospective; missing past publication times, lineups, availability and quotes prevent exact replay, ROI or live recommendations. Winner/total candidates are separate models, not a coherent joint score model.
- Added CLI research operations and regression tests; private data/reports remain local.

This release enables experiments, not calibrated betting claims or a new live forecasting model.

## 2026-10-07 — game evidence and read-only venue books

- Added MLB and NBA/WNBA game/player statistics, exact schedule-parent identity checks, game-time roster observations, explicit missing fields and cached coverage reports.
- Kept current/finished-game stats separate from historical pregame evidence; excluded season aggregates from normalized game stats. Added innings-to-outs conversion, keyed basketball stats, DNP handling and provider precision.
- Added selected-instrument read-only metadata/orderbook snapshots for Kalshi and Polymarket US, with explicit unmatched identity, unknown fees and non-executable status.
- Added durable jobs and API/CLI reads for details, coverage and venue snapshots; extended offline tests and HTTP verification.

No fitted model, market crosswalk, paid AI execution or live betting recommendation is enabled by this release.

## 2026-10-06 — public collection foundation

- Added opt-in MLB StatsAPI and ESPN NBA/WNBA schedule adapters, with bounded requests, response-size checks, explicit schema failures, league-scoped identity and missingness.
- Added immutable collection snapshots, as-of slate reads, stale fallback labels and persistent per-provider request quotas.
- Added private provider-key configuration with environment precedence and redacted status. Paid calls remain disabled.
- Added collection jobs to the existing durable queue and three Rust HTTP routes for providers, saved slates, and collection submission.
- Extended offline tests and cross-platform HTTP smoke checks; added HTTP smoke verification to CI.
- Allowed a small explicit set of technical Markdown documents through the release guard. Private documents, raw runtime data and credentials remain excluded.

Forecasts remain synthetic fixtures. There is no claimed improvement in predictive accuracy, market edge or profitability from this infrastructure milestone.
