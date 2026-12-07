# Market Watch Public Dashboard

Public dashboard and operational data layer for Market Watch.

- Live dashboard: https://mccabeai.github.io/market-watch-public-dashboard/
- Canonical technical runbook: [`docs/OPERATING_ARCHITECTURE.md`](docs/OPERATING_ARCHITECTURE.md)
- Active light daily refresh specification: [`docs/DAILY_REFRESH_V0.md`](docs/DAILY_REFRESH_V0.md)
- Live 1–100 score state: [`data/temperature_scores.json`](data/temperature_scores.json) (calibrated LEVEL + separate IMPULSE), computed by [`scripts/temperature_level.py`](scripts/temperature_level.py) from [`data/temperature_calibration.json`](data/temperature_calibration.json) and applied by [`scripts/apply_temperature_scores.py`](scripts/apply_temperature_scores.py)
- Standalone daily rates/FX research snapshot: [`docs/MARKET_STATE_FEED_V1.md`](docs/MARKET_STATE_FEED_V1.md)
- Canadian physical oil/gas production and hard-activity context series in the macro ingestion pull: [`docs/CA_PHYSICAL_ENERGY_SOURCE_CONTRACT.md`](docs/CA_PHYSICAL_ENERGY_SOURCE_CONTRACT.md)
- Supabase schema migrations: [`supabase/migrations/`](supabase/migrations/)
- GitHub Pages build/deploy gate: [`.github/workflows/deploy-pages.yml`](.github/workflows/deploy-pages.yml). It runs only on manual dispatch (PRs only validate). A push to `main` does not publish; the live site updates through the manual launch flow in [`docs/MANUAL_MARKET_WATCH_LAUNCH_V1.md`](docs/MANUAL_MARKET_WATCH_LAUNCH_V1.md) (research edition after the freeze, trader/PM update after acceptance).
- On-demand Trader Room entrypoint: [`scripts/trader_room_go.py`](scripts/trader_room_go.py) (`go`); contract: [`docs/TRADER_ROOM_ON_DEMAND.md`](docs/TRADER_ROOM_ON_DEMAND.md)
- Overnight production pipeline (one `overnight_run_id`, 15-seat (14 before 2026-11-07) $100m-paper-NAV risk-capital books, Pages publication gate): [`docs/OVERNIGHT_PIPELINE_V1.md`](docs/OVERNIGHT_PIPELINE_V1.md)
- Canonical agent roster + role-model profiles, launch pins, derived call budgets and trader onboarding: [`docs/AGENT_ROSTER_MODEL_PROFILES.md`](docs/AGENT_ROSTER_MODEL_PROFILES.md); proposed ACP-side contract: [`docs/ACP_MODEL_ROSTER_MIGRATION_CONTRACT.md`](docs/ACP_MODEL_ROSTER_MIGRATION_CONTRACT.md)
- Four-PM layer above the trader seats ($1bn-paper-NAV risk-capital books, ChatGPT ingest, review packets): [`docs/PM_LAYER_V1.md`](docs/PM_LAYER_V1.md)
- ChatGPT PM Git research memory (hypotheses and edge profile; not books or trades): [`docs/CHATGPT_RESEARCH_MEMORY_V1.md`](docs/CHATGPT_RESEARCH_MEMORY_V1.md)

The light V0 daily refresh is the current operational path for news, central-bank research, quick macro data and the 1–100 score panels. Where older runbook language still describes automation as planned, `docs/DAILY_REFRESH_V0.md` is authoritative for this active lightweight workflow.

For storage ownership, data sources, ingestion rules, X archive handling, provenance, refresh steps, validation, rollback, and current limitations, read the operating architecture before changing the system.
