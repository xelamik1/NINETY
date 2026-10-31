# NINETY

Sports forecasting app that learns over time: **NBA** (games, totals, spreads, team totals, player props) and **soccer**
(EPL, La Liga, Ligue 1, Bundesliga, MLS, Champions League, Europa League, Conference League: result, goals, both teams to
score, corners). Numerical models set every probability; an AI (DeepSeek) only explains and reviews. Every forecast is
frozen before kick-off, graded afterwards, and judged against the closing Kalshi price.

## How it works

```
ESPN / NBA injury report / Kalshi / Polymarket      (public, read-only)
        │  pull-slate, pull-availability, snapshot-prices, pull-boxscores
        ▼
the brain: Supabase Postgres (ninety/store/schema.sql) + local read cache
        │  features/  -> as-of input packet (nothing from after the cutoff)
        ▼
models/  plug-ins (champion / challenger / shadow), trained time-ordered (warm-up, dev, locked)
        │  run-slate  -> frozen forecasts (never overwritten), value view, AI explanation
        ▼
settle  -> results, grades, error classes, AI review   ->   scorecard / market gate / report
```

The **autopilot** (Windows Task Scheduler, every 15 minutes) runs all of this by itself: slates and prices at 09/12/15/18 ET,
starters from 90 minutes before tip, re-forecasts at T-75 and T-20, grading after 06:00, a daily catch-up after 07:00
(rosters, scorecard, market gate, storage check, backup). The PC must be on.

## Commands

```sh
python -m ninety help                 # the menu (every command logs a `runs` row)
python -m ninety store-check          # is the brain reachable?
python -m ninety scorecard --days 30  # model vs Kalshi closing price + closing-line check
python -m ninety value-view           # today's prices vs the model, after fees (zero picks is fine)
python -m ninety serve                # local app at http://127.0.0.1:8090
python -m ninety models               # model versions and their status (promotion is Alex's call)
```

`python -m ninety.cli ...` is the older research toolkit (history, benchmark, player evidence).

## Code map

| Folder | What lives there |
|---|---|
| `ninety/store/` | one interface to the brain (Supabase over PostgREST, SQLite mirror for tests), schema, read cache |
| `ninety/sports/nba/`, `ninety/sports/soccer/` | data sources: ESPN slates, box scores, injuries, line-ups; Kalshi and Polymarket prices |
| `ninety/features/` | the as-of input packet for one game (the cutoff rule lives here) |
| `ninety/models/` | Elo, totals score grid, props, soccer goals and corners; trainers; scoring rules |
| `ninety/run/` | the jobs: forecast, settle, scorecard, market gate, value view, reasoner, reviewer, backup, autopilot |
| `ninety/ai/` | guarded AI client (monthly cap, daily pacing), prompt assembly, output schemas and validator |
| `ninety/web/` | local read-only app server |
| `ninety/times.py`, `ninety/eastern.py` | timestamp parsing, US Eastern time without tzdata |
| `prompts/` | versioned prompt layers (role, sport, output) |
| `tests/` | unit tests (LocalStore, no network) |
| `tools/` | autopilot installer, secrets setup, release check |
| `engineering/` | setup, configuration, data/API, deployment notes |
| `crates/`, `bin/`, `web/` | the earlier Rust service and viewer (legacy research build) |

## Rules the code enforces

- Probabilities come only from numerical models. The AI extracts, explains, reviews and proposes; it never sets a number.
- Missing is not zero. A pre-game forecast is never overwritten. Nothing from after the forecast cutoff is used.
- Models are replaceable plug-ins; a challenger becomes champion only when Alex promotes it.
- No value picks where the live scorecard shows the model behind the market (the market gate), nor early in the season.
- Keys live only in `%USERPROFILE%\.ninety\secrets.json` (see [SETUP-WINDOWS](engineering/SETUP-WINDOWS.md)); never in Git.
- Public data availability is not a commercial licence: licensed sources are needed before charging money.

## Test

```sh
python -m unittest discover -s tests
python tools/release_check.py
```

More: [configuration and keys](engineering/CONFIGURATION.md), [data and API](engineering/DATA-API.md),
[deployment](engineering/DEPLOYMENT.md), [changes](engineering/CHANGELOG.md).
