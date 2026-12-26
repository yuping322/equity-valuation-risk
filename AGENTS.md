# AGENTS.md — equity-valuation-risk (EVR v1.0.0+)

## Maintenance / Bug-Only Freeze

`equity-valuation-risk` (`evr`) is **feature-frozen (Bug-only maintenance mode)** as the self-contained subjective equity research, financial forensics, risk-monitoring, and expectations-valuation workbench.

## Locked Canonical Workflow (Primary Entrypoints)

1. `evr screen weekly` — full A-share 8-track subjective fundamental screen with automatic data-contract coverage checks.
2. `evr research deep` / `evr research refresh-prices` — single-stock deep research closed loop consuming human `inputs/{qualitative_facts,assumptions}.json`.
3. `evr watch earnings` — earnings event polling and restatement diff tracking.
4. `evr thesis init|review|decide` & `evr review` — thesis monitoring, human decision logging, and review checklist.
5. `evr export-fpe --format fpe_v2` — immutable `trading_restrictions/2.0` handoff artifact for `factor-portfolio-engine`.

## Hard Boundaries

- **Zero reverse/sibling runtime imports**: never import `analysis_v2`, `qsearch`, `factor_compute`, `factor_evaluation`, `factor_portfolio_engine`, `short_alpha_admission`, or `strategy_*`. Cross-repo integration goes strictly through immutable contract files (`trading_restrictions/2.0`, `qdata` snapshots).
- **Allowed changes**:
  - Real-data accounting, forensics, or valuation bug fixes;
  - Upstream provider compatibility fixes (`tushare` / `qdata` / `eastmoney`);
  - Data-contract and PIT/schema hardening;
  - Dead-code pruning after sustained real-world usage.
- **Disallowed changes**: no new screening tracks, no generic backtesting engine, no order/broker execution, no multi-factor portfolio optimization, and no speculative refactors or abstractions.
- **Use-driven bug-fix protocol**: capture the real-company `ledger.json` fixture -> add a regression test in `tests/test_golden_ashare_corpus.py` -> apply the minimal surgical fix -> pass the golden corpus and full offline checks.
- **Hygiene & security**: never commit API tokens/credentials, local market caches, SQLite state, generated reports, or scratch files.

## Required Checks Before Push

```bash
ruff check --select F,B,PLE,E7,E9,PIE,RUF006,RUF012,RUF013,PLW2901 src/
mypy --ignore-missing-imports --follow-imports=silent src/equity_valuation_risk/
evr risk validate-rules && evr risk lint-rules
pytest tests/test_golden_ashare_corpus.py -v
pytest -q
```
