# NINETY

Sports forecasting research application for MLB, NBA, and WNBA. Rust HTTP service with a Python numerical core and a minimal web viewer.

The current build collects public MLB, NBA, and WNBA schedules and game/player boxscores, serves saved evidence and coverage reports, and captures read-only Kalshi/Polymarket US market snapshots. Bounded historical boxscore batches create frozen descriptive player evidence. Cutoff-safe snapshots separate locally observed inputs from retrospective final-revision reconstruction, preserving missingness, paired exposures and observed roles. Isolated opportunity-distribution math is research-only; no player model has been fitted or approved. An offline historical benchmark fits basic team-score models with chronological train/tune/calibration/test blocks. These experiments are separate from app forecasts. Markets remain unmatched: no exact game/selection crosswalk or executable recommendations are enabled. Served forecasts still support synthetic fixtures only: there are no trained production models. Public data availability is not a commercial redistribution license.

## Requirements

- Python 3.11 or newer
- Rust stable and Cargo

## Test

```sh
python -m unittest discover -s tests -v
cargo test --workspace --locked
python tools/release_check.py
```

## Run

```sh
python -m ninety.cli demo
cargo run -p ninety-api --locked
```

Open `http://127.0.0.1:8090`. If Python is not on PATH, set `NINETY_PYTHON` to the Python executable. Windows users can run `powershell -File .\Start-Ninety.ps1` after building the service, or use `tools/local.ps1` for test, demo, worker, and serve commands.

The demo saves artificial forecast receipts in `runtime/ninety.sqlite3`. To process a queued fixture job, run `python -m ninety.cli worker-once` separately.

For an opt-in public schedule collection, set `NINETY_NETWORK_ENABLED=true`, then run:

```sh
python -m ninety.cli collect --league MLB --date 2026-10-06
python -m ninety.cli slate --league MLB --date 2026-10-06
python -m ninety.cli providers
```

Choose the desired slate date explicitly. Collection observations use the actual UTC clock, even when fetching a past date. They do not recreate what was known before that game.

## API

- `GET /api/health`
- `GET /api/receipts`
- `GET /api/receipts/{id}`
- `POST /api/jobs`
- `GET /api/jobs/{id}`
- `GET /api/providers`
- `GET /api/slate?league=MLB&date=2026-10-06`
- `POST /api/collections`
- `GET /api/coverage?league=MLB&date=2026-10-06`
- `GET /api/games/{event_id}`
- `POST /api/game-collections`
- `GET /api/market?venue=kalshi&instrument=...`
- `POST /api/market-collections`

`python -m ninety.cli fixture` prints an example packet. Job requests contain `idempotency_key` and `packet`. Forecasts, decisions, results, and review revisions are persisted with immutable records.

## Configuration

See `.env.example` for available settings. Configure them as environment variables; the application does not automatically load `.env` files. The service refuses unauthenticated non-loopback binding. Public network collection is off by default; paid AI calls are disabled regardless of whether keys are configured.

Technical documentation: [configuration and private keys](engineering/CONFIGURATION.md), [data and API](engineering/DATA-API.md), [deployment boundary](engineering/DEPLOYMENT.md), [changes](engineering/CHANGELOG.md).

This repository contains application source, runtime prompt templates, tests, and build configuration. Local notes, research documents, chat exports, private data, credentials, and generated files are excluded. Run the source-control check before pushing changes.
