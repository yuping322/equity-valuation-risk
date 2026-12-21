"""Unit tests for Tushare Pro Strict PIT Validation & L3 Retention Buffer Engine."""

from __future__ import annotations

import pandas as pd
import pytest

from tools.pit_validation.pit_engine import (
    assign_size_tier,
    build_pit_name_map,
    classify_l3_funnel,
    get_pit_name,
    pick_as_first_reported,
    select_retention_median,
    simulate_tushare_strict,
    stamp_duty_sell,
)


def test_dynamic_stamp_duty():
    assert stamp_duty_sell("20230825") == 0.0010
    assert stamp_duty_sell("20230828") == 0.0005
    assert stamp_duty_sell("20261102") == 0.0005


def test_pit_name_daily_st_detection():
    nc = pd.DataFrame([
        {"ts_code": "000001.SZ", "name": "平安银行", "start_date": "20180101", "end_date": "20200429"},
        {"ts_code": "000001.SZ", "name": "*ST平安", "start_date": "20200430", "end_date": "20210510"},
        {"ts_code": "000001.SZ", "name": "平安银行", "start_date": "20210511", "end_date": None},
    ])
    sb = pd.DataFrame([{"ts_code": "000001.SZ", "name": "平安银行"}])
    nm = build_pit_name_map(nc, sb)
    assert get_pit_name(nm, "000001.SZ", "20191101") == "平安银行"
    assert "*ST" in get_pit_name(nm, "000001.SZ", "20201102")
    assert get_pit_name(nm, "000001.SZ", "20221101") == "平安银行"


def test_pick_as_first_reported_prevents_restatement_and_lookahead():
    df = pd.DataFrame([
        {"ts_code": "600001.SH", "ann_date": "20201025", "update_flag": "0", "roe": 12.0},
        {"ts_code": "600001.SH", "ann_date": "20210420", "update_flag": "1", "roe": 8.0},
        {"ts_code": "600002.SH", "ann_date": "20201105", "update_flag": "0", "roe": 15.0},  # Future!
        {"ts_code": "600003.SH", "ann_date": "20201028", "update_flag": "1", "roe": 10.0},  # Only flag=1, announced before cutoff
    ])
    res = pick_as_first_reported(df, "ann_date", "20201102")
    assert set(res["ts_code"]) == {"600001.SH", "600003.SH"}
    assert float(res.loc[res["ts_code"] == "600001.SH", "roe"].iloc[0]) == 12.0


def test_l3_funnel_classification():
    df = pd.DataFrame([
        {"ts_code": "A", "pe_ttm": 15.0, "pb": 2.0, "kcf_to_ni_pct": 90.0, "kcf_yoy_pct": 12.0},
        {"ts_code": "B", "pe_ttm": 15.0, "pb": 2.0, "kcf_to_ni_pct": 75.0, "kcf_yoy_pct": -5.0},
        {"ts_code": "C", "pe_ttm": 15.0, "pb": 2.0, "kcf_to_ni_pct": 55.0, "kcf_yoy_pct": 20.0},
        {"ts_code": "D", "pe_ttm": 15.0, "pb": 2.0, "kcf_to_ni_pct": 90.0, "kcf_yoy_pct": -25.0},
        {"ts_code": "E", "pe_ttm": 45.0, "pb": 2.0, "kcf_to_ni_pct": 95.0, "kcf_yoy_pct": 30.0},
    ])
    out = classify_l3_funnel(df).set_index("ts_code")
    assert out.loc["A", "pit_rating"] == "BUY-High"
    assert out.loc["B", "pit_rating"] == "BUY-Medium"
    assert out.loc["C", "pit_rating"] == "WATCH"
    assert out.loc["D", "pit_rating"] == "HOLD"
    assert out.loc["E", "pit_rating"] == "L1_ONLY"


def test_retention_median_selector_respects_buffer_and_industry_cap():
    rows = []
    for i in range(20):
        rows.append({
            "ts_code": f"0000{i:02d}.SZ",
            "industry": f"IND_{i % 4}",
            "mcap_yi": 80.0 + i,
            "pe_ttm": 10.0 + i,
            "roe_ann": 10.0 + (i % 7),
            "pb": 1.5 + 0.1 * i,
        })
    df_l3 = pd.DataFrame(rows)
    prev = ["000000.SZ", "000001.SZ", "000002.SZ"]
    chosen = select_retention_median(df_l3, prev_syms=prev, target_n=8, max_per_ind=2)
    assert len(chosen) == 8
    assert set(prev).issubset(set(chosen["ts_code"]))
    assert chosen["industry"].value_counts().max() <= 2


def test_simulate_strict_skips_limit_up_and_defers_limit_down():
    dates = ["20240506", "20240507", "20240508", "20240509", "20240510"]
    close_hfq = pd.DataFrame({"A": [10, 11, 11, 10, 10], "B": [10, 10, 10.5, 11, 11]}, index=dates, dtype=float)
    open_hfq = pd.DataFrame({"A": [10, 11, 11, 10, 10], "B": [10, 10, 10.5, 11, 11]}, index=dates, dtype=float)
    raw_open = open_hfq.copy()
    raw_high = close_hfq.copy()
    raw_low = open_hfq.copy()
    vol = pd.DataFrame({"A": [100]*5, "B": [100]*5}, index=dates, dtype=float)
    # Stock A is one-word limit-up on T+1 entry (20240507)
    up_lim = pd.DataFrame({"A": [11, 11, 12.1, 12.1, 11], "B": [11, 11, 11, 11.55, 12.1]}, index=dates, dtype=float)
    dn_lim = pd.DataFrame({"A": [9, 9, 9.9, 9.9, 9], "B": [9, 9, 9, 9.45, 9.9]}, index=dates, dtype=float)

    h = {"20240506": pd.DataFrame([{"ts_code": "A", "size_tier": "大盘(>=100亿)"}, {"ts_code": "B", "size_tier": "大盘(>=100亿)"}])}
    nav, logs = simulate_tushare_strict(
        h, ["20240506"], dates, close_hfq, open_hfq, raw_open, raw_high, raw_low, vol, up_lim, dn_lim,
        exec_mode="t1_open", filter_limit=True, cost_mult=1.0,
    )
    assert logs[0]["skipped_limit_up"] == 1
    assert logs[0]["n_stocks"] == 1
    assert assign_size_tier(120.0) == "大盘(>=100亿)"


def test_pit_name_map_does_not_leak_future_st_name():
    nc = pd.DataFrame([
        {"ts_code": "000999.SZ", "name": "健康科技", "start_date": "20180101", "end_date": "20231231"},
        {"ts_code": "000999.SZ", "name": "*ST健康", "start_date": "20240101", "end_date": None},
    ])
    sb = pd.DataFrame([
        {"ts_code": "000999.SZ", "name": "*ST健康"},
        {"ts_code": "000888.SZ", "name": "纯新稳健"},
    ])
    nm = build_pit_name_map(nc, sb)
    assert get_pit_name(nm, "000999.SZ", "20190506") == "健康科技"
    assert get_pit_name(nm, "000999.SZ", "20240601") == "*ST健康"
    assert get_pit_name(nm, "000888.SZ", "20190506") == "纯新稳健"
