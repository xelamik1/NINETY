# Changes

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
