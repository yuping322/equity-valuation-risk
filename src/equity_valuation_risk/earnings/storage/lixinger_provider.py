from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from equity_valuation_risk.common.lixinger_client import (
    query_json,
    resolve_lixinger_token,
)
from equity_valuation_risk.earnings.domain.models import EarningsEventSnapshot
from equity_valuation_risk.earnings.storage.providers import MarketDataProvider
from equity_valuation_risk.earnings.storage.tushare_akshare_provider import (
    resolve_candidate_periods,
)
from equity_valuation_risk.common.numerics import safe_int


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or val == "" or (isinstance(val, float) and np.isnan(val)):
        return None
    try:
        num = float(val)
        return num if np.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _normalize_code(raw_code: str) -> tuple[str, str]:
    """返回 (6位纯代码, 带交易所后缀标准代码)。"""
    s = str(raw_code).strip().upper()
    pure = s.split(".")[0].zfill(6)
    if "." in s:
        return pure, s
    if pure.startswith(("4", "8", "92")):
        return pure, f"{pure}.BJ"
    if pure.startswith(("6", "90")):
        return pure, f"{pure}.SH"
    return pure, f"{pure}.SZ"


def _extract_nested_t(node: Any) -> float | None:
    if isinstance(node, dict):
        return _to_float(node.get("t"))
    return _to_float(node)


def compute_forensics_from_lixinger_fs(
    rows: list[dict[str, Any]],
    as_of_date: date,
) -> dict[str, float | None]:
    """
    从理杏仁 `cn/company/fs/non_financial` 返回的季报/年报记录中，严格按 PIT (< as_of_date) 计算 4 个排雷字段：
    - ttm_ocf_to_np: 经营现金流 / 归母净利润
    - ar_yoy_minus_rev_yoy: 应收账款同比增速 - 营业收入同比增速
    - goodwill_to_equity: 商誉 / 归母净资产
    - inventory_days_yoy: 存货周转天数同比变化（通过 inv/cost 同比近似）
    """
    res: dict[str, float | None] = {
        "ttm_ocf_to_np": None,
        "ar_yoy_minus_rev_yoy": None,
        "goodwill_to_equity": None,
        "inventory_days_yoy": None,
    }
    cutoff = as_of_date.isoformat()
    parsed: list[dict[str, Any]] = []
    for r in rows:
        dt = str(r.get("date", ""))[:10]
        pit_dt = str(
            r.get("reportDate")
            or r.get("announcementDate")
            or r.get("declarationDate")
            or dt
        ).strip()[:10]
        if not dt or not pit_dt or pit_dt >= cutoff:
            continue
        q = r.get("q") or {}
        ps, bs, cfs = q.get("ps") or {}, q.get("bs") or {}, q.get("cfs") or {}
        parsed.append(
            {
                "date": dt,
                "revenue": _extract_nested_t(ps.get("oi")),
                "cost": _extract_nested_t(ps.get("oc")),
                "net_income": _extract_nested_t(ps.get("npatoshopc")) if _extract_nested_t(ps.get("npatoshopc")) is not None else _extract_nested_t(ps.get("np")),
                "equity": _extract_nested_t(bs.get("teatoshopc")) if _extract_nested_t(bs.get("teatoshopc")) is not None else _extract_nested_t(bs.get("te")),
                "ar": _extract_nested_t(bs.get("ar")),
                "inv": _extract_nested_t(bs.get("inv")),
                "gw": _extract_nested_t(bs.get("gw")),
                "ocf": _extract_nested_t(cfs.get("ncffoa")),
            }
        )

    if not parsed:
        return res

    parsed.sort(key=lambda x: x["date"], reverse=True)
    latest = parsed[0]

    if latest["ocf"] is not None and latest["net_income"] is not None and latest["net_income"] > 1e-4:
        res["ttm_ocf_to_np"] = latest["ocf"] / latest["net_income"]

    if latest["gw"] is not None and latest["equity"] is not None and latest["equity"] > 1e-4:
        res["goodwill_to_equity"] = latest["gw"] / latest["equity"]

    prev_year_dt = f"{int(latest['date'][:4]) - 1}{latest['date'][4:]}"
    prev_match = next((p for p in parsed[1:] if p["date"] == prev_year_dt), None)
    if prev_match:
        if (
            latest["ar"] is not None
            and prev_match["ar"] is not None
            and prev_match["ar"] > 1e-4
            and latest["revenue"] is not None
            and prev_match["revenue"] is not None
            and prev_match["revenue"] > 1e-4
        ):
            ar_yoy = (latest["ar"] - prev_match["ar"]) / prev_match["ar"]
            rev_yoy = (latest["revenue"] - prev_match["revenue"]) / prev_match["revenue"]
            res["ar_yoy_minus_rev_yoy"] = ar_yoy - rev_yoy

        if (
            latest["inv"] is not None
            and latest["cost"] is not None
            and latest["cost"] > 1e-4
            and prev_match["inv"] is not None
            and prev_match["cost"] is not None
            and prev_match["cost"] > 1e-4
        ):
            curr_ratio = latest["inv"] / latest["cost"]
            prev_ratio = prev_match["inv"] / prev_match["cost"]
            if prev_ratio > 1e-6:
                res["inventory_days_yoy"] = (curr_ratio - prev_ratio) / prev_ratio

    return res


