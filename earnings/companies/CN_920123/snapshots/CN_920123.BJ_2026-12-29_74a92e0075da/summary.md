> **Snapshot Status**: `official` | **Mode**: `full` | **Decision At**: `2026-12-29` | **Run Key**: `74a92e0075dab159aa70a7e1`

# Fundamental Verdict: 920123.BJ — 芭薇股份

| Field | Value |
| :--- | :--- |
| **Symbol** | `920123.BJ` |
| **Name** | 芭薇股份 |
| **Instrument ID** | `CN:920123` |
| **As Of** | 2026-12-29 |
| **Archetype** | CYCLICAL_COMMODITY |
| **Deterministic Hash** | `a82baf83e08feb3d6b633b5eb7a0c72654f9c2909f9fe6aa5c5ba32a642f78ed` |

## Survival & Governance Gate

| Quant-Only Gate | Augmented Gate | Max Weight Cap | Fragility Score |
| :--- | :--- | ---: | ---: |
| `PASS` | `PASS` | 100.00% | 0.00 |

| Governance Trigger | Details |
| :--- | :--- |
| **Veto Reasons** | None |
| **Combo Triggers** | None |

## Forensic Accounting Reconciliation Waterfall

| Slot | Line Item | Raw Value | Adjustment | Clean Value | Source | Overridden Heuristic | Rationale |
| :--- | :--- | ---: | ---: | ---: | :--- | :--- | :--- |
| cash_restriction | Clean Unrestricted Cash | 65,376,831.24 | -165,900.00 | 65,210,931.24 | heuristic | No | Cash-debt paradox detected (implied yield 0.04% < 1.2%, ST debt/cash 63.8%); capped unrestricted cash at min(monetary_funds, cash_and_equivalents_end). |
| debt_lease_liabilities | Clean Debt | 193,151,712.85 | +0.00 | 193,151,712.85 | ledger | No | Added lease liabilities to interest-bearing debt. |
| debt_perpetual_bonds | Clean Debt | 193,151,712.85 | +0.00 | 193,151,712.85 | ledger | No | Reclassified perpetual bonds as debt-like obligations. |
| debt_off_balance_guarantees | Clean Debt | 193,151,712.85 | +0.00 | 193,151,712.85 | ledger | No | No verified official-filing off-balance guarantees or debt. |
| op_fair_value_strip | Clean Operating Profit | 39,144,720.32 | -492,400.00 | 38,652,320.32 | ledger | No | Stripped positive fair value change gains across 5 PIT period(s) as non-core. |
| op_non_recurring_strip | Clean Operating Profit | 38,652,320.32 | -3,391,377.59 | 35,260,942.73 | ledger | No | Stripped non-recurring gains (subsidies/disposals) across 5 PIT period(s). |
| op_excess_rd_cap | Clean Operating Profit | 35,260,942.73 | -0.00 | 35,260,942.73 | heuristic | No | Expensed excess R&D capitalization above industry median ratio (15.0%). |
| op_ar_bad_debt_proxy | Clean Operating Profit | 35,260,942.73 | -0.00 | 35,260,942.73 | heuristic | No | No abnormal receivable deterioration bad-debt shortfall triggered. |
| maintenance_capex | Maintenance Capex | 70,367,844.95 | -44,850,374.33 | 25,517,470.62 | heuristic | No | Deterministic maintenance capex = min(median_capex=70367844.95, max(da=20413976.50, min(0.7*median_capex, 1.25*da)=25517470.62)). |
| working_capital_drain | Clean FCF | 21,342,212.92 | -0.00 | 21,342,212.92 | heuristic | No | No recurring working capital cash drain detected. |
| tangible_equity_goodwill | Clean Tangible Equity | 430,483,888.99 | -2,361,208.84 | 428,122,680.15 | ledger | No | Deducted goodwill from parent equity. |
| tangible_equity_asset_haircut | Clean Tangible Equity | 428,122,680.15 | -0.00 | 428,122,680.15 | heuristic | No | No excess aging AR or inventory haircut required. |

## Expectations & Floor Valuation

| Metric | Value |
| :--- | :--- |
| **Clean Asset Floor** | 3.63 |
| **Clean EPV Floor** | 1.89 |
| **EPV WACC Band** | 1.55 / 1.89 / 2.34 (WACC 7.80% ± 1.00%) |
| **Implied 5Y FCF CAGR** | 29.21% |
| **Base-Rate Feasibility P(g >= g_implied)** | 7.5% |
| **Regime Label** | `EXPECTATION_CROWDED` |

## Period Window & Data Quality

| Field | Value |
| :--- | :--- |
| **Balance Sheet Snapshot** | 2026Q3 |
| **FY Normalization Window** | 2021FY, 2022FY, 2023FY, 2024FY, 2025FY |
| **Excluded Interim YTD Periods** | 2022Q1, 2022Q3, 2023Q1, 2023H1, 2023Q3, 2024Q1, 2024H1, 2024Q3, 2025Q1, 2025H1, 2025Q3, 2026Q1, 2026H1, 2026Q3 |
| **Latest TTM Operating Profit** | 51,256,561.58 (as of 2026-09-30) |
| **Blocked Metrics** | None |
| **Warnings** | None |
