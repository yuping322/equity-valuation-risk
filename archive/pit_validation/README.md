# Archived: `tools/pit_validation` (8Y Backtest & Satellite Paper Portfolio)

This directory archives the standalone 8-year A-share backtest engine, exchange
limit-up/down & stamp-duty execution simulator, and 50/80-stock satellite paper
portfolio tracker (`R1_50_v3` / `R4_80_v3`) moved out of EVR's main package on
2026-12-25.

## Why Archived

Per EVR's converged scope, `equity-valuation-risk` focuses strictly on the
**subjective fundamental research loop** (`选 → 盯 → 研 → 验`):

1. **选** — `evr screen weekly` (8-track fundamental screener + V3 dual guardrails)
2. **盯** — `evr watch earnings` (two-stage earnings watcher + `evr-state` event store)
3. **研** — `evr research deep` (forensics, normalization, valuation, IC memo)
4. **验** — `evr thesis review` (thesis falsification & post-disclosure review)

Portfolio backtesting, execution simulation, and multi-stock rebalance ledgers
belong in dedicated portfolio/strategy repos rather than EVR's main tree.

## Extracted Production Rules

The empirically validated **V3 dual guardrails** were extracted cleanly into
[`src/equity_valuation_risk/core/gate/v3_guardrails.py`](../../src/equity_valuation_risk/core/gate/v3_guardrails.py)
and wired directly into `seven_track_screener.py`, `market_snapshot.py`, and
`weekly_screener.py`:

1. **2-Year Consecutive Stability**: prior-year same-period annualized `ROE >= 8.0%` and `OCFPS > 0`.
2. **Deep-Cyclical Valuation Guardrail**: 15 core deep-cyclical industries (plus Shenwan broad labels) require finite `0 < PB <= 2.0` and `PE_TTM >= 6.0`.

## Contents

- `pit_engine.py`, `ts_step1_*`, `ts_step2_*`, `ts_step3_*`, `ts_step6_*`: 8Y strict PIT backtest suite.
- `evr_gatekeeper.py`, `paper_tracker.py`: legacy operational scripts.
- `tests/`: `test_pit_validation.py`, `test_pit_operations.py` (archived alongside the scripts).
- `docs/`: `TUSHARE_STRICT_PIT_VALIDATION.md`, `L3_PRODUCTION_OPERATIONS_SOP.md`.