def extract_valuation_percentile(row: dict[str, Any]) -> float | None:
    """从理杏仁 `cn/company/fundamental/non_financial` 响应中提取估值分位点 [0, 1]。"""
    for key in ("pe_ttm.y5.cvpos", "pe_ttm.y3.cvpos", "pb.y5.cvpos", "pb.y3.cvpos"):
        val = _to_float(row.get(key))
        if val is not None:
            return float(np.clip(val / 100.0 if val > 1.0 else val, 0.0, 1.0))
    for metric in ("pe_ttm", "pb"):
        m_node = row.get(metric)
        if isinstance(m_node, dict):
            for gran in ("y5", "y3", "y10"):
                g_node = m_node.get(gran)
                if isinstance(g_node, dict):
                    val = _to_float(g_node.get("cvpos"))
                    if val is not None:
                        return float(np.clip(val / 100.0 if val > 1.0 else val, 0.0, 1.0))
    return None


class LixingerEarningsProvider(MarketDataProvider):
    """
    零 Tushare 依赖的主观基本面数据层：
    - 业绩预告：AkShare 东方财富 `stock_yjyg_em`（同时提取归母净利润与扣非净利润预告）
    - 一致预期：AkShare 同花顺 `stock_profit_forecast_ths`（带实时近端防未来函数保护）
    - 财务排雷与估值分位：复用 `equity_valuation_risk.common.lixinger_client`（无 Token 时优雅降级为 None）
    """

    def __init__(
        self,
        lixinger_token: str | None = None,
        timeout: float = 20.0,
        lixinger_post_fn: Callable[[str, dict[str, Any]], list[dict[str, Any]]] | None = None,
        yjyg_fetcher: Callable[[str], pd.DataFrame] | None = None,
        consensus_fetcher: Callable[[str, str], tuple[float | None, int, int]] | None = None,
    ):
        self.token = resolve_lixinger_token(lixinger_token)
        self.timeout = timeout
        self._post_fn = lixinger_post_fn or self._default_lixinger_post
        self._yjyg_fetcher = yjyg_fetcher or self._default_fetch_yjyg
        self._consensus_fetcher = consensus_fetcher or self._default_fetch_consensus
        self._fs_cache: dict[str, dict[str, float | None]] = {}
        self._val_cache: dict[str, float | None] = {}

    def _default_lixinger_post(self, endpoint: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if not self.token:
            return []
        try:
            body = query_json(
                endpoint,
                params,
                token=self.token,
                timeout=self.timeout,
            )
            data = body.get("data") if isinstance(body, dict) else None
            return data if isinstance(data, list) else []
        except Exception:
            return []

    @staticmethod
    def _default_fetch_yjyg(period: str) -> pd.DataFrame:
        try:
            import akshare as ak

            df = ak.stock_yjyg_em(date=period)
            return df if df is not None else pd.DataFrame()
        except Exception:
            return pd.DataFrame()

    @staticmethod
    def _default_fetch_consensus(pure_code: str, report_year: str) -> tuple[float | None, int, int]:
        try:
            import akshare as ak

            df = ak.stock_profit_forecast_ths(symbol=pure_code, indicator="预测年报净利润")
            if df is not None and not df.empty and "年度" in df.columns:
                row = df[df["年度"].astype(str).str.contains(report_year)]
                if not row.empty:
                    val = _to_float(row.iloc[0].get("均值"))
                    if val is not None:
                        cnt = (safe_int(_to_float(row.iloc[0].get("预测机构数")), 1) or 1)
                        return val * 1e4, cnt, 30  # 亿元 -> 万元
        except Exception:
            pass
        return None, 0, 999

    def _fetch_forensics_fields(self, pure_code: str, ann_date: date) -> dict[str, float | None]:
        cache_key = f"{pure_code}_{ann_date.isoformat()[:7]}"
        if cache_key in self._fs_cache:
            return self._fs_cache[cache_key]

        fs_metrics = [
            "q.ps.oi.t", "q.ps.oc.t", "q.ps.np.t", "q.ps.npatoshopc.t",
            "q.bs.te.t", "q.bs.teatoshopc.t", "q.bs.ar.t", "q.bs.inv.t", "q.bs.gw.t",
            "q.cfs.ncffoa.t",
        ]
        start_s = (ann_date - timedelta(days=760)).isoformat()
        end_s = (ann_date - timedelta(days=1)).isoformat()
        rows = self._post_fn(
            "cn/company/fs/non_financial",
            {
                "stockCodes": [pure_code],
                "startDate": start_s,
                "endDate": end_s,
                "metricsList": fs_metrics,
            },
        )
        res = compute_forensics_from_lixinger_fs(rows, ann_date)
        self._fs_cache[cache_key] = res
        return res

    def _fetch_valuation_percentile(self, pure_code: str, ann_date: date) -> float | None:
        cache_key = f"{pure_code}_{ann_date.isoformat()}"
        if cache_key in self._val_cache:
            return self._val_cache[cache_key]

        rows = self._post_fn(
            "cn/company/fundamental/non_financial",
            {
                "stockCodes": [pure_code],
                "date": ann_date.isoformat(),
                "metricsList": ["pe_ttm.y5.cvpos", "pe_ttm.y3.cvpos", "pb.y5.cvpos"],
            },
        )
        pct = extract_valuation_percentile(rows[0]) if rows else None
        self._val_cache[cache_key] = pct
        return pct

    def fetch_forecast_batch(
        self,
        period: str,
        limit: int = 100,
        stock_codes: list[str] | None = None,
        exclude_b_shares: bool = True,
        target_date: date | None = None,
    ) -> list[EarningsEventSnapshot]:
        """拉取指定报告期（如 '20251231'）的业绩预告快照，支持按自选股列表或公告日过滤。"""
        df = self._yjyg_fetcher(period)
        if df is None or df.empty:
            return []

        wanted = {_normalize_code(c)[0] for c in stock_codes} if stock_codes else None
        report_year = period[:4]

        grouped: dict[str, dict[str, Any]] = {}
        for _, row in df.iterrows():
            raw_code = str(row.get("股票代码", "")).strip()
            if not raw_code:
                continue
            pure_code, std_code = _normalize_code(raw_code)
            if exclude_b_shares and wanted is None and pure_code.startswith(("200", "900")):
                continue
            if wanted is not None and pure_code not in wanted:
                continue

            metric_name = str(row.get("预测指标", "")).strip()
            pred_val = _to_float(row.get("预测数值"))
            yoy_pct = _to_float(row.get("业绩变动幅度"))
            last_val = _to_float(row.get("上年同期值"))
            ann_raw = str(row.get("公告日期", "")).strip()[:10]
            try:
                ann_d = date.fromisoformat(ann_raw) if ann_raw else date.today()
            except ValueError:
                ann_d = date.today()

            entry = grouped.setdefault(
                pure_code,
                {
                    "pure_code": pure_code,
                    "std_code": std_code,
                    "stock_name": str(row.get("股票简称", std_code)).strip() or std_code,
                    "ann_date": ann_d,
                    "np_mid_wan": None,
                    "np_yoy": None,
                    "deducted_np_yoy": None,
                    "deducted_np_mid_wan": None,
                    "last_np_wan": None,
                },
            )

            if "扣非" in metric_name or "扣除非经常性" in metric_name:
                if pred_val is not None:
                    entry["deducted_np_mid_wan"] = pred_val / 1e4
                if yoy_pct is not None:
                    entry["deducted_np_yoy"] = yoy_pct / 100.0
            elif "归属于上市公司股东的净利润" in metric_name or "净利润" in metric_name:
                if pred_val is not None:
                    entry["np_mid_wan"] = pred_val / 1e4
                if yoy_pct is not None:
                    entry["np_yoy"] = yoy_pct / 100.0
                if last_val is not None:
                    entry["last_np_wan"] = last_val / 1e4
                entry["ann_date"] = ann_d

        # Filter by target_date BEFORE slicing limit, and sort newest-first deterministically
        entries = list(grouped.values())
        if target_date is not None:
            entries = [e for e in entries if e["ann_date"] == target_date]
        entries.sort(key=lambda e: (-e["ann_date"].toordinal(), e["pure_code"]))

        snapshots: list[EarningsEventSnapshot] = []
        for entry in entries[:limit]:
            if entry["np_mid_wan"] is None:
                continue
            ann_d = entry["ann_date"]
            pure_code = entry["pure_code"]

            cons_np, analyst_cnt, cons_days = (None, 0, 999)
            if period.endswith("1231") and (
                abs((date.today() - ann_d).days) <= 45
                or self._consensus_fetcher != self._default_fetch_consensus
            ):
                cons_np, analyst_cnt, cons_days = self._consensus_fetcher(pure_code, report_year)

            fina = self._fetch_forensics_fields(pure_code, ann_d)
            val_pct = self._fetch_valuation_percentile(pure_code, ann_d)

            snapshots.append(
                EarningsEventSnapshot(
                    stock_code=entry["std_code"],
                    stock_name=entry["stock_name"],
                    notice_datetime=datetime.combine(ann_d, datetime.min.time()),
                    t0_trade_date=ann_d,
                    report_period=period,
                    forecast_np_mid=entry["np_mid_wan"],
                    forecast_np_yoy=entry["np_yoy"] if entry["np_yoy"] is not None else 0.0,
                    forecast_deducted_np_yoy=entry["deducted_np_yoy"],
                    forecast_deducted_np_mid=entry["deducted_np_mid_wan"],
                    consensus_np=cons_np,
                    analyst_count=analyst_cnt,
                    days_since_consensus_update=cons_days,
                    implied_anchor_np=entry["last_np_wan"],
                    valuation_percentile=val_pct,
                    ttm_ocf_to_np=fina["ttm_ocf_to_np"],
                    ar_yoy_minus_rev_yoy=fina["ar_yoy_minus_rev_yoy"],
                    goodwill_to_equity=fina["goodwill_to_equity"],
                    inventory_days_yoy=fina["inventory_days_yoy"],
                )
            )
        return snapshots

    def fetch_daily_events(self, trade_date: date) -> list[EarningsEventSnapshot]:
        import inspect

        events: list[EarningsEventSnapshot] = []
        seen: set[tuple[str, str]] = set()
        supports_target = "target_date" in inspect.signature(self.fetch_forecast_batch).parameters
        for period in resolve_candidate_periods(trade_date):
            if supports_target:
                batch = self.fetch_forecast_batch(period=period, limit=500, target_date=trade_date)
            else:
                batch = self.fetch_forecast_batch(period=period, limit=500)
            for ev in batch:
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
        return {}
