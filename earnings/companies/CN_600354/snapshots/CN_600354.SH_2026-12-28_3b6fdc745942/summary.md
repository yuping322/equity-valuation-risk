> **Snapshot Status**: `official` | **Mode**: `full` | **Decision At**: `2026-12-28` | **Run Key**: `3b6fdc745942fa2cb556d687`

# Fundamental Verdict: 600354.SH — 敦煌种业

| Field | Value |
| :--- | :--- |
| **Symbol** | `600354.SH` |
| **Name** | 敦煌种业 |
| **Instrument ID** | `CN:600354` |
| **As Of** | 2026-12-28 |
| **Archetype** | INDUSTRIAL |
| **Deterministic Hash** | `dd0c7fae8bf1bda9bff1543460569ec7c923b6ba61dbd2ed59f5f9f195e8efc5` |

## Survival & Governance Gate

| Quant-Only Gate | Augmented Gate | Max Weight Cap | Fragility Score |
| :--- | :--- | ---: | ---: |
| `REDUCE` | `REDUCE` | 2.00% | 32.00 |

| Governance Trigger | Details |
| :--- | :--- |
| **Veto Reasons** | None |
| **Combo Triggers** | None |

## Forensic Accounting Reconciliation Waterfall

| Slot | Line Item | Raw Value | Adjustment | Clean Value | Source | Overridden Heuristic | Rationale |
| :--- | :--- | ---: | ---: | ---: | :--- | :--- | :--- |
| cash_restriction | Clean Unrestricted Cash | 919,840,592.23 | -1,290,229.46 | 918,550,362.77 | heuristic | No | Anomalously low implied cash yield (0.50% < 0.80%) without severe ST debt stress; verify group finance-company deposits or restricted cash; applied conservative 50% haircut to monetary_funds vs cash_and_equivalents gap. |
| debt_lease_liabilities | Clean Debt | 52,206,178.69 | +0.00 | 52,206,178.69 | ledger | No | Added lease liabilities to interest-bearing debt. |
| debt_perpetual_bonds | Clean Debt | 52,206,178.69 | +0.00 | 52,206,178.69 | ledger | No | Reclassified perpetual bonds as debt-like obligations. |
| debt_off_balance_guarantees | Clean Debt | 52,206,178.69 | +0.00 | 52,206,178.69 | ledger | No | No verified official-filing off-balance guarantees or debt. |
| op_fair_value_strip | Clean Operating Profit | 114,218,950.68 | -30,057.83 | 114,188,892.84 | ledger | No | Stripped positive fair value change gains across 5 PIT period(s) as non-core. |
| op_non_recurring_strip | Clean Operating Profit | 114,188,892.84 | -18,684,673.76 | 95,504,219.09 | ledger | No | Stripped non-recurring gains (subsidies/disposals) across 5 PIT period(s). |
| op_excess_rd_cap | Clean Operating Profit | 95,504,219.09 | -0.00 | 95,504,219.09 | heuristic | No | Expensed excess R&D capitalization above industry median ratio (15.0%). |
| op_ar_bad_debt_proxy | Clean Operating Profit | 95,504,219.09 | -0.00 | 95,504,219.09 | heuristic | No | No abnormal receivable deterioration bad-debt shortfall triggered. |
| maintenance_capex | Maintenance Capex | 21,881,166.96 | +0.00 | 21,881,166.96 | heuristic | No | Deterministic maintenance capex = min(median_capex=21881166.96, max(da=54449779.67, min(0.7*median_capex, 1.25*da)=15316816.87)). |
| working_capital_drain | Clean FCF | 104,196,777.02 | -0.00 | 104,196,777.02 | heuristic | No | No recurring working capital cash drain detected. |
| tangible_equity_goodwill | Clean Tangible Equity | 820,006,001.42 | -584,464.73 | 819,421,536.69 | ledger | No | Deducted goodwill from parent equity. |
| tangible_equity_asset_haircut | Clean Tangible Equity | 819,421,536.69 | -0.00 | 819,421,536.69 | heuristic | No | No excess aging AR or inventory haircut required. |

## Expectations & Floor Valuation

| Metric | Value |
| :--- | :--- |
| **Clean Asset Floor** | 1.54 |
| **Clean EPV Floor** | 3.22 |
| **EPV WACC Band** | 3.05 / 3.22 / 3.42 (WACC 8.62% ± 1.00%) |
| **Implied 5Y FCF CAGR** | 14.20% |
| **Base-Rate Feasibility P(g >= g_implied)** | 28.1% |
| **Regime Label** | `FAIR` |

## Period Window & Data Quality

| Field | Value |
| :--- | :--- |
| **Balance Sheet Snapshot** | 2026Q3 |
| **FY Normalization Window** | 2021FY, 2022FY, 2023FY, 2024FY, 2025FY |
| **Excluded Interim YTD Periods** | 2021H1, 2021Q3, 2022Q1, 2022H1, 2022Q3, 2023Q1, 2023H1, 2023Q3, 2024Q1, 2024H1, 2024Q3, 2025Q1, 2025H1, 2025Q3, 2026Q1, 2026H1, 2026Q3 |
| **Latest TTM Operating Profit** | 347,567,356.75 (as of 2026-09-30) |
| **Blocked Metrics** | None |
| **Warnings** | None |
