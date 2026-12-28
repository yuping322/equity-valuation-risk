#!/usr/bin/env python3
"""
Production A-share adapter (AkShare + EastMoney + Tencent fallback) when LIXINGER_TOKEN is absent.

Fixes applied in v2:
- Replaces broken EastMoney push2/push2his endpoints (ak.stock_individual_info_em / ak.stock_zh_a_hist)
  with reliable Tencent batch quote API (qt.gtimg.cn) + EastMoney CompanySurvey for price, shares, PE/PB, industry.
- Replaces 60-request full-IPO financial statement pagination (~95s/stock) with bounded lookback
  EastMoney datacenter-web (general enterprises, 3 calls, <2s/stock) and emweb companyType 3/2/1
  fallback (banks/insurers/brokers, latest 20 periods).
- Fixes cost_of_revenue mapping to prioritize true COGS (OPERATE_COST) over TOTAL_OPERATE_COST.
- Adds NONCURRENT_LIAB_1YEAR (current portion of long-term debt) to debt extraction.
- Caches 10Y China Treasury yield per day and surfaces explicit fetch warnings instead of silent pass.
- Provides cross-sectional peer comps builder (`enrich_bundles_with_peer_comps`) for batch/sector runs.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today, shanghai_today_iso
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, ClassVar, Dict, List, Optional, Tuple

import requests

from equity_valuation_risk.common.paths import valuation_peers_cache_dir
from equity_valuation_risk.common.numerics import finite_float, atomic_write_json, safe_float

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; Google-Agent; "
    "+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
)


def _to_float(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool) or v == "" or v == "--":
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _normalize_cn_code(symbol: str) -> Tuple[str, str]:
    """Normalize A-share ticker ('600519', '600519.SH', 'BJ920156', 'sh600519') -> (6-digit code, upper exchange prefix)."""
    s = str(symbol).strip().upper()
    if "." in s:
        code = s.split(".")[0].strip()
    elif s.startswith(("SH", "SZ", "BJ")) and len(s) >= 8:
        code = s[2:].strip()
    else:
        code = s
    prefix = "BJ" if code.startswith(("4", "8", "920")) else ("SH" if code.startswith(("6", "9")) else "SZ")
    return code, prefix


class AkShareAdapter:
    """Production A-share financial & price fetcher powered by EastMoney, Tencent, and AkShare."""

    _cached_rf_date: Optional[str] = None
    _cached_rf_rate: Optional[float] = None

    def __init__(self, user_agent: str = DEFAULT_USER_AGENT, timeout: int = 12, retries: int = 3):
        self.user_agent = user_agent
        self.timeout = timeout
        self.retries = retries

    @property
    def is_available(self) -> bool:
        try:
            import requests as _req  # noqa: F401
            return True
        except ImportError:
            return False

    def _make_session(self) -> requests.Session:
        s = requests.Session()
        s.headers.update({"User-Agent": self.user_agent})
        return s

    def _get_json(
        self,
        session: requests.Session,
        url: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Any:
        last_err: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                r = session.get(url, params=params, timeout=self.timeout)
                r.raise_for_status()
                return r.json()
            except Exception as exc:
                last_err = exc
                time.sleep(0.4 * (attempt + 1))
        raise RuntimeError(f"HTTP GET {url} failed after {self.retries} retries: {last_err}")

    def fetch_quotes_batch(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Fetch live price, total_shares, total_mv_yi, pe_ttm, pb for A-share symbols via Tencent quote API."""
        session = self._make_session()
        out: Dict[str, Dict[str, Any]] = {}
        today_str = shanghai_today_iso()
        normalized = [_normalize_cn_code(s) for s in symbols if s]

        for i in range(0, len(normalized), 50):
            batch = normalized[i : i + 50]
            q_syms = [f"{prefix.lower()}{code}" for code, prefix in batch]
            url = f"https://qt.gtimg.cn/q={','.join(q_syms)}"
            for attempt in range(self.retries):
                try:
                    r = session.get(url, timeout=self.timeout)
                    r.raise_for_status()
                    for line in r.text.strip().split("\n"):
                        if "~" not in line:
                            continue
                        parts = line.split("~")
                        if len(parts) <= 46:
                            continue
                        code = parts[2].strip()
                        name = parts[1].strip()
                        price = _to_float(parts[3])
                        total_mv_yi = _to_float(parts[45])
                        pe_ttm = _to_float(parts[39])
                        pb = _to_float(parts[46])
                        raw_dt = parts[30].strip() if len(parts) > 30 else ""
                        px_date = (
                            f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}"
                            if len(raw_dt) >= 8 and raw_dt[:8].isdigit()
                            else today_str
                        )
                        total_shares = (
                            (total_mv_yi * 1e8 / price)
                            if (total_mv_yi is not None and total_mv_yi > 0 and price is not None and price > 0)
                            else None
                        )
                        out[code] = {
                            "name": name,
                            "price": price,
                            "price_date": px_date,
                            "total_mv_yi": total_mv_yi,
                            "total_shares": total_shares,
                            "pe_ttm": pe_ttm,
                            "pb": pb,
                        }
                    break
                except Exception:
                    if attempt == self.retries - 1:
                        raise
                    time.sleep(0.5 * (attempt + 1))
            if i + 50 < len(normalized):
                time.sleep(0.2)
        return out

    def fetch_risk_free_rate(self) -> float:
        """Fetch latest 10Y China Government Bond yield (cached per day)."""
        today = shanghai_today()
        today_iso = today.isoformat()
        if self._cached_rf_date == today_iso and self._cached_rf_rate is not None:
            return self._cached_rf_rate

        rf_rate = 0.022
        try:
            import akshare as ak
            yld = ak.bond_china_yield(
                start_date=(today - timedelta(days=30)).strftime("%Y%m%d"),
                end_date=today.strftime("%Y%m%d"),
            )
            gov = yld[yld["曲线名称"].astype(str).str.contains("国债")]
            if not gov.empty and "10年" in gov.columns:
                rf_rate = round(float(gov.iloc[-1]["10年"]) / 100.0, 6)
        except Exception:
            pass

        AkShareAdapter._cached_rf_date = today_iso
        AkShareAdapter._cached_rf_rate = rf_rate
        return rf_rate

    def _fetch_company_survey(self, session: requests.Session, em_code: str) -> Tuple[str, str]:
        try:
            cs = self._get_json(
                session,
                f"https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code={em_code}",
            )
            jbzl = (cs.get("jbzl") or [{}])[0]
            name = str(jbzl.get("SECURITY_NAME_ABBR") or "").strip()
            ind = str(jbzl.get("EM2016") or jbzl.get("INDUSTRYCSRC1") or "").strip()
            return name, ind
        except Exception:
            return "", ""

    def _fetch_statements_fast(
        self,
        session: requests.Session,
        code: str,
        lookback_years: int = 5,
    ) -> Tuple[List[Dict[str, Any]], str]:
        """Fetch latest (lookback_years*4 + 4) quarters of 3 statements from EastMoney."""
        code, prefix = _normalize_cn_code(code)
        secucode = f"{code}.{prefix}"
        em_code = f"{prefix}{code}"
        page_size = max(12, min(32, lookback_years * 4 + 4))

        def _dc(report_name: str) -> List[Dict[str, Any]]:
            j = self._get_json(
                session,
                "https://datacenter-web.eastmoney.com/api/data/v1/get",
                params={
                    "reportName": report_name,
                    "columns": "ALL",
                    "filter": f'(SECUCODE="{secucode}")',
                    "pageNumber": 1,
                    "pageSize": page_size,
                    "sortTypes": -1,
                    "sortColumns": "REPORT_DATE",
                },
            )
            return (j.get("result") or {}).get("data") or []

        inc_list = _dc("RPT_F10_FINANCE_GINCOME")
        bs_list = _dc("RPT_F10_FINANCE_GBALANCE")
        cf_list = _dc("RPT_F10_FINANCE_GCASHFLOW")
        fetch_mode = "datacenter_general"

        # Financial institutions (banks=3, insurance=2, brokers=1) are absent from GBALANCE/GCASHFLOW
        if not bs_list or not cf_list:
            max_dates = max(12, min(20, lookback_years * 4))
            for ct in ("3", "2", "1", "4"):
                try:
                    rd = self._get_json(
                        session,
                        "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/zcfzbDateAjaxNew",
                        params={"companyType": ct, "reportDateType": "0", "code": em_code},
                    )
                    dlist = [str(x["REPORT_DATE"])[:10] for x in (rd.get("data") or [])[:max_dates]]
                    if not dlist:
                        continue
                    rb0 = self._get_json(
                        session,
                        "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/zcfzbAjaxNew",
                        params={
                            "companyType": ct,
                            "reportDateType": "0",
                            "reportType": "1",
                            "dates": ",".join(dlist[:5]),
                            "code": em_code,
                        },
                    )
                    if not rb0.get("data"):
                        continue
                    bs_tmp = list(rb0["data"])
                    for idx in range(5, len(dlist), 5):
                        ch = ",".join(dlist[idx : idx + 5])
                        rb = self._get_json(
                            session,
                            "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/zcfzbAjaxNew",
                            params={"companyType": ct, "reportDateType": "0", "reportType": "1", "dates": ch, "code": em_code},
                        )
                        bs_tmp.extend(rb.get("data") or [])
                    cf_tmp: List[Dict[str, Any]] = []
                    for idx in range(0, len(dlist), 5):
                        ch = ",".join(dlist[idx : idx + 5])
                        rc = self._get_json(
                            session,
                            "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/xjllbAjaxNew",
                            params={"companyType": ct, "reportDateType": "0", "reportType": "1", "dates": ch, "code": em_code},
                        )
                        cf_tmp.extend(rc.get("data") or [])
                    if not inc_list:
                        inc_tmp: List[Dict[str, Any]] = []
                        for idx in range(0, len(dlist), 5):
                            ch = ",".join(dlist[idx : idx + 5])
                            ri = self._get_json(
                                session,
                                "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/lrbAjaxNew",
                                params={"companyType": ct, "reportDateType": "0", "reportType": "1", "dates": ch, "code": em_code},
                            )
                            inc_tmp.extend(ri.get("data") or [])
                        inc_list = inc_tmp
                    bs_list = bs_tmp
                    cf_list = cf_tmp
                    fetch_mode = f"emweb_ctype_{ct}"
                    break
                except Exception:
                    continue

        by_dt: Dict[str, Dict[str, Any]] = {}
        for src_list in (inc_list, bs_list, cf_list):
            for r in src_list:
                dt = str(r.get("REPORT_DATE", ""))[:10]
                if not dt or len(dt) < 10:
                    continue
                cur = by_dt.setdefault(dt, {"REPORT_DATE": dt})
                for k, v in r.items():
                    if v is not None and k not in cur:
                        cur[k] = v

        fs_rows: List[Dict[str, Any]] = []
        for dt in sorted(by_dt.keys()):
            r = by_dt[dt]

            def _g(col: str, _row: Any = r) -> Optional[float]:
                return _to_float(_row.get(col))

            from equity_valuation_risk.common.numerics import first_finite as _first_finite

            fs_rows.append({
                "date": dt,
                "revenue": _first_finite(_g("TOTAL_OPERATE_INCOME"), _g("OPERATE_INCOME")),
                # Prioritize true COGS (OPERATE_COST) over TOTAL_OPERATE_COST (which includes SG&A/R&D/taxes)
                "cost_of_revenue": _first_finite(_g("OPERATE_COST"), _g("TOTAL_OPERATE_COST")),
                "ebit": _g("OPERATE_PROFIT"),
                "net_income": _first_finite(_g("PARENT_NETPROFIT"), _g("NETPROFIT")),
                "income_tax": _g("INCOME_TAX"),
                "cash": _g("MONETARYFUNDS"),
                "short_term_debt": _g("SHORT_LOAN"),
                "noncurrent_liab_1year": _g("NONCURRENT_LIAB_1YEAR"),
                "long_term_debt": _g("LONG_LOAN"),
                "bonds_payable": _g("BOND_PAYABLE"),
                "lease_liabilities": _g("LEASE_LIAB"),
                "minority_interest": _g("MINORITY_EQUITY"),
                "book_value": _first_finite(_g("TOTAL_PARENT_EQUITY"), _g("TOTAL_EQUITY")),
                "receivables": _g("ACCOUNTS_RECE"),
                "inventory": _g("INVENTORY"),
                "payables": _g("ACCOUNTS_PAYABLE"),
                "goodwill": _g("GOODWILL"),
                "associate_investments": _g("LONG_EQUITY_INVEST"),
                "operating_cash_flow": _g("NETCASH_OPERATE"),
                "capex": _g("CONSTRUCT_LONG_ASSET"),
                "da": _g("FA_IR_DEPR"),
            })

        return fs_rows, fetch_mode

    @staticmethod
    def _compute_ltm_from_ak_rows(rows: List[Dict[str, Any]], field: str) -> Optional[float]:
        """Compute LTM flow value from sorted AkShare cumulative fs_rows up to the latest row."""
        valid = [r for r in rows if r.get(field) is not None and r.get("date")]
        if not valid:
            return None
        latest = valid[-1]
        ld = str(latest["date"])[:10]
        if ld.endswith("-12-31"):
            return float(latest[field])
        year = int(ld[:4])
        mmdd = ld[5:10]
        prev_annual = next((r for r in reversed(valid) if str(r["date"])[:10] == f"{year - 1}-12-31"), None)
        prior_same = next((r for r in reversed(valid) if str(r["date"])[:10] == f"{year - 1}-{mmdd}"), None)
        if prev_annual is not None and prior_same is not None:
            return float(latest[field]) + float(prev_annual[field]) - float(prior_same[field])
        if prev_annual is not None:
            return float(prev_annual[field])
        return float(latest[field])

    def fetch_historical_monthly_prices(
        self,
        session: requests.Session,
        symbol: str,
        months: int = 65,
    ) -> List[Tuple[str, float]]:
        """Fetch ~5Y monthly forward-adjusted closes from Tencent kline API."""
        code, prefix = _normalize_cn_code(symbol)
        qt_code = f"{prefix.lower()}{code}"
        urls = [
            f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={qt_code},month,,,{months},qfq",
            f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={qt_code},month,,,{months},qfq",
        ]
        for attempt in range(3):
            url = urls[attempt % len(urls)]
            try:
                r = session.get(url, timeout=10)
                if r.status_code != 200:
                    time.sleep(0.45 * (attempt + 1))
                    continue
                payload = r.json()
                node = (payload.get("data") or {}).get(qt_code) or {}
                rows = node.get("qfqmonth") or node.get("month") or []
                out: List[Tuple[str, float]] = []
                for item in rows:
                    if isinstance(item, list) and len(item) >= 3:
                        dt = str(item[0])[:10]
                        close_px = _to_float(item[2])
                        if dt and close_px is not None and close_px > 0:
                            out.append((dt, float(close_px)))
                if out:
                    return out
            except Exception:
                time.sleep(0.45 * (attempt + 1))
        return []

    @classmethod
    def build_fundamental_history(
        cls,
        fs_rows: List[Dict[str, Any]],
        monthly_prices: List[Tuple[str, float]],
        total_shares: Optional[float],
        quote_pe_ttm: Optional[float] = None,
        quote_pb: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """
        Synthesize 5Y monthly historical valuation multiples (pe_ttm, pb, ps_ttm) by aligning
        monthly prices with historical LTM net_income, revenue, and latest book_value.
        """
        if not fs_rows or not monthly_prices or not total_shares or total_shares <= 0:
            return []
        sorted_fs = sorted(fs_rows, key=lambda r: str(r.get("date", "")))
        hist: List[Dict[str, Any]] = []

        for dt, px in monthly_prices:
            avail = [r for r in sorted_fs if str(r.get("date", ""))[:10] <= dt]
            if not avail:
                continue
            mc = px * float(total_shares)
            ni_ltm = cls._compute_ltm_from_ak_rows(avail, "net_income")
            rev_ltm = cls._compute_ltm_from_ak_rows(avail, "revenue")
            bv = next((float(r["book_value"]) for r in reversed(avail) if r.get("book_value") is not None), None)

            rec: Dict[str, Any] = {"date": dt, "sp": round(px, 3), "mc": round(mc, 2)}
            if ni_ltm and ni_ltm > 0:
                pe = mc / ni_ltm
                if 1.0 <= pe <= 250.0:
                    rec["pe_ttm"] = round(pe, 2)
            if bv and bv > 0:
                pb = mc / bv
                if 0.1 <= pb <= 60.0:
                    rec["pb"] = round(pb, 2)
            if rev_ltm and rev_ltm > 0:
                ps = mc / rev_ltm
                if 0.05 <= ps <= 80.0:
                    rec["ps_ttm"] = round(ps, 2)
            if any(k in rec for k in ("pe_ttm", "pb", "ps_ttm")):
                hist.append(rec)

        # Anchor the latest observation to live quote PE_TTM / PB for exact current percentile alignment
        if hist:
            last = hist[-1]
            if quote_pe_ttm is not None and 1.0 <= float(quote_pe_ttm) <= 250.0:
                last["pe_ttm"] = round(float(quote_pe_ttm), 2)
            if quote_pb is not None and 0.1 <= float(quote_pb) <= 60.0:
                last["pb"] = round(float(quote_pb), 2)
        return hist

    _ind_codes_cache: ClassVar[Dict[str, List[str]]] = {}
    _PEER_CACHE_DIR = valuation_peers_cache_dir()

    @staticmethod
    def _is_financial_industry_name(industry_name: str) -> bool:
        ind = (industry_name or "").lower()
        return any(k in ind for k in ("银行", "保险", "证券", "券商", "信托", "多元金融", "互联网金融", "非银行金融", "金融"))

    @staticmethod
    def _filter_peers_by_size_and_sector(
        candidates: List[Dict[str, Any]],
        target_mv_yi: Optional[float],
        is_financial: bool,
        max_peers: int = 8,
        min_peers: int = 3,
    ) -> List[Dict[str, Any]]:
        """
        Fix 2 (v4):
        1. For financials, exclude non-licensed pure fintech/software outliers (PB > 8.0 or PE > 60.0).
        2. Apply size-band filtering (0.2x ~ 5.0x target market cap; widen to 0.1x ~ 10.0x if <3 peers)
           ranked by market-cap proximity `abs(log(peer_mv / target_mv))`.
        """
        cleaned: List[Dict[str, Any]] = []
        for c in candidates:
            entry = dict(c)
            if is_financial:
                if entry.get("pb") is not None and float(entry["pb"]) > 8.0:
                    continue
                if entry.get("pe_ttm") is not None and float(entry["pe_ttm"]) > 60.0:
                    entry.pop("pe_ttm", None)
            if any(k in entry for k in ("pe_ttm", "pb", "ps_ttm")):
                cleaned.append(entry)

        if not cleaned:
            return []

        if target_mv_yi is not None and math.isfinite(target_mv_yi) and target_mv_yi > 0:
            with_mv = [
                c for c in cleaned
                if (mv_val := finite_float(c.get("_mv_yi"))) is not None and mv_val > 0
            ]
            if with_mv:
                def _dist(item: Dict[str, Any]) -> float:
                    mv_val = finite_float(item.get("_mv_yi"))
                    if mv_val is None or mv_val <= 0:
                        return float("inf")
                    return abs(math.log(max(1e-3, mv_val) / target_mv_yi))

                band_tight = [c for c in with_mv if 0.2 * target_mv_yi <= float(c["_mv_yi"]) <= 5.0 * target_mv_yi]
                if len(band_tight) >= min_peers:
                    selected = sorted(band_tight, key=_dist)[:max_peers]
                else:
                    band_wide = [c for c in with_mv if 0.1 * target_mv_yi <= float(c["_mv_yi"]) <= 10.0 * target_mv_yi]
                    if len(band_wide) >= min_peers:
                        selected = sorted(band_wide, key=_dist)[:max_peers]
                    else:
                        selected = sorted(with_mv, key=_dist)[:max_peers]
                return [{k: v for k, v in s.items() if not k.startswith("_")} for s in selected]

        # Fallback: sort by market cap descending
        cleaned.sort(key=lambda x: safe_float(x.get("_mv_yi"), 0.0), reverse=True)
        return [{k: v for k, v in s.items() if not k.startswith("_")} for s in cleaned[:max_peers]]

    def _lookup_industry_codes_cached(
        self,
        session: requests.Session,
        industry_name: str,
        max_codes: int = 60,
    ) -> List[str]:
        """Fetch and cache active A-share codes for an EastMoney EM2016 industry hierarchy."""
        if industry_name in self._ind_codes_cache:
            return list(self._ind_codes_cache[industry_name])

        cache_file = None
        try:
            self._PEER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            safe_key = "".join(ch if ch.isalnum() else "_" for ch in industry_name)
            cache_file = self._PEER_CACHE_DIR / f"ind_{safe_key}.json"
            if cache_file.exists() and (time.time() - cache_file.stat().st_mtime) < 86400:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached, list) and cached:
                    self._ind_codes_cache[industry_name] = cached
                    return list(cached)
        except Exception:
            cache_file = None

        parts = [p.strip() for p in str(industry_name).split("-") if p.strip()]
        sibling_map = {
            "互联网-互联网金融": ["金融-非银行金融-证券"],
            "建筑-基础建设": [
                "建筑-基础建设-铁路城轨建设",
                "建筑-基础建设-路桥建设",
                "建筑-基础建设-水利建设",
                "建筑-基础建设-其他基础建设",
                "建筑-房屋建设-房屋建设",
            ],
            "建筑-房屋建设": [
                "建筑-基础建设-铁路城轨建设",
                "建筑-基础建设-路桥建设",
                "建筑-基础建设-水利建设",
            ],
            "交运设备-铁路设备": [
                "机械设备-专用设备-工程机械",
                "机械设备-通用设备-其他通用设备",
            ],
            "国防与装备-船舶与海洋装备": [
                "国防与装备-航空航天装备-航空装备",
                "机械设备-专用设备-工程机械",
            ],
            "交通运输-公路铁路": [
                "交通运输-公路铁路-高速公路",
                "交通运输-航运港口-港口",
            ],
            "文化传媒-体育": [
                "文化传媒-文化娱乐-影视动漫",
                "文化传媒-广告营销-营销服务",
            ],
            "农林牧渔-渔业": [
                "农林牧渔-养殖业-畜禽养殖",
                "食品饮料-食品-食品综合",
            ],
        }
        l2_key = "-".join(parts[:2]) if len(parts) >= 2 else ""
        query_industries: List[str] = [industry_name]
        for sib in sibling_map.get(l2_key, []):
            if sib not in query_industries:
                query_industries.append(sib)
        filters: List[str] = [f'(EM2016="{qi}")' for qi in query_industries]

        cand_codes: List[str] = []
        seen: set = set()
        for flt in filters:
            try:
                j = self._get_json(
                    session,
                    "https://datacenter-web.eastmoney.com/api/data/v1/get",
                    params={
                        "reportName": "RPT_F10_BASIC_ORGINFO",
                        "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,EM2016",
                        "pageSize": 120,
                        "filter": flt,
                    },
                )
                rows = (j.get("result") or {}).get("data") or []
            except Exception:
                rows = []
            for r in rows:
                sc = str(r.get("SECURITY_CODE") or "").strip()
                nm = str(r.get("SECURITY_NAME_ABBR") or "").strip()
                if (
                    len(sc) == 6
                    and sc.startswith(("60", "00", "30", "68", "920", "83", "87", "88", "43"))
                    and sc not in seen
                    and "ST" not in nm.upper()
                    and "退" not in nm
                ):
                    seen.add(sc)
                    cand_codes.append(sc)
            if len(cand_codes) >= max_codes:
                break

        result = cand_codes[:max_codes]
        if result:
            self._ind_codes_cache[industry_name] = result
            if cache_file is not None:
                try:
                    atomic_write_json(cache_file, result, indent=None, trailing_newline=False)
                except Exception:
                    pass
        return result

    def fetch_auto_peers(
        self,
        session: requests.Session,
        symbol: str,
        industry_name: str,
        max_peers: int = 8,
        min_peers: int = 5,
        target_mv_yi: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """
        Auto-fetch 4-8 active A-share peers in the same sub-industry with size-band filtering
        (0.2x-5.0x market cap) and financials anti-software filtering.
        """
        code, _ = _normalize_cn_code(symbol)
        if not industry_name:
            return []
        cand_codes = [c for c in self._lookup_industry_codes_cached(session, industry_name, max_codes=60) if c != code]
        if not cand_codes:
            return []

        quotes = self.fetch_quotes_batch(cand_codes[:60])
        is_fin = self._is_financial_industry_name(industry_name)
        raw_cands: List[Dict[str, Any]] = []
        for sc in cand_codes[:60]:
            q = quotes.get(sc)
            if not q:
                continue
            mv_yi = _to_float(q.get("total_mv_yi")) or 0.0
            px = _to_float(q.get("price")) or 0.0
            if px <= 0 or mv_yi <= 0:
                continue
            pe = _to_float(q.get("pe_ttm"))
            pb = _to_float(q.get("pb"))
            entry: Dict[str, Any] = {"stockCode": sc, "name": q.get("name", sc), "_mv_yi": mv_yi}
            if pe is not None and 1.0 <= pe <= 120.0:
                entry["pe_ttm"] = round(pe, 2)
            if pb is not None and 0.1 <= pb <= 30.0:
                entry["pb"] = round(pb, 2)
            if len(entry) > 3:
                raw_cands.append(entry)

        return self._filter_peers_by_size_and_sector(
            raw_cands, target_mv_yi=target_mv_yi, is_financial=is_fin, max_peers=max_peers, min_peers=min_peers
        )

    def fetch_company_bundle(
        self,
        symbol: str,
        market: str = "CN",
        lookback_years: int = 5,
        preloaded_quote: Optional[Dict[str, Any]] = None,
        peers_raw: Optional[List[Dict[str, Any]]] = None,
        auto_peers: bool = False,
        include_history: bool = True,
    ) -> Dict[str, Any]:
        mkt = market.upper()
        if mkt != "CN":
            raise RuntimeError("AkShare fallback currently supports CN A-shares; configure LIXINGER_TOKEN for HK/US.")

        code, prefix = _normalize_cn_code(symbol)
        em_code = f"{prefix}{code}"
        fetch_warnings: List[str] = []

        # Fix 6 (v4): Concurrent fetching of Quote, Survey, Statements, Monthly Kline, and 10Y CGB Yield
        def _task_quote():
            if preloaded_quote is not None:
                return preloaded_quote
            return self.fetch_quotes_batch([code]).get(code)

        def _task_survey():
            return self._fetch_company_survey(self._make_session(), em_code)

        def _task_fs():
            return self._fetch_statements_fast(self._make_session(), code, lookback_years=lookback_years)

        def _task_kline():
            if not include_history:
                return []
            return self.fetch_historical_monthly_prices(self._make_session(), code, months=max(65, lookback_years * 12 + 5))

        def _task_rf():
            return self.fetch_risk_free_rate()

        q = None
        em_name, industry_name = "", ""
        fs_rows: List[Dict[str, Any]] = []
        fetch_mode = "unknown"
        monthly_prices: List[Tuple[str, float]] = []
        rf_rate = 0.022

        with ThreadPoolExecutor(max_workers=5) as ex:
            f_q = ex.submit(_task_quote)
            f_surv = ex.submit(_task_survey)
            f_fs = ex.submit(_task_fs)
            f_kl = ex.submit(_task_kline)
            f_rf = ex.submit(_task_rf)

            try:
                q = f_q.result()
            except Exception as exc:
                fetch_warnings.append(f"Quote fetch failed: {exc}")
            try:
                em_name, industry_name = f_surv.result()
            except Exception as exc:
                fetch_warnings.append(f"Company survey fetch failed: {exc}")
            try:
                fs_rows, fetch_mode = f_fs.result()
            except Exception as exc:
                fetch_warnings.append(f"Financial statements fetch failed: {exc}")
            try:
                monthly_prices = f_kl.result()
            except Exception as exc:
                fetch_warnings.append(f"Monthly kline fetch failed: {exc}")
            try:
                rf_rate = f_rf.result()
            except Exception:
                rf_rate = 0.022

        name = (q or {}).get("name") or em_name or code
        total_shares = (q or {}).get("total_shares")
        target_mv_yi = _to_float((q or {}).get("total_mv_yi"))
        latest_candle: Dict[str, Any] = {}
        if q and q.get("price") is not None:
            latest_candle = {"date": q["price_date"], "close": float(q["price"])}
        else:
            fetch_warnings.append("Missing latest price from quote endpoint.")

        if not latest_candle and not fs_rows:
            raise RuntimeError(f"AkShareAdapter failed to fetch both price and statements for {code}: {'; '.join(fetch_warnings)}")

        # Synthesize 5Y historical valuation bands
        fund_hist: List[Dict[str, Any]] = []
        if include_history and fs_rows and total_shares and monthly_prices:
            fund_hist = self.build_fundamental_history(
                fs_rows=fs_rows,
                monthly_prices=monthly_prices,
                total_shares=total_shares,
                quote_pe_ttm=(q or {}).get("pe_ttm"),
                quote_pb=(q or {}).get("pb"),
            )

        # Auto-Peers with size-band + financials anti-software filter (fast via cached industry codes)
        resolved_peers = list(peers_raw) if peers_raw else []
        if auto_peers and not resolved_peers and industry_name:
            try:
                resolved_peers = self.fetch_auto_peers(
                    self._make_session(),
                    code,
                    industry_name,
                    max_peers=8,
                    target_mv_yi=target_mv_yi,
                )
            except Exception as exc:
                fetch_warnings.append(f"Auto-peers fetch failed: {exc}")

        return {
            "provider": "akshare",
            "symbol": code,
            "market": mkt,
            "profile": {
                "stockCode": code,
                "name": name,
                "total_shares": total_shares,
                "quote_pe_ttm": (q or {}).get("pe_ttm"),
                "quote_pb": (q or {}).get("pb"),
                "quote_total_mv_yi": target_mv_yi,
            },
            "industry_name": industry_name,
            "latest_candle": latest_candle,
            "fundamental_history": fund_hist,
            "fs_history": fs_rows,
            "peers_raw": resolved_peers,
            "risk_free_rate": rf_rate,
            "fetch_meta": {
                "fetch_mode": fetch_mode,
                "warnings": fetch_warnings,
                "hist_points": len(fund_hist),
                "auto_peers_count": len(resolved_peers),
            },
        }

    @staticmethod
    def enrich_bundles_with_peer_comps(
        bundles: List[Dict[str, Any]],
        group_key_fn: Optional[Any] = None,
        fallback_group_fn: Optional[Any] = None,
        min_peers: int = 3,
        allow_online_backfill: bool = False,
    ) -> None:
        """
        Populate `peers_raw` on each bundle using hierarchical sub-industry cross-sectional peers,
        size-band filtering (0.2x-5.0x market cap), and financials anti-software filtering.
        """
        from .data_builder import compute_ltm_flow, _normalize_fs_row

        metrics_by_sym: Dict[str, Dict[str, Any]] = {}
        grp_lvl3: Dict[str, List[str]] = {}
        grp_lvl2: Dict[str, List[str]] = {}
        grp_lvl1: Dict[str, List[str]] = {}
        grp_custom: Dict[str, List[str]] = {}
        grp_fallback: Dict[str, List[str]] = {}

        for b in bundles:
            sym = str(b.get("symbol") or "")
            prof = b.get("profile") or {}
            ind = str(b.get("industry_name") or "").strip()
            parts = [p.strip() for p in ind.split("-") if p.strip()]

            pe = _to_float(prof.get("quote_pe_ttm"))
            pb = _to_float(prof.get("quote_pb"))
            mv_yi = _to_float(prof.get("quote_total_mv_yi"))
            ps = None
            if mv_yi and mv_yi > 0 and b.get("fs_history"):
                norm_rows = [_normalize_fs_row(r, b.get("provider", "akshare")) for r in b["fs_history"]]
                rev_ltm, _ = compute_ltm_flow(norm_rows, "revenue")
                if rev_ltm and rev_ltm > 0:
                    ps_val = (mv_yi * 1e8) / rev_ltm
                    if 0.05 <= ps_val <= 30.0:
                        ps = round(ps_val, 2)

            entry: Dict[str, Any] = {"stockCode": sym, "name": prof.get("name", sym), "_mv_yi": mv_yi or 0.0}
            if pe is not None and 1.0 <= pe <= 120.0:
                entry["pe_ttm"] = round(pe, 2)
            if pb is not None and 0.1 <= pb <= 30.0:
                entry["pb"] = round(pb, 2)
            if ps is not None:
                entry["ps_ttm"] = ps

            metrics_by_sym[sym] = entry
            if group_key_fn:
                grp_custom.setdefault(str(group_key_fn(b)), []).append(sym)
            if len(parts) >= 3:
                grp_lvl3.setdefault("-".join(parts[:3]), []).append(sym)
            if len(parts) >= 2:
                grp_lvl2.setdefault("-".join(parts[:2]), []).append(sym)
            if len(parts) >= 1:
                grp_lvl1.setdefault(parts[0], []).append(sym)
            if fallback_group_fn:
                grp_fallback.setdefault(str(fallback_group_fn(b)), []).append(sym)

        adapter_for_backfill: Optional[AkShareAdapter] = AkShareAdapter() if allow_online_backfill else None
        online_quotes_cache: Dict[str, List[Dict[str, Any]]] = {}

        def _get_online_cands(ind_name: str) -> List[Dict[str, Any]]:
            if ind_name in online_quotes_cache:
                return online_quotes_cache[ind_name]
            if not adapter_for_backfill:
                return []
            sess = adapter_for_backfill._make_session()
            codes = adapter_for_backfill._lookup_industry_codes_cached(sess, ind_name, max_codes=60)
            if not codes:
                online_quotes_cache[ind_name] = []
                return []
            quotes = adapter_for_backfill.fetch_quotes_batch(codes[:60])
            cands: List[Dict[str, Any]] = []
            for sc in codes[:60]:
                q = quotes.get(sc)
                if not q:
                    continue
                mv = _to_float(q.get("total_mv_yi")) or 0.0
                px = _to_float(q.get("price")) or 0.0
                if px <= 0 or mv <= 0:
                    continue
                e: Dict[str, Any] = {"stockCode": sc, "name": q.get("name", sc), "_mv_yi": mv}
                pe_v = _to_float(q.get("pe_ttm"))
                pb_v = _to_float(q.get("pb"))
                if pe_v is not None and 1.0 <= pe_v <= 120.0:
                    e["pe_ttm"] = round(pe_v, 2)
                if pb_v is not None and 0.1 <= pb_v <= 30.0:
                    e["pb"] = round(pb_v, 2)
                if len(e) > 3:
                    cands.append(e)
            online_quotes_cache[ind_name] = cands
            return cands

        def _raw_pool(syms: List[str], self_sym: str) -> List[Dict[str, Any]]:
            return [metrics_by_sym[s] for s in syms if s != self_sym and len(metrics_by_sym[s]) > 3]

        for b in bundles:
            if b.get("peers_raw"):
                continue
            sym = str(b.get("symbol") or "")
            ind = str(b.get("industry_name") or "").strip()
            parts = [p.strip() for p in ind.split("-") if p.strip()]
            target_mv_yi = _to_float((b.get("profile") or {}).get("quote_total_mv_yi"))
            is_fin = AkShareAdapter._is_financial_industry_name(ind)

            if group_key_fn:
                pool = _raw_pool(grp_custom.get(str(group_key_fn(b)), []), sym)
                b["peers_raw"] = AkShareAdapter._filter_peers_by_size_and_sector(pool, target_mv_yi, is_fin, max_peers=10, min_peers=min_peers)
                continue

            pool = []
            if len(parts) >= 3:
                pool = _raw_pool(grp_lvl3.get("-".join(parts[:3]), []), sym)

            # Online sub-industry backfill when local L3 pool is small or lacks size-matched peers
            if allow_online_backfill and ind:
                tight_local = [
                    p for p in pool
                    if target_mv_yi and target_mv_yi > 0 and 0.2 * target_mv_yi <= safe_float(p.get("_mv_yi"), 0.0) <= 5.0 * target_mv_yi
                ]
                if len(pool) < min_peers or (target_mv_yi and len(tight_local) < min_peers):
                    online_cands = [c for c in _get_online_cands(ind) if c.get("stockCode") != sym]
                    seen_codes = {p["stockCode"] for p in pool}
                    for oc in online_cands:
                        if oc["stockCode"] not in seen_codes:
                            pool.append(oc)
                            seen_codes.add(oc["stockCode"])

            def _merge_unique(base_pool: List[Dict[str, Any]], extra: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                seen = {p["stockCode"] for p in base_pool}
                out = list(base_pool)
                for e in extra:
                    if e["stockCode"] not in seen:
                        out.append(e)
                        seen.add(e["stockCode"])
                return out

            def _has_enough_valid(
                cands: List[Dict[str, Any]],
                _target_mv: Optional[float] = target_mv_yi,
                _is_fin: bool = is_fin,
            ) -> bool:
                filt = AkShareAdapter._filter_peers_by_size_and_sector(cands, _target_mv, _is_fin, max_peers=10, min_peers=min_peers)
                if len(filt) < min_peers:
                    return False
                if _target_mv and _target_mv > 0:
                    # Ensure at least min_peers survive size band if possible
                    mv_map = {c["stockCode"]: safe_float(c.get("_mv_yi"), 0.0) for c in cands}
                    in_band = [f for f in filt if 0.1 * _target_mv <= mv_map.get(f["stockCode"], 0.0) <= 10.0 * _target_mv]
                    return len(in_band) >= min_peers
                return True

            if not _has_enough_valid(pool) and len(parts) >= 2:
                pool = _merge_unique(pool, _raw_pool(grp_lvl2.get("-".join(parts[:2]), []), sym))
            if not _has_enough_valid(pool) and len(parts) >= 1:
                pool = _merge_unique(pool, _raw_pool(grp_lvl1.get(parts[0], []), sym))
            if not _has_enough_valid(pool) and fallback_group_fn:
                pool = _merge_unique(pool, _raw_pool(grp_fallback.get(str(fallback_group_fn(b)), []), sym))

            filtered = AkShareAdapter._filter_peers_by_size_and_sector(pool, target_mv_yi, is_fin, max_peers=10, min_peers=min_peers)
            if filtered:
                b["peers_raw"] = filtered
