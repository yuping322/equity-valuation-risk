# EVR Persistent State Branch (`evr-state`)

Automated persistent storage for `equity-valuation-risk` GitHub Actions workflows:

- `weekly/` — weekly 8-track snapshots (`latest_snapshot.json`, `snapshot_YYYY-MM-DD.json`) and `reports/`
- `earnings/` — SQLite earnings event store and `reports/`
- `cases/` — on-demand single-stock deep research archives (`ledger.json`, `one_page_summary.md`, `ic_memo.md`, `manual_checklist.md`)

Do not merge this branch into `main`.
