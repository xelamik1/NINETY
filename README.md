# NINETY

Sports forecasting research application for MLB, NBA, and WNBA. Rust HTTP service with a Python numerical core and a minimal web viewer.

The current build supports synthetic fixtures only. Live providers and trained forecasting models are not available yet.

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

## API

- `GET /api/health`
- `GET /api/receipts`
- `GET /api/receipts/{id}`
- `POST /api/jobs`
- `GET /api/jobs/{id}`

`python -m ninety.cli fixture` prints an example packet. Job requests contain `idempotency_key` and `packet`. Forecasts, decisions, results, and review revisions are persisted with immutable records.

## Configuration

See `.env.example` for available settings. Configure them as environment variables; the application does not automatically load `.env` files. The service refuses unauthenticated non-loopback binding. Provider execution is currently disabled.

This repository contains application source, runtime prompt templates, tests, and build configuration. Local notes, research documents, chat exports, private data, credentials, and generated files are excluded. Run the source-control check before pushing changes.
