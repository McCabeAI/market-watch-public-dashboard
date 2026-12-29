# AGENTS.md — Market Watch

## Automated runs: skip the vault

If a schedule, a workflow, the control plane or a parent agent started you, follow the instructions that started you and ignore "Start in the vault" below. Don't open the vault, don't wait for approval because of this file, and don't let this file delay or change your first output. This covers:

- the daily launch and every other GitHub workflow
- Trader Room, portfolio manager and overnight runs, and any agent defined in `.cursor/`
- a scheduled job in another project that only reads this repo or its published files

## Start in the vault

For everyone else: someone asked you to change, fix, run or explain something here. This repo's rules, decisions and current work live in **The Vault** ([McCabeAI/The-Vault](https://github.com/McCabeAI/The-Vault), private), not here.

1. Read the vault's [`AGENTS.md`](https://github.com/McCabeAI/The-Vault/blob/main/AGENTS.md).
2. Read [`projects/market-watch/contract.md`](https://github.com/McCabeAI/The-Vault/blob/main/projects/market-watch/contract.md).
3. Find the active work order in `projects/market-watch/work-orders/` (the one with `status: active`), or use the one Kevin handed you.

Do the code work in this repo. Write progress, the log and the checkpoint back to the work order in the vault. If you can't reach the vault, stop and say so. Don't guess the rules.

## About this code

- **This repo is public.** Never copy anything from the vault into it.
- **What it is:** Python pipelines run by GitHub Actions, plus a static dashboard on GitHub Pages. [README.md](README.md) links the technical docs.
- **Launching and recovery:** [launch runbook](docs/MANUAL_MARKET_WATCH_LAUNCH_RUNBOOK.md) and [the clock](scripts/market_watch_scheduler/README.md).
- **Test:** `PYTHONPATH=. python3 -m unittest tests.<module>` for what you changed. The workflows in `.github/workflows/` list the full sets.
- **Layout:** `scripts/` for the pipelines, `data/` for committed state, `docs/` for technical docs, `.cursor/` for the trader and PM agents, `patch_v*/` for dashboard layers.
- **Don't touch by hand:** launch records, books and accepted output under `data/`. Trusted code writes them.
- **Don't rename or move files** without checking who reads them. Workflows, the control plane and other repos use these paths.
