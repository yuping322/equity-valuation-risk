from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today
import os
import time
from datetime import date, datetime, timedelta

import pandas as pd

from equity_valuation_risk.earnings.domain.models import EarningsEventSnapshot
from equity_valuation_risk.earnings.storage.providers import MarketDataProvider
from equity_valuation_risk.common.numerics import finite_float, safe_int


def resolve_candidate_periods(trade_date: date) -> list[str]:
    """
    根据公告/交易日期推断当月可能发布的全部业绩预告/财报报告期（覆盖全年四季，避免硬编码漏期）：
    - 1~4月：上年年报(1231) + 当年一季报(0331)
    - 5~8月：当年中报(0630)（6~8月密集，5月偶有提前预告）
    - 9~10月：当年三季报(0930)
    - 11~12月：当年年报预告(1231)
    """
    y = trade_date.year
    m = trade_date.month
    if m <= 4:
        return [f"{y - 1}1231", f"{y}0331"]
    if m <= 8:
        return [f"{y}0630"]
    if m <= 10:
        return [f"{y}0930"]
    return [f"{y}1231"]


class TushareAkshareProvider(MarketDataProvider):
    """
    结合 Tushare Pro（业绩预告、日线行情、财报、龙虎榜）与 AkShare（一致预期兜底）的实盘/回测数据层。
    """

    def __init__(self, ts_token: str | None = None, sleep_sec: float = 0.12):
        try:
            import tushare as ts
        except ImportError as exc:
            raise ImportError("TushareAkshareProvider 需要安装 tushare（pip install tushare）") from exc

        token = ts_token or os.getenv("TUSHARE_TOKEN")
        if not token:
            raise ValueError("请设置环境变量 TUSHARE_TOKEN 或传入 ts_token")
        ts.set_token(token)
        self.pro = ts.pro_api()
        self.sleep_sec = sleep_sec

        self._cal_cache: list[date] = []
        self._daily_cache: dict[tuple[str, str, str], pd.DataFrame] = {}
        self._lhb_cache: dict[str, pd.DataFrame] = {}
        self._fina_cache: dict[str, dict] = {}
        self._consensus_cache: dict[str, dict] = {}

    def _throttle(self) -> None:
        if self.sleep_sec > 0:
            time.sleep(self.sleep_sec)

    def _get_trading_calendar(self, start: date, end: date) -> list[date]:
        if not self._cal_cache or start < self._cal_cache[0] or end > self._cal_cache[-1]:
            self._throttle()
            df = self.pro.trade_cal(
                exchange="SSE",
                start_date=(start - timedelta(days=60)).strftime("%Y%m%d"),
                end_date=(end + timedelta(days=60)).strftime("%Y%m%d"),
                is_open="1",
            )
            fetched = [datetime.strptime(d, "%Y%m%d").date() for d in df["cal_date"].tolist()]
            self._cal_cache = sorted(set(self._cal_cache).union(fetched))
        return self._cal_cache

    def _next_trade_date(self, d: date) -> date:
        cal = self._get_trading_calendar(d, d + timedelta(days=15))
        for td in cal:
            if td > d:
                return td
        return d + timedelta(days=1)

    def _get_stock_daily(self, ts_code: str, center_date: date) -> pd.DataFrame:
        start_s = (center_date - timedelta(days=60)).strftime("%Y%m%d")
        end_s = (center_date + timedelta(days=45)).strftime("%Y%m%d")
        cache_key = (ts_code, start_s, end_s)
        if cache_key in self._daily_cache:
            return self._daily_cache[cache_key]
        self._throttle()
        df = self.pro.daily(ts_code=ts_code, start_date=start_s, end_date=end_s)
        if df is None or df.empty:
            self._daily_cache[cache_key] = pd.DataFrame()
            return self._daily_cache[cache_key]
        df = df.sort_values("trade_date").reset_index(drop=True)
        self._daily_cache[cache_key] = df
        return df

    def _get_lhb_features(self, ts_code: str, t0_str: str) -> tuple[bool, bool, bool, float]:
        if t0_str not in self._lhb_cache:
            self._throttle()
            try:
                df = self.pro.top_inst(trade_date=t0_str)
                self._lhb_cache[t0_str] = df if df is not None else pd.DataFrame()
            except Exception:
                self._lhb_cache[t0_str] = pd.DataFrame()

        df_day = self._lhb_cache[t0_str]
        if df_day.empty:
            return False, False, False, 0.0

        sub = df_day[df_day["ts_code"] == ts_code]
        if sub.empty:
            return False, False, False, 0.0

        exalter_col = sub["exalter"].astype(str)
        is_inst = exalter_col.str.contains("机构|沪股通|深股通", na=False)
        inst_buy = bool((is_inst & (sub["buy"].fillna(0) > 0)).any())
        inst_sell = bool((is_inst & (sub["sell"].fillna(0) > 0)).any())
        net_buy_wan = float(sub["net_buy"].fillna(0).sum()) / 1e4
        return True, inst_buy, inst_sell, net_buy_wan

    def _get_financial_forensics_fields(self, ts_code: str, ann_date_str: str) -> dict:
        cache_key = f"{ts_code}_{ann_date_str[:6]}"
        if cache_key in self._fina_cache:
            return self._fina_cache[cache_key]

        res: dict[str, float | None] = {
            "ttm_ocf_to_np": None,
            "ar_yoy_minus_rev_yoy": None,
            "goodwill_to_equity": None,
            "inventory_days_yoy": None,
        }
        try:
            self._throttle()
            fi = self.pro.fina_indicator(
                ts_code=ts_code,
                fields="ann_date,end_date,ocfps,eps,invturn_days,tr_yoy",
            )
            latest_rev_yoy: float | None = None
            if fi is not None and not fi.empty:
                fi = fi[fi["ann_date"] < ann_date_str].sort_values(["end_date", "ann_date"], ascending=[False, False]).drop_duplicates(subset=["end_date"], keep="first")
                if not fi.empty:
                    latest = fi.iloc[0]
                    if pd.notna(latest.get("ocfps")) and pd.notna(latest.get("eps")) and abs(float(latest["eps"])) > 1e-4:
                        res["ttm_ocf_to_np"] = float(latest["ocfps"]) / float(latest["eps"])
                    if pd.notna(latest.get("tr_yoy")):
                        latest_rev_yoy = float(latest["tr_yoy"]) / 100.0
                    # 计算去年同期存货周转天数同比变化
                    latest_end = str(latest["end_date"])
                    prev_year_end = f"{int(latest_end[:4]) - 1}{latest_end[4:]}"
                    prev_row = fi[fi["end_date"] == prev_year_end]
                    if not prev_row.empty and pd.notna(latest.get("invturn_days")) and pd.notna(prev_row.iloc[0].get("invturn_days")):
                        prev_days = float(prev_row.iloc[0]["invturn_days"])
                        if prev_days > 1e-4:
                            res["inventory_days_yoy"] = (float(latest["invturn_days"]) - prev_days) / prev_days

            self._throttle()
            bs = self.pro.balancesheet(
                ts_code=ts_code,
                fields="ann_date,end_date,goodwill,total_hldr_eqy_exc_min_int,accounts_receiv",
            )
            if bs is not None and not bs.empty:
                bs = bs[bs["ann_date"] < ann_date_str].sort_values(["end_date", "ann_date"], ascending=[False, False]).drop_duplicates(subset=["end_date"], keep="first")
                if not bs.empty:
                    latest_bs = bs.iloc[0]
                    gw = float(latest_bs["goodwill"]) if pd.notna(latest_bs.get("goodwill")) else 0.0
                    eq = float(latest_bs["total_hldr_eqy_exc_min_int"]) if pd.notna(latest_bs.get("total_hldr_eqy_exc_min_int")) else 0.0
                    if eq > 0:
                        res["goodwill_to_equity"] = gw / eq
                    # 计算应收账款增速 - 营收增速
                    latest_end = str(latest_bs["end_date"])
                    prev_year_end = f"{int(latest_end[:4]) - 1}{latest_end[4:]}"
                    prev_bs = bs[bs["end_date"] == prev_year_end]
                    if (
                        latest_rev_yoy is not None
                        and not prev_bs.empty
                        and pd.notna(latest_bs.get("accounts_receiv"))
                        and pd.notna(prev_bs.iloc[0].get("accounts_receiv"))
                    ):
                        prev_ar = float(prev_bs.iloc[0]["accounts_receiv"])
                        if prev_ar > 1e-4:
                            ar_yoy = (float(latest_bs["accounts_receiv"]) - prev_ar) / prev_ar
                            res["ar_yoy_minus_rev_yoy"] = ar_yoy - latest_rev_yoy
        except Exception:
            pass

        self._fina_cache[cache_key] = res
        return res

    def _get_consensus(self, ts_code: str, ann_date: date, report_year: str) -> tuple[float | None, int, int]:
        cache_key = f"{ts_code}_{report_year}_{ann_date.isoformat()}"
        if cache_key in self._consensus_cache:
            c = self._consensus_cache[cache_key]
            return c["np"], c["cnt"], c["days"]

        np_wan, cnt, days = None, 0, 999
        try:
            self._throttle()
            start_s = (ann_date - timedelta(days=180)).strftime("%Y%m%d")
            end_s = (ann_date - timedelta(days=1)).strftime("%Y%m%d")
            rc = self.pro.report_rc(ts_code=ts_code, start_date=start_s, end_date=end_s)
            if rc is not None and not rc.empty:
                rc = rc[rc["quarter"].astype(str).str.startswith(report_year)]
                if not rc.empty and "np" in rc.columns:
                    valid_np = rc["np"].dropna()
                    if not valid_np.empty:
                        np_wan = float(valid_np.median())
                        cnt = int(rc["org_name"].nunique()) if "org_name" in rc.columns else len(valid_np)
                        latest_dt = datetime.strptime(str(rc["report_date"].max()), "%Y%m%d").date()
                        days = max(0, (ann_date - latest_dt).days)
        except Exception:
            pass

        # 仅在实时近端（非历史回测）时使用 AkShare 兜底，防止历史回测引入未来函数
        if np_wan is None and abs((shanghai_today() - ann_date).days) <= 45:
            try:
                import akshare as ak

                symbol = ts_code.split(".")[0]
                ak_df = ak.stock_profit_forecast_ths(symbol=symbol, indicator="预测年报净利润")
                if ak_df is not None and not ak_df.empty and "年度" in ak_df.columns:
                    row = ak_df[ak_df["年度"].astype(str).str.contains(report_year)]
                    if not row.empty:
                        val = finite_float(row.iloc[0].get("均值"))
                        if val is not None:
                            np_wan = val * 1e4
                            cnt = safe_int(row.iloc[0].get("预测机构数"), 1)
                            days = 30
            except Exception:
                pass

        self._consensus_cache[cache_key] = {"np": np_wan, "cnt": cnt, "days": days}
        return np_wan, cnt, days

    def fetch_forecast_batch(
        self,
        period: str,
        limit: int = 100,
        target_date: date | None = None,
    ) -> list[EarningsEventSnapshot]:
        self._throttle()
        fc = self.pro.forecast(period=period)
        if fc is None or fc.empty:
            return []

        fc = fc.dropna(subset=["ts_code", "ann_date", "net_profit_min", "net_profit_max"]).copy()
        fc["ann_date"] = fc["ann_date"].astype(str).str.strip().str.slice(0, 8)
        fc = fc.sort_values(["ann_date", "ts_code"], ascending=[False, True]).drop_duplicates(
            subset=["ts_code"], keep="first"
        )
        if target_date is not None:
            # Restrict to announcements whose t0_trade_date can equal target_date (within ~15 calendar days prior)
            min_ann = (target_date - timedelta(days=15)).strftime("%Y%m%d")
            max_ann = target_date.strftime("%Y%m%d")
            fc = fc[(fc["ann_date"] >= min_ann) & (fc["ann_date"] <= max_ann)]
        fc = fc.head(limit)

        snapshots: list[EarningsEventSnapshot] = []
        report_year = period[:4]

        for _, row in fc.iterrows():
            ts_code = str(row["ts_code"])
            ann_str = str(row["ann_date"])
            ann_d = datetime.strptime(ann_str, "%Y%m%d").date()
            t0_d = self._next_trade_date(ann_d)
            t0_str = t0_d.strftime("%Y%m%d")

            daily = self._get_stock_daily(ts_code, t0_d)
            if daily.empty or t0_str not in daily["trade_date"].values:
                continue

            idx = daily.index[daily["trade_date"] == t0_str][0]
            if idx < 20:
                continue

            t0_bar = daily.iloc[idx]
            prev_bar = daily.iloc[idx - 1]
            pre_10_bar = daily.iloc[idx - 10]
            vol_20d_mean = float(daily.iloc[idx - 20 : idx]["amount"].mean())

            open_p = float(t0_bar["open"])
            close_p = float(t0_bar["close"])
            high_p = float(t0_bar["high"])
            low_p = float(t0_bar["low"])
            pre_close = float(prev_bar["close"])

            body = max(abs(close_p - open_p), open_p * 0.002)
            upper_shadow = max(0.0, high_p - max(open_p, close_p))
            is_one_word = (abs(high_p - low_p) < 1e-4) and (float(t0_bar["pct_chg"]) >= 9.5)

            on_lhb, inst_buy, inst_sell, lhb_net = self._get_lhb_features(ts_code, t0_str)
            fina = self._get_financial_forensics_fields(ts_code, ann_str)
            cons_np, analyst_cnt, cons_days = self._get_consensus(ts_code, ann_d, report_year)

            np_mid = (float(row["net_profit_min"]) + float(row["net_profit_max"])) / 2.0
            p_min = float(row["p_change_min"]) if pd.notna(row["p_change_min"]) else 0.0
            p_max = float(row["p_change_max"]) if pd.notna(row["p_change_max"]) else p_min
            np_yoy = ((p_min + p_max) / 2.0) / 100.0
            last_np = float(row["last_parent_net"]) if pd.notna(row["last_parent_net"]) else None

            snapshots.append(
                EarningsEventSnapshot(
                    stock_code=ts_code,
                    stock_name=ts_code,
                    notice_datetime=datetime.combine(ann_d, datetime.min.time()),
                    t0_trade_date=t0_d,
                    report_period=period,
                    forecast_np_mid=np_mid,
                    forecast_np_yoy=np_yoy,
                    forecast_deducted_np_yoy=None,
                    consensus_np=cons_np,
                    analyst_count=analyst_cnt,
                    days_since_consensus_update=cons_days,
                    implied_anchor_np=last_np,
                    pre_10d_return=(pre_close / float(pre_10_bar["close"]) - 1.0),
                    t0_open_gap=(open_p / pre_close - 1.0),
                    t0_intraday_return=(close_p / open_p - 1.0),
                    t0_close_return=float(t0_bar["pct_chg"]) / 100.0,
                    t0_upper_shadow_ratio=(upper_shadow / body),
                    t0_vol_ratio_20d=(float(t0_bar["amount"]) / vol_20d_mean) if vol_20d_mean > 0 else 1.0,
                    t0_is_limit_up_one_word=is_one_word,
                    on_lhb=on_lhb,
                    lhb_inst_buy_exists=inst_buy,
                    lhb_inst_sell_exists=inst_sell,
                    lhb_net_buy_amount=lhb_net,
                    ttm_ocf_to_np=fina["ttm_ocf_to_np"],
                    ar_yoy_minus_rev_yoy=fina["ar_yoy_minus_rev_yoy"],
                    goodwill_to_equity=fina["goodwill_to_equity"],
                    inventory_days_yoy=fina["inventory_days_yoy"],
                )
            )
        return snapshots

    def fetch_daily_events(self, trade_date: date) -> list[EarningsEventSnapshot]:
        events: list[EarningsEventSnapshot] = []
        seen: set[tuple[str, str]] = set()
        for period in resolve_candidate_periods(trade_date):
            for ev in self.fetch_forecast_batch(period=period, limit=500, target_date=trade_date):
                key = (ev.stock_code, ev.report_period)
                if ev.t0_trade_date == trade_date and key not in seen:
                    seen.add(key)
                    events.append(ev)
        return events

    def fetch_forward_returns(
        self, stock_code: str, t0_date: date, horizons: list[int] | None = None
    ) -> dict[int, float]:
        if horizons is None:
            horizons = [5, 10, 20]
        daily = self._get_stock_daily(stock_code, t0_date)
        t0_str = t0_date.strftime("%Y%m%d")
        if daily.empty or t0_str not in daily["trade_date"].values:
            return {}
        idx = daily.index[daily["trade_date"] == t0_str][0]
        if idx + 1 >= len(daily):
            return {}
        entry_price = float(daily.iloc[idx + 1]["open"])
        if entry_price <= 0:
            return {}

        res: dict[int, float] = {}
        for h in horizons:
            exit_idx = idx + h
            if exit_idx < len(daily):
                exit_price = float(daily.iloc[exit_idx]["close"])
                res[h] = round(exit_price / entry_price - 1.0, 4)
        return res
