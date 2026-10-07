# Changes

## 2026-10-06 — public collection foundation

- Added opt-in MLB StatsAPI and ESPN NBA/WNBA schedule adapters, with bounded requests, response-size checks, explicit schema failures, league-scoped identity and missingness.
- Added immutable collection snapshots, as-of slate reads, stale fallback labels and persistent per-provider request quotas.
- Added private provider-key configuration with environment precedence and redacted status. Paid calls remain disabled.
- Added collection jobs to the existing durable queue and three Rust HTTP routes for providers, saved slates, and collection submission.
- Extended offline tests and cross-platform HTTP smoke checks; added HTTP smoke verification to CI.
- Allowed a small explicit set of technical Markdown documents through the release guard. Private documents, raw runtime data and credentials remain excluded.

Forecasts remain synthetic fixtures. There is no claimed improvement in predictive accuracy, market edge or profitability from this infrastructure milestone.
