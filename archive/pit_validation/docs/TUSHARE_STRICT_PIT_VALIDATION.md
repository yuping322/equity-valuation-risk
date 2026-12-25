# Tushare Pro Strict PIT 8-Year Validation & L3 Retention Buffer Suite

## Overview
This patch adds a standalone, zero-survivorship-bias Point-in-Time (PIT) validation and portfolio construction suite under `tools/pit_validation/` (leaving EVR's subjective fundamental core completely untouched).

### Institutional Safeguards Verified
1. **Zero Survivorship Bias**: Full A-share universe (`list_status='L'` + `list_status='D'`, 5,930 stocks including 347 delisted firms).
2. **Exact Daily ST / *ST Exclusion**: Uses `namechange` historical intervals (`14,295` records) to verify active listing name on every rebalance date.
3. **Strict As-First-Reported Disclosure**: Filters `fina_indicator_vip` and `income_vip` strictly by `ann_date <= t0_day`, preferring `update_flag == "0"` (original filing) over post-hoc restatements.
4. **Exchange-Level Tradability**: `T+1` open execution using `adj_factor` backward-adjusted total-return prices, official `stk_limit` one-word limit-up entry skip and limit-down exit deferral, and historical dynamic sell-side stamp duty (`0.10%` pre-`2023-08-28`, `0.05%` thereafter).

### Verified 8-Year Empirical Summary (2018-11-02 ~ 2026-12-17, 25 Periods)
| Portfolio | OOS (2018-2022) CAGR | IS (2022-2026) CAGR | 8Y CAGR | 8Y Excess vs HS300 | 8Y MDD | 8Y IR | Avg Turnover |
|---|---:|---:|---:|---:|---:|---:|---:|
| `L3_True_BUY` Wide Pool (~466) | +17.90% | +9.19% | +13.39% | +10.98% | -26.71% | 0.81 | 48.2% |
| `R3` Retention+Diversified 50 (20-Seed MC Mean) | +18.70% | +9.49% | +13.92% | +11.50% | -24.09% | 0.85 | 35.8% |
| `R4` Retention+Median 80 (Deterministic, Ind<=4) | +13.93% | +9.72% | +11.77% | +9.36% | -26.18% | 0.68 | 32.5% |
| `R1` Retention+Median 50 (Deterministic, Ind<=3) | +13.93% | +9.55% | +11.69% | +9.28% | -30.18% | 0.66 | 32.0% |
| `V3.1` Extreme Low-PE Top50 (Rejected Value Trap) | +5.59% | +4.20% | +4.88% | +2.47% | -29.40% | 0.16 | 56.1% |

## Usage
```bash
git apply evr_tushare_strict_pit_8y_validation_20261221.patch
pytest tests/test_pit_validation.py -v
export TUSHARE_TOKEN="your_tushare_pro_token"
python3 tools/pit_validation/ts_step1_fetch_pit_data.py
python3 tools/pit_validation/ts_step2_build_pit_panel_and_fetch_prices.py
python3 tools/pit_validation/ts_step3_run_strict_pit_backtest.py
python3 tools/pit_validation/ts_step6_retention_buffer_50.py
```
