#!/usr/bin/env python3
"""Tushare Pro Strict PIT Data Acquisition — Part 1:
Universe (Listed + Delisted), Full Namechange (Daily ST/*ST), Trade Cal,
Benchmarks (HS300/ZZ500/ZZ1000), 25-Period As-First-Reported Financials (update_flag=0),
and 25-Period PIT daily_basic Valuations (2018-11-01 ~ 2026-12-18)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pandas as pd

CACHE = Path("artifacts/tushare_pit_cache")
_PRO_CLIENT = None


def _get_pro():
    global _PRO_CLIENT
    if _PRO_CLIENT is None:
        import tushare as ts

        _PRO_CLIENT = ts.pro_api(os.environ["TUSHARE_TOKEN"])
    return _PRO_CLIENT


class _LazyPro:
    def __getattr__(self, name: str):
        return getattr(_get_pro(), name)


pro = _LazyPro()

# 25 rebalance periods: 12 OOS (2018-11 ~ 2022-09) + 13 IS (2022-11 ~ 2026-11)
# Each tuple: (nominal_reb_date, report_period_end, prev_yr_period, period_label, segment)
REBALANCE_SCHEDULE = [
    # OOS 12 periods (2018-11 ~ 2022-11)
    ("20181101", "20180930", "20170930", "2018Q3", "OOS"),
    ("20190506", "20190331", "20180331", "2018AR+19Q1", "OOS"),
    ("20190902", "20190630", "20180630", "2019H1", "OOS"),
    ("20191101", "20190930", "20180930", "2019Q3", "OOS"),
    ("20200506", "20200331", "20190331", "2019AR+20Q1", "OOS"),
    ("20200901", "20200630", "20190630", "2020H1", "OOS"),
    ("20201102", "20200930", "20190930", "2020Q3", "OOS"),
    ("20210506", "20210331", "20200331", "2020AR+21Q1", "OOS"),
    ("20210901", "20210630", "20200630", "2021H1", "OOS"),
    ("20211101", "20210930", "20200930", "2021Q3", "OOS"),
    ("20220505", "20220331", "20210331", "2021AR+22Q1", "OOS"),
    ("20220901", "20220630", "20210630", "2022H1", "OOS"),
    # IS 13 periods (2022-11 ~ 2026-12)
    ("20221101", "20220930", "20210930", "2022Q3", "IS"),
    ("20230504", "20230331", "20220331", "2022AR+23Q1", "IS"),
    ("20230901", "20230630", "20220630", "2023H1", "IS"),
    ("20231101", "20230930", "20220930", "2023Q3", "IS"),
    ("20240506", "20240331", "20230331", "2023AR+24Q1", "IS"),
    ("20240902", "20240630", "20230630", "2024H1", "IS"),
    ("20241101", "20240930", "20230930", "2024Q3", "IS"),
    ("20250506", "20250331", "20240331", "2024AR+25Q1", "IS"),
    ("20250901", "20250630", "20240630", "2025H1", "IS"),
    ("20251103", "20250930", "20240930", "2025Q3", "IS"),
    ("20260506", "20260331", "20250331", "2025AR+26Q1", "IS"),
    ("20260901", "20260630", "20250630", "2026H1", "IS"),
    ("20261102", "20260930", "20250930", "2026Q3", "IS"),
]


def call_retry(fn, label: str, max_retry: int = 4):
    for attempt in range(max_retry):
        try:
            res = fn()
            if res is not None:
                return res
        except Exception as e:
            wait = 1.5 * (attempt + 1)
            print(f"  [retry {attempt+1}] {label}: {e} (sleep {wait}s)")
            time.sleep(wait)
    raise RuntimeError(f"Failed after retries: {label}")


def main():
    CACHE.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    # 1. Stock Basic (Listed + Delisted + Paused)
    sb_path = CACHE / "stock_basic_all.parquet"
    if not sb_path.exists():
        dfs = []
        for st in ["L", "D", "P"]:
            df = call_retry(
                lambda s=st: pro.stock_basic(
                    exchange="", list_status=s,
                    fields="ts_code,symbol,name,area,industry,market,list_status,list_date,delist_date"
                ),
                f"stock_basic_{st}",
            )
            dfs.append(df)
        sb = pd.concat(dfs, ignore_index=True).drop_duplicates(subset=["ts_code"])
        sb.to_parquet(sb_path, index=False)
        print(f"[1] stock_basic_all: {len(sb)} rows (L={(sb.list_status=='L').sum()}, D={(sb.list_status=='D').sum()})")
    else:
        sb = pd.read_parquet(sb_path)
        print(f"[1] stock_basic_all cached: {len(sb)} rows")

    # 2. Full Namechange History (chunked across years to guarantee zero 5000-row truncation)
    nc_path = CACHE / "namechange_all.parquet"
    if not nc_path.exists():
        nc_chunks = []
        windows = [
            ("19900101", "20091231"),
            ("20100101", "20141231"),
            ("20150101", "20171231"),
            ("20180101", "20201231"),
            ("20210101", "20231231"),
            ("20240101", "20261231"),
        ]
        for s, e in windows:
            df = call_retry(
                lambda sd=s, ed=e: pro.namechange(start_date=sd, end_date=ed, fields="ts_code,name,start_date,end_date,ann_date,change_reason"),
                f"namechange_{s}_{e}",
            )
            nc_chunks.append(df)
            time.sleep(0.15)
        nc = pd.concat(nc_chunks, ignore_index=True).drop_duplicates(subset=["ts_code", "name", "start_date"])
        nc.to_parquet(nc_path, index=False)
        print(f"[2] namechange_all: {len(nc)} rows across {nc['ts_code'].nunique()} stocks")
    else:
        nc = pd.read_parquet(nc_path)
        print(f"[2] namechange_all cached: {len(nc)} rows")

    # 3. Trade Calendar & Benchmarks (HS300, ZZ500, ZZ1000)
    cal_path = CACHE / "trade_cal.parquet"
    if not cal_path.exists():
        cal = call_retry(lambda: pro.trade_cal(exchange="SSE", start_date="20181001", end_date="20261231"), "trade_cal")
        cal.to_parquet(cal_path, index=False)
    else:
        cal = pd.read_parquet(cal_path)
    open_days = sorted(cal[cal["is_open"] == 1]["cal_date"].tolist())
    print(f"[3] trade_cal open days (2018-10 ~ 2026-12): {len(open_days)}")

    bm_path = CACHE / "benchmarks_ts.parquet"
    if not bm_path.exists():
        bms = []
        for code, cname in [("000300.SH", "沪深300"), ("000905.SH", "中证500"), ("000852.SH", "中证1000")]:
            df = call_retry(
                lambda c=code: pro.index_daily(ts_code=c, start_date="20181015", end_date="20261218", fields="ts_code,trade_date,open,close,pct_chg"),
                f"index_{code}",
            )
            df["index_name"] = cname
            bms.append(df)
            time.sleep(0.15)
        bm = pd.concat(bms, ignore_index=True)
        bm.to_parquet(bm_path, index=False)
        print(f"[4] benchmarks_ts: {len(bm)} rows")
    else:
        bm = pd.read_parquet(bm_path)
        print(f"[4] benchmarks_ts cached: {len(bm)} rows")

    # 4. PIT daily_basic on all 25 T0 rebalance dates
    db_path = CACHE / "daily_basic_25rebs.parquet"
    if not db_path.exists():
        db_list = []
        for nom_reb, period, _, plabel, seg in REBALANCE_SCHEDULE:
            # First trading day >= nom_reb
            t0_day = next(d for d in open_days if d >= nom_reb)
            df = call_retry(
                lambda d=t0_day: pro.daily_basic(
                    trade_date=d,
                    fields="ts_code,trade_date,close,turnover_rate,pe,pe_ttm,pb,ps_ttm,total_mv,circ_mv",
                ),
                f"daily_basic_{t0_day}",
            )
            df["nominal_reb"] = nom_reb
            df["period_label"] = plabel
            db_list.append(df)
            time.sleep(0.15)
        db_all = pd.concat(db_list, ignore_index=True)
        db_all.to_parquet(db_path, index=False)
        print(f"[5] daily_basic_25rebs: {len(db_all)} rows across 25 rebalance dates")
    else:
        db_all = pd.read_parquet(db_path)
        print(f"[5] daily_basic_25rebs cached: {len(db_all)} rows")

    # 5. Strict As-First-Reported PIT Financials (fina_indicator_vip + income_vip)
    # Needed periods: all 25 report periods + their 1-year-prior periods + corresponding annual reports for May rebalances
    periods_needed = sorted(
        set([p for _, p, _, _, _ in REBALANCE_SCHEDULE] + [pp for _, _, pp, _, _ in REBALANCE_SCHEDULE])
    )
    print(f"[6] Fetching PIT financials for {len(periods_needed)} report periods: {periods_needed[0]} -> {periods_needed[-1]}")

    fi_path = CACHE / "fina_indicator_pit.parquet"
    if not fi_path.exists():
        fi_chunks = []
        fi_fields = "ts_code,ann_date,end_date,roe,roe_dt,netprofit_margin,grossprofit_margin,ocfps,profit_dedt,debt_to_assets,q_profit_yoy,dt_netprofit_yoy,update_flag"
        for p in periods_needed:
            # Fetch BOTH update_flag=0 (original first filing) and update_flag=1 (restated)
            # So we can strictly prefer update_flag=0, and only fall back to update_flag=1 if ann_date <= reb_date and flag=0 missing!
            for uf in ["0", "1"]:
                df = call_retry(
                    lambda per=p, flag=uf: pro.fina_indicator_vip(period=per, update_flag=flag, fields=fi_fields),
                    f"fi_{p}_uf{uf}",
                )
                if len(df) > 0:
                    fi_chunks.append(df)
                time.sleep(0.12)
        fi_all = pd.concat(fi_chunks, ignore_index=True)
        fi_all.to_parquet(fi_path, index=False)
        print(f"    fina_indicator_pit saved: {len(fi_all)} rows")
    else:
        fi_all = pd.read_parquet(fi_path)
        print(f"    fina_indicator_pit cached: {len(fi_all)} rows")

    inc_path = CACHE / "income_pit.parquet"
    if not inc_path.exists():
        inc_chunks = []
        inc_fields = "ts_code,ann_date,f_ann_date,end_date,report_type,total_revenue,n_income_attr_p,update_flag"
        for p in periods_needed:
            for uf in ["0", "1"]:
                df = call_retry(
                    lambda per=p, flag=uf: pro.income_vip(period=per, report_type="1", update_flag=flag, fields=inc_fields),
                    f"inc_{p}_uf{uf}",
                )
                if len(df) > 0:
                    inc_chunks.append(df)
                time.sleep(0.12)
        inc_all = pd.concat(inc_chunks, ignore_index=True)
        inc_all.to_parquet(inc_path, index=False)
        print(f"    income_pit saved: {len(inc_all)} rows")
    else:
        inc_all = pd.read_parquet(inc_path)
        print(f"    income_pit cached: {len(inc_all)} rows")

    print(f"[DONE Part 1] Elapsed: {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
