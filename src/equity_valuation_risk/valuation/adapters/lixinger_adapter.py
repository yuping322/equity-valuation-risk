#!/usr/bin/env python3
"""
Lixinger OpenAPI adapter for automatic valuation input assembly.
Supports A-share (CN) and HK companies via https://open.lixinger.com/api/.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today
from datetime import timedelta
from typing import Any, Dict, List, Optional

import requests

from equity_valuation_risk.common.lixinger_client import API_BASE, resolve_lixinger_token

USER_AGENT = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
_ALLOWED_FS_TYPES = {"non_financial", "bank", "insurance", "securities", "other_financial"}


class LixingerAdapter:
    """Thin, deterministic HTTP client for Lixinger OpenAPI valuation endpoints."""

    def __init__(self, token: Optional[str] = None, timeout: int = 20):
        self.token = (token or resolve_lixinger_token()).strip()
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json", "User-Agent": USER_AGENT})

    @property
    def is_configured(self) -> bool:
        return bool(self.token)

    def post(self, endpoint: str, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        if not self.token:
            raise RuntimeError("LIXINGER_TOKEN is not configured (set env LIXINGER_TOKEN or create token.cfg).")
        body = dict(payload)
        body["token"] = self.token
        url = f"{API_BASE}/{endpoint.lstrip('/')}"
        resp = self.session.post(url, json=body, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 1:
            raise RuntimeError(f"Lixinger API error ({endpoint}): {data.get('message') or data}")
        return data.get("data") or []

    def fetch_company_bundle(self, symbol: str, market: str = "CN", lookback_years: int = 5) -> Dict[str, Any]:
        """Fetch raw price, fundamental history, financial statements, industry peers, and 10Y Rf."""
        raw_sym = symbol.strip()
        parts = raw_sym.rsplit(".", 1)
        code = parts[0].strip() if (len(parts) == 2 and parts[1].upper() in {"SH", "SZ", "BJ", "HK", "SS", "US"}) else raw_sym
        mkt = market.upper()
        prefix = "hk" if mkt == "HK" else "cn"
        today = shanghai_today()
        start_5y = (today - timedelta(days=365 * lookback_years)).isoformat()
        start_30d = (today - timedelta(days=30)).isoformat()
        today_s = today.isoformat()

        # 1. Company profile
        profile_rows = self.post(f"{prefix}/company", {"stockCodes": [code]})
        profile = profile_rows[0] if profile_rows else {"stockCode": code, "name": code}
        raw_fs_type = str(profile.get("fsType") or "non_financial").strip().lower()
        fs_type = raw_fs_type if raw_fs_type in _ALLOWED_FS_TYPES else "non_financial"

        # 2. Latest candlestick (price)
        candles = self.post(
            f"{prefix}/company/candlestick",
            {"stockCode": code, "type": "normal", "startDate": start_30d, "endDate": today_s},
        )
        candles.sort(key=lambda r: r.get("date", ""))
        latest_candle = candles[-1] if candles else {}

        # 3. Historical fundamental metrics (5Y) for PE/PB/PS/DY percentiles & market cap
        fund_metrics = ["pe_ttm", "pb", "ps_ttm", "dyr", "mc", "sp"]
        fund_rows = self.post(
            f"{prefix}/company/fundamental/{fs_type}",
            {"stockCodes": [code], "startDate": start_5y, "endDate": today_s, "metricsList": fund_metrics},
        )
        fund_rows.sort(key=lambda r: r.get("date", ""))

        # 4. Financial statements (5Y) - income, balance sheet, cash flow
        fs_metrics = [
            "q.ps.oi.t", "q.ps.oc.t", "q.ps.op.t", "q.ps.np.t", "q.ps.npatoshopc.t", "q.ps.ite.t", "q.ps.it.t",
            "q.bs.c_and_ce.t", "q.bs.st_b.t", "q.bs.ncl_w1y.t", "q.bs.lt_b.t", "q.bs.bp.t", "q.bs.ll.t",
            "q.bs.ta.t", "q.bs.tl.t", "q.bs.te.t", "q.bs.teatoshopc.t", "q.bs.mi.t",
            "q.bs.ar.t", "q.bs.inv.t", "q.bs.ap.t", "q.bs.gw.t", "q.bs.lt_ei.t",
            "q.cfs.ncffoa.t", "q.cfs.cpfa_ia_and_ol_ta.t", "q.cfs.da.t",
        ]
        fs_rows = self.post(
            f"{prefix}/company/fs/{fs_type}",
            {"stockCodes": [code], "startDate": start_5y, "endDate": today_s, "metricsList": fs_metrics},
        )
        fs_rows.sort(key=lambda r: r.get("date", ""))

        # 5. Industry classification & Shenwan L3 peers (CN)
        industry_name = ""
        peers_raw: List[Dict[str, Any]] = []
        if prefix == "cn":
            try:
                ind_rows = self.post("cn/company/industries", {"stockCode": code})
                sw3 = [
                    r for r in ind_rows
                    if r.get("level") == "three"
                    or (
                        str(r.get("source") or "").startswith("sw")
                        and len(str(r.get("stockCode") or "")) == 6
                        and not str(r.get("stockCode") or "").endswith("00")
                    )
                ]
                chosen_ind = sw3[0] if sw3 else (ind_rows[0] if ind_rows else None)
                if chosen_ind:
                    industry_name = chosen_ind.get("name", "")
                    ind_code = chosen_ind.get("stockCode")
                    if ind_code:
                        cons = self.post("cn/industry/constituents/sw_2021", {"stockCodes": [ind_code]})
                        peer_codes = [
                            c.get("stockCode")
                            for item in cons
                            for c in (item.get("constituents") or [])
                            if c.get("stockCode") and c.get("stockCode") != code
                        ][:15]
                        if peer_codes:
                            peer_funds = self.post(
                                f"cn/company/fundamental/{fs_type}",
                                {"stockCodes": peer_codes, "date": latest_candle.get("date") or today_s, "metricsList": ["pe_ttm", "pb", "ps_ttm", "mc"]},
                            )
                            # Pick up to 8 closest by market cap
                            from equity_valuation_risk.common.numerics import finite_float as _ff_mc

                            target_mc = _ff_mc(fund_rows[-1].get("mc") if fund_rows else None) or 0.0

                            peer_funds.sort(
                                key=lambda r: (
                                    abs(_ff_mc(r.get("mc")) - target_mc)  # type: ignore[operator]
                                    if _ff_mc(r.get("mc")) is not None
                                    else float("inf")
                                )
                            )
                            peers_raw = peer_funds[:8]
            except Exception:
                pass

        # 6. Risk-free rate (China 10Y Treasury Yield)
        rf_rate = 0.022 if prefix == "cn" else 0.042
        try:
            debt_rows = self.post(
                "macro/national-debt",
                {"areaCode": "cn" if prefix == "cn" else "us", "startDate": start_30d, "endDate": today_s, "metricsList": ["tcm_y10"]},
            )
            debt_rows.sort(key=lambda r: r.get("date", ""))
            if debt_rows and debt_rows[-1].get("tcm_y10") is not None:
                val = float(debt_rows[-1]["tcm_y10"])
                rf_rate = val / 100.0 if val > 1.0 else val
        except Exception:
            pass

        return {
            "provider": "lixinger",
            "symbol": code,
            "market": mkt,
            "profile": profile,
            "industry_name": industry_name,
            "latest_candle": latest_candle,
            "fundamental_history": fund_rows,
            "fs_history": fs_rows,
            "peers_raw": peers_raw,
            "risk_free_rate": rf_rate,
        }
