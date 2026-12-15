#!/usr/bin/env python3
"""Dual-source A-share financial statement fetcher & forensics signal assembler.

Reuses the verified Valuation v4 dual-source pattern:
1. Primary: Lixinger OpenAPI (when `LIXINGER_TOKEN` env var or `token.cfg` is present).
2. Free fallback: EastMoney datacenter-web (3 calls, <2s/stock) + emweb companyType 3/2/1
   fallback for financial institutions (banks/insurers/brokers), plus CompanySurvey for industry.
3. Optional local JSON cache for deterministic, resumable 100+ stock batch runs.
4. Optional `risk-monitor` JSON ingestion to inject external pledge/insider/ST signals.
"""

from __future__ import annotations

import json
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from equity_valuation_risk.common.lixinger_client import resolve_lixinger_token
from equity_valuation_risk.forensics.engine.scoring import classify_sector_profile

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; Google-Agent; "
    "+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
)
LIXINGER_API_BASE = "https://open.lixinger.com/api"
_ALLOWED_FS_TYPES = {"non_financial", "bank", "insurance", "securities", "other_financial"}
_CN_ST_RE = re.compile(r"(?:^|\s)(?:\*ST|S\*ST|SST|ST(?![A-Z]))", re.IGNORECASE)


def _to_float(v: Any) -> Optional[float]:
    if v is None or v == "" or v == "--":
        return None
    try:
        f = float(v)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def normalize_cn_symbol(raw: str) -> Tuple[str, str, str]:
    """Return (6-digit code, SECUCODE e.g. '000002.SZ', EM code e.g. 'SZ000002')."""
    s = str(raw).strip().upper()
    if "." in s:
        code = s.split(".")[0].zfill(6)
    elif s.startswith(("SH", "SZ", "BJ")) and len(s) >= 8:
        code = s[2:].zfill(6)
    else:
        code = s.zfill(6)
    prefix = "BJ" if code.startswith(("4", "8", "920")) else ("SH" if code.startswith(("6", "9")) else "SZ")
    return code, f"{code}.{prefix}", f"{prefix}{code}"


class ForensicsFinancialFetcher:
    """Fetches multi-quarter financial statements for forensics signal calculation."""

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        lixinger_token: Optional[str] = None,
        timeout: int = 12,
        retries: int = 3,
        user_agent: str = DEFAULT_USER_AGENT,
    ):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.lixinger_token = (lixinger_token if lixinger_token is not None else resolve_lixinger_token()).strip()
        self.timeout = timeout
        self.retries = retries
        self.user_agent = user_agent

    def _make_session(self) -> requests.Session:
        s = requests.Session()
        s.headers.update({"User-Agent": self.user_agent})
        return s

    def _get_json(self, session: requests.Session, url: str, params: Optional[Dict[str, Any]] = None) -> Any:
        last_err: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                r = session.get(url, params=params, timeout=self.timeout)
                r.raise_for_status()
                return r.json()
            except Exception as exc:
                last_err = exc
                time.sleep(0.4 * (attempt + 1))
        raise RuntimeError(f"GET {url} failed after {self.retries} retries: {last_err}")

    def _fetch_lixinger_statements(self, code: str, lookback_years: int = 3) -> Optional[Dict[str, Any]]:
        if not self.lixinger_token:
            return None
        session = self._make_session()
        session.headers.update({"Content-Type": "application/json"})
        today = date.today()
        start_s = (today - timedelta(days=365 * lookback_years)).isoformat()
        end_s = today.isoformat()

        def _post(ep: str, body: Dict[str, Any]) -> List[Dict[str, Any]]:
            payload = dict(body)
            payload["token"] = self.lixinger_token
            r = session.post(f"{LIXINGER_API_BASE}/{ep.lstrip('/')}", json=payload, timeout=self.timeout)
            r.raise_for_status()
            j = r.json()
            if j.get("code") != 1:
                raise RuntimeError(f"Lixinger error ({ep}): {j.get('message')}")
            return j.get("data") or []

        try:
            prof = _post("cn/company", {"stockCodes": [code]})
            name = (prof[0].get("name") if prof else "") or code
            raw_fs_type = str((prof[0].get("fsType") if prof else "") or "non_financial").strip().lower()
            fs_type = raw_fs_type if raw_fs_type in _ALLOWED_FS_TYPES else "non_financial"
            ind_rows = _post("cn/company/industries", {"stockCode": code})
            sw3 = [r for r in ind_rows if r.get("source") == "sw_2021" and r.get("level") == "three"]
            industry_name = (sw3[0].get("name") if sw3 else (ind_rows[0].get("name") if ind_rows else "")) or ""

            fs_metrics = [
                "q.ps.oi.t", "q.ps.oc.t", "q.ps.np.t", "q.ps.npatoshopc.t",
                "q.ps.ieife.t", "q.ps.iiife.t",
                "q.bs.c_and_ce.t", "q.bs.st_b.t", "q.bs.ncl_w1y.t", "q.bs.lt_b.t", "q.bs.bp.t",
                "q.bs.ta.t", "q.bs.tl.t", "q.bs.te.t", "q.bs.teatoshopc.t",
                "q.bs.ar.t", "q.bs.o_r.t", "q.bs.inv.t", "q.bs.gw.t",
                "q.cfs.ncffoa.t",
            ]
            raw_rows = _post(
                f"cn/company/fs/{fs_type}",
                {"stockCodes": [code], "startDate": start_s, "endDate": end_s, "metricsList": fs_metrics},
            )
            fs_rows: List[Dict[str, Any]] = []
            for r in sorted(raw_rows, key=lambda x: str(x.get("date", ""))):
                dt = str(r.get("date", ""))[:10]
                if not dt:
                    continue
                q = r.get("q") or {}
                ps, bs, cfs = q.get("ps") or {}, q.get("bs") or {}, q.get("cfs") or {}

                def _t(d: Dict[str, Any], k: str) -> Optional[float]:
                    node = d.get(k)
                    return _to_float(node.get("t") if isinstance(node, dict) else node)

                fs_rows.append({
                    "date": dt,
                    "revenue": _t(ps, "oi"),
                    "cost_of_revenue": _t(ps, "oc"),
                    "net_income": _t(ps, "npatoshopc") or _t(ps, "np"),
                    "interest_expense": _t(ps, "ieife") or _t(ps, "fe_ie"),
                    "interest_income": _t(ps, "iiife") or _t(ps, "fe_ii"),
                    "cash": _t(bs, "c_and_ce"),
                    "short_loan": _t(bs, "st_b"),
                    "noncurrent_liab_1year": _t(bs, "ncl_w1y"),
                    "long_loan": _t(bs, "lt_b"),
                    "bonds_payable": _t(bs, "bp"),
                    "total_assets": _t(bs, "ta"),
                    "total_liabilities": _t(bs, "tl"),
                    "total_parent_equity": _t(bs, "teatoshopc") or _t(bs, "te"),
                    "receivables": _t(bs, "ar"),
                    "other_receivables": _t(bs, "o_r"),
                    "inventory": _t(bs, "inv"),
                    "goodwill": _t(bs, "gw"),
                    "operating_cash_flow": _t(cfs, "ncffoa"),
                })
            if fs_rows:
                return {
                    "provider": "lixinger_openapi",
                    "code": code,
                    "name": name,
                    "industry_name": industry_name,
                    "fs_rows": fs_rows,
                }
        except Exception:
            return None
        return None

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

    def _fetch_eastmoney_statements(self, symbol: str, lookback_quarters: int = 12) -> Dict[str, Any]:
        code, secucode, em_code = normalize_cn_symbol(symbol)
        session = self._make_session()
        name, industry_name = self._fetch_company_survey(session, em_code)

        def _dc(report_name: str) -> List[Dict[str, Any]]:
            j = self._get_json(
                session,
                "https://datacenter-web.eastmoney.com/api/data/v1/get",
                params={
                    "reportName": report_name,
                    "columns": "ALL",
                    "filter": f'(SECUCODE="{secucode}")',
                    "pageNumber": 1,
                    "pageSize": lookback_quarters,
                    "sortTypes": -1,
                    "sortColumns": "REPORT_DATE",
                },
            )
            return (j.get("result") or {}).get("data") or []

        inc_list = _dc("RPT_F10_FINANCE_GINCOME")
        bs_list = _dc("RPT_F10_FINANCE_GBALANCE")
        cf_list = _dc("RPT_F10_FINANCE_GCASHFLOW")
        provider = "eastmoney_datacenter"

        # Banks (3), insurers (2), brokers (1) fall back to emweb NewFinanceAnalysis
        if not bs_list or not cf_list:
            for ct in ("3", "2", "1", "4"):
                try:
                    rd = self._get_json(
                        session,
                        "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/zcfzbDateAjaxNew",
                        params={"companyType": ct, "reportDateType": "0", "code": em_code},
                    )
                    dlist = [str(x["REPORT_DATE"])[:10] for x in (rd.get("data") or [])[:lookback_quarters]]
                    if not dlist:
                        continue
                    bs_tmp: List[Dict[str, Any]] = []
                    cf_tmp: List[Dict[str, Any]] = []
                    inc_tmp: List[Dict[str, Any]] = []
                    for idx in range(0, len(dlist), 5):
                        ch = ",".join(dlist[idx : idx + 5])
                        rb = self._get_json(
                            session,
                            "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/zcfzbAjaxNew",
                            params={"companyType": ct, "reportDateType": "0", "reportType": "1", "dates": ch, "code": em_code},
                        )
                        bs_tmp.extend(rb.get("data") or [])
                        rc = self._get_json(
                            session,
                            "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/xjllbAjaxNew",
                            params={"companyType": ct, "reportDateType": "0", "reportType": "1", "dates": ch, "code": em_code},
                        )
                        cf_tmp.extend(rc.get("data") or [])
                        if not inc_list:
                            ri = self._get_json(
                                session,
                                "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/lrbAjaxNew",
                                params={"companyType": ct, "reportDateType": "0", "reportType": "1", "dates": ch, "code": em_code},
                            )
                            inc_tmp.extend(ri.get("data") or [])
                    if bs_tmp:
                        bs_list = bs_tmp
                        cf_list = cf_tmp
                        if not inc_list and inc_tmp:
                            inc_list = inc_tmp
                        provider = f"eastmoney_emweb_ctype_{ct}"
                        break
                except Exception:
                    continue

        by_dt: Dict[str, Dict[str, Any]] = {}
        for src in (inc_list, bs_list, cf_list):
            for r in src:
                dt = str(r.get("REPORT_DATE", ""))[:10]
                if not dt or len(dt) < 10:
                    continue
                if not name and r.get("SECURITY_NAME_ABBR"):
                    name = str(r.get("SECURITY_NAME_ABBR")).strip()
                cur = by_dt.setdefault(dt, {"REPORT_DATE": dt})
                for k, v in r.items():
                    if v is not None and k not in cur:
                        cur[k] = v

        fs_rows: List[Dict[str, Any]] = []
        for dt in sorted(by_dt.keys()):
            r = by_dt[dt]

            def _g(col: str) -> Optional[float]:
                return _to_float(r.get(col))

            fs_rows.append({
                "date": dt,
                "revenue": _g("TOTAL_OPERATE_INCOME") or _g("OPERATE_INCOME"),
                "revenue_yoy": _g("TOTAL_OPERATE_INCOME_YOY") or _g("OPERATE_INCOME_YOY"),
                "cost_of_revenue": _g("OPERATE_COST") or _g("TOTAL_OPERATE_COST"),
                "net_income": _g("PARENT_NETPROFIT") if _g("PARENT_NETPROFIT") is not None else _g("NETPROFIT"),
                "interest_expense": _g("FE_INTEREST_EXPENSE"),
                "interest_income": _g("FE_INTEREST_INCOME"),
                "cash": _g("MONETARYFUNDS"),
                "short_loan": _g("SHORT_LOAN"),
                "noncurrent_liab_1year": _g("NONCURRENT_LIAB_1YEAR"),
                "long_loan": _g("LONG_LOAN"),
                "bonds_payable": _g("BOND_PAYABLE"),
                "total_assets": _g("TOTAL_ASSETS"),
                "total_liabilities": _g("TOTAL_LIABILITIES"),
                "total_parent_equity": (
                    _g("TOTAL_PARENT_EQUITY") if _g("TOTAL_PARENT_EQUITY") is not None else _g("TOTAL_EQUITY")
                ),
                "receivables": _g("ACCOUNTS_RECE") if _g("ACCOUNTS_RECE") is not None else _g("NOTE_ACCOUNTS_RECE"),
                "receivables_yoy": _g("ACCOUNTS_RECE_YOY") if _g("ACCOUNTS_RECE_YOY") is not None else _g("NOTE_ACCOUNTS_RECE_YOY"),
                "other_receivables": _g("TOTAL_OTHER_RECE") if _g("TOTAL_OTHER_RECE") is not None else _g("OTHER_RECE"),
                "inventory": _g("INVENTORY"),
                "inventory_yoy": _g("INVENTORY_YOY"),
                "goodwill": _g("GOODWILL"),
                "operating_cash_flow": _g("NETCASH_OPERATE"),
            })

        return {
            "provider": provider,
            "code": code,
            "secucode": secucode,
            "name": name or code,
            "industry_name": industry_name,
            "fs_rows": fs_rows,
        }

    def fetch_bundle(
        self,
        symbol: str,
        name_hint: str = "",
        industry_hint: str = "",
        use_cache: bool = True,
    ) -> Dict[str, Any]:
        code, secucode, _ = normalize_cn_symbol(symbol)
        cache_file = (self.cache_dir / f"{code}.json") if self.cache_dir else None
        if use_cache and cache_file and cache_file.exists():
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if name_hint and not cached.get("name"):
                cached["name"] = name_hint
            if industry_hint and not cached.get("industry_name"):
                cached["industry_name"] = industry_hint
            cached["from_cache"] = True
            return cached

        bundle = self._fetch_lixinger_statements(code)
        if not bundle or not bundle.get("fs_rows"):
            bundle = self._fetch_eastmoney_statements(secucode)

        if name_hint and (not bundle.get("name") or bundle["name"] == code):
            bundle["name"] = name_hint
        if industry_hint and not bundle.get("industry_name"):
            bundle["industry_name"] = industry_hint
        bundle["secucode"] = secucode
        bundle["from_cache"] = False

        if cache_file and bundle.get("fs_rows"):
            cache_file.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
        return bundle


def _compute_ltm(rows: List[Dict[str, Any]], field: str) -> Optional[float]:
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
    # Annualize single YTD period if prior year absent
    month = int(ld[5:7]) if len(ld) >= 7 and ld[5:7].isdigit() else 12
    return float(latest[field]) * (12.0 / max(month, 3))


def _compute_yoy_pct(rows: List[Dict[str, Any]], field: str, direct_yoy_field: Optional[str] = None) -> Optional[float]:
    if not rows:
        return None
    latest = rows[-1]
    if direct_yoy_field and latest.get(direct_yoy_field) is not None:
        return round(float(latest[direct_yoy_field]), 2)
    cur_v = latest.get(field)
    if cur_v is None:
        return None
    ld = str(latest.get("date", ""))[:10]
    if len(ld) < 10:
        return None
    target_prev = f"{int(ld[:4]) - 1}-{ld[5:10]}"
    prev_row = next((r for r in reversed(rows) if str(r.get("date", ""))[:10] == target_prev), None)
    if prev_row is None or prev_row.get(field) is None:
        return None
    prev_v = float(prev_row[field])
    if abs(prev_v) < 1e-6:
        return None
    return round((float(cur_v) - prev_v) / abs(prev_v) * 100.0, 2)


def _format_report_period(dt: str) -> str:
    if len(dt) < 10:
        return dt
    y, md = dt[:4], dt[5:10]
    q_map = {"03-31": "Q1", "06-30": "H1", "09-30": "Q3", "12-31": "FY"}
    return f"{y}{q_map.get(md, '')}"


def assemble_forensics_input(
    bundle: Dict[str, Any],
    as_of_date: Optional[str] = None,
    risk_monitor_payload: Optional[Dict[str, Any]] = None,
    cutoff_date: Optional[str] = None,
    blind_name: bool = False,
    compute_trend: bool = True,
) -> Dict[str, Any]:
    """Convert raw financial statement bundle into v2 ForensicsInput JSON.

    Supports strict point-in-time slicing via `cutoff_date`, zero-lookahead `blind_name`
    (ignoring today's *ST/ST name tag for historical backtests), and automatic multi-quarter
    fragility trend calculation (`delta_90d`, `delta_1y`, `fragility_trend`).
    """
    fs_rows = sorted(bundle.get("fs_rows") or [], key=lambda r: str(r.get("date", "")))
    if cutoff_date:
        fs_rows = [r for r in fs_rows if str(r.get("date", ""))[:10] <= cutoff_date]
    name = str(bundle.get("name") or bundle.get("code") or "UNKNOWN").strip()
    secucode = bundle.get("secucode") or normalize_cn_symbol(bundle.get("code", "000000"))[1]
    industry_name = str(bundle.get("industry_name") or "").strip()
    profile = classify_sector_profile(industry_name, name)

    latest = fs_rows[-1] if fs_rows else {}
    latest_dt = str(latest.get("date") or "")

    rev_ltm = _compute_ltm(fs_rows, "revenue")
    ni_ltm = _compute_ltm(fs_rows, "net_income")
    ocf_ltm = _compute_ltm(fs_rows, "operating_cash_flow")
    ie_ltm = _compute_ltm(fs_rows, "interest_expense")
    ii_ltm = _compute_ltm(fs_rows, "interest_income")

    rev_yoy = _compute_yoy_pct(fs_rows, "revenue", "revenue_yoy")
    ar_yoy = _compute_yoy_pct(fs_rows, "receivables", "receivables_yoy")
    inv_yoy = _compute_yoy_pct(fs_rows, "inventory", "inventory_yoy")

    ar = latest.get("receivables")
    if profile == "DEFENSE_SEASONAL" and len(fs_rows) >= 4:
        ar_4q = [r["receivables"] for r in fs_rows[-4:] if r.get("receivables") is not None]
        if ar_4q:
            ar = sum(ar_4q) / len(ar_4q)
        if len(fs_rows) >= 8:
            ar_prev_4q = [r["receivables"] for r in fs_rows[-8:-4] if r.get("receivables") is not None]
            if ar_4q and ar_prev_4q and sum(ar_prev_4q) > 0:
                ar_yoy = round((sum(ar_4q) / len(ar_4q) - sum(ar_prev_4q) / len(ar_prev_4q)) / (sum(ar_prev_4q) / len(ar_prev_4q)) * 100.0, 2)
            inv_4q = [r["inventory"] for r in fs_rows[-4:] if r.get("inventory") is not None]
            inv_prev_4q = [r["inventory"] for r in fs_rows[-8:-4] if r.get("inventory") is not None]
            if inv_4q and inv_prev_4q and sum(inv_prev_4q) > 0:
                inv_yoy = round((sum(inv_4q) / len(inv_4q) - sum(inv_prev_4q) / len(inv_prev_4q)) / (sum(inv_prev_4q) / len(inv_prev_4q)) * 100.0, 2)
    other_ar = latest.get("other_receivables")
    gw = latest.get("goodwill")
    cash = latest.get("cash")
    ta = latest.get("total_assets")
    tl = latest.get("total_liabilities")
    eq = (
        latest.get("total_parent_equity")
        if latest.get("total_parent_equity") is not None
        else latest.get("book_value")
    )

    st_loan = (
        latest.get("short_loan")
        if latest.get("short_loan") is not None
        else latest.get("short_term_debt")
    )
    ncl_1y = latest.get("noncurrent_liab_1year")
    lt_loan = (
        latest.get("long_loan")
        if latest.get("long_loan") is not None
        else latest.get("long_term_debt")
    )
    bonds = latest.get("bonds_payable")

    has_st_debt_field = (st_loan is not None) or (ncl_1y is not None)
    short_debt = (st_loan or 0.0) + (ncl_1y or 0.0)
    has_any_debt_field = has_st_debt_field or (lt_loan is not None) or (bonds is not None)
    interest_debt = short_debt + (lt_loan or 0.0) + (bonds or 0.0)

    signals: Dict[str, Optional[float]] = {
        "ocf_ltm": round(ocf_ltm, 2) if ocf_ltm is not None else None,
        "net_income_ltm": round(ni_ltm, 2) if ni_ltm is not None else None,
        "ocf_to_net_income": (
            round(ocf_ltm / ni_ltm, 4) if (ocf_ltm is not None and ni_ltm is not None and ni_ltm > 0) else None
        ),
        "revenue_growth_yoy_pct": rev_yoy,
        "receivables_to_revenue_pct": (
            round(ar / rev_ltm * 100.0, 2) if (ar is not None and rev_ltm is not None and rev_ltm > 0) else None
        ),
        "ar_rev_scissors_pct": (
            round(ar_yoy - rev_yoy, 2) if (ar_yoy is not None and rev_yoy is not None) else None
        ),
        "sloan_accrual_ratio_pct": (
            round((ni_ltm - ocf_ltm) / ta * 100.0, 2)
            if (ni_ltm is not None and ocf_ltm is not None and ta is not None and ta > 0)
            else None
        ),
        "inventory_to_assets_pct": (
            round(latest.get("inventory") / ta * 100.0, 2)
            if (latest.get("inventory") is not None and ta is not None and ta > 0)
            else None
        ),
        "inventory_growth_yoy_pct": inv_yoy,
        "inv_rev_scissors_pct": (
            round(inv_yoy - rev_yoy, 2) if (inv_yoy is not None and rev_yoy is not None) else None
        ),
        "goodwill_to_equity_pct": (
            (100.0 if (gw or 0.0) > 0 else 0.0)
            if (eq is not None and eq <= 0)
            else (round((gw or 0.0) / eq * 100.0, 2) if (eq is not None and eq > 0) else None)
        ),
        "other_receivables_to_assets_pct": (
            round(other_ar / ta * 100.0, 2) if (other_ar is not None and ta is not None and ta > 0) else None
        ),
        "cash_to_short_debt": (
            round(cash / short_debt, 3)
            if (cash is not None and short_debt > 0)
            else (9.99 if (cash is not None and cash > 0 and (has_st_debt_field or tl is not None)) else None)
        ),
        "cash_to_assets_pct": (
            round(cash / ta * 100.0, 2) if (cash is not None and ta is not None and ta > 0) else None
        ),
        "interest_debt_to_assets_pct": (
            round(interest_debt / ta * 100.0, 2)
            if (has_any_debt_field and ta is not None and ta > 0)
            else None
        ),
        "interest_yield_spread_pct": (
            round((ie_ltm / interest_debt - ii_ltm / cash) * 100.0, 2)
            if (
                ie_ltm is not None
                and ii_ltm is not None
                and interest_debt > 0
                and cash is not None
                and cash > 0
            )
            else None
        ),
        "debt_to_assets_pct": (
            round(tl / ta * 100.0, 2) if (tl is not None and ta is not None and ta > 0) else None
        ),
    }

    # Automatic ST / negative-equity delisting redline detection
    clean_name = name.strip()
    if (not blind_name) and (bool(_CN_ST_RE.search(clean_name)) or "退" in clean_name):
        signals["st_delist_risk_score"] = 90.0
    elif eq is not None and eq <= 0:
        signals["st_delist_risk_score"] = 85.0
    else:
        signals["st_delist_risk_score"] = 0.0

    # Auto mitigants when cash flow & short-term liquidity are genuinely strong
    mit_notes: List[str] = []
    mit_credit = 0.0
    if profile != "FINANCIAL":
        csd = signals.get("cash_to_short_debt")
        if csd is not None and csd >= 3.0 and (signals.get("cash_to_assets_pct") or 0.0) < 35.0:
            mit_credit += 2.5
            mit_notes.append("现金对短债覆盖充裕 (>=3x)")
        if ni_ltm is not None and ocf_ltm is not None and ni_ltm > 0 and ocf_ltm >= ni_ltm * 1.05:
            mit_credit += 2.5
            mit_notes.append("TTM经营现金流完整覆盖归母净利润")

    payload: Dict[str, Any] = {
        "schema_version": "2.0.0",
        "as_of_date": as_of_date or date.today().isoformat(),
        "symbol": secucode,
        "name": name,
        "market": "CN",
        "industry_name": industry_name,
        "sector_profile": profile,
        "report_period": _format_report_period(latest_dt),
        "data_source": bundle.get("provider", "eastmoney_datacenter"),
        "signals": signals,
        "mitigants": {"credit": round(mit_credit, 2), "notes": mit_notes},
        "invalidators": [
            "连续两个季度 TTM 经营现金流净额/归母净利润回升至 1.0 以上",
            "应收与存货同比增速回落至营收增速以下且现金短债比恢复至 1.5 以上",
        ],
    }

    if risk_monitor_payload:
        payload = merge_risk_monitor_signals(payload, risk_monitor_payload)

    if compute_trend and len(fs_rows) >= 5:
        from equity_valuation_risk.forensics.engine.scoring import compute_fragility_score as _cfs

        _, cur_sc, _ = _cfs(payload)
        prev_q_dt = str(fs_rows[-2].get("date", ""))[:10]
        prev_y_dt = str(fs_rows[-5].get("date", ""))[:10]
        p_q = assemble_forensics_input(bundle, as_of_date=prev_q_dt, cutoff_date=prev_q_dt, blind_name=blind_name, compute_trend=False)
        p_y = assemble_forensics_input(bundle, as_of_date=prev_y_dt, cutoff_date=prev_y_dt, blind_name=blind_name, compute_trend=False)
        _, sc_q, _ = _cfs(p_q)
        _, sc_y, _ = _cfs(p_y)
        d_q = round(cur_sc - sc_q, 2)
        d_y = round(cur_sc - sc_y, 2)
        if d_q >= 8.0 or d_y >= 15.0:
            tr_label = "deteriorating"
        elif d_q <= -8.0 or d_y <= -15.0:
            tr_label = "improving"
        elif abs(d_q) >= 5.0 and (d_q * d_y < 0):
            tr_label = "volatile"
        else:
            tr_label = "stable"
        payload["trend"] = {
            "delta_30d": 0.0,
            "delta_90d": d_q,
            "delta_1y": d_y,
            "fragility_trend": tr_label,
        }

    return payload


def compute_historical_trajectory(
    bundle: Dict[str, Any],
    start_date: Optional[str] = None,
    blind_name: bool = True,
    preset: str = "standard",
) -> List[Dict[str, Any]]:
    """Replay forensics engine point-in-time across every reporting period in `bundle`."""
    from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
    from equity_valuation_risk.forensics.engine.scoring import compute_fragility_score

    rows = sorted(bundle.get("fs_rows") or [], key=lambda r: str(r.get("date", "")))
    dates = [str(r.get("date", ""))[:10] for r in rows if r.get("date")]
    # Need at least 5 quarters to compute YoY & LTM cleanly
    out: List[Dict[str, Any]] = []
    for idx, dt in enumerate(dates):
        if idx < 4:
            continue
        if start_date and dt < start_date:
            continue
        payload = assemble_forensics_input(
            bundle,
            as_of_date=dt,
            cutoff_date=dt,
            blind_name=blind_name,
            compute_trend=False,
        )
        points, score, details = compute_fragility_score(payload)
        gate = build_forensics_gate(payload, score, details, preset=preset)
        out.append({
            "date": dt,
            "report_period": payload["report_period"],
            "fragility_score": score,
            "band": gate["band"],
            "gate_action": gate["gate_action"],
            "fq": details["subscores"].get("FQ"),
            "bs": details["subscores"].get("BS"),
            "ocf_ni_risk": points.get("ocf_ni_risk"),
            "cash_debt_paradox_risk": points.get("cash_debt_paradox_risk"),
            "cash_short_debt": payload["signals"].get("cash_to_short_debt"),
            "debt_assets_pct": payload["signals"].get("debt_to_assets_pct"),
            "goodwill_eq_pct": payload["signals"].get("goodwill_to_equity_pct"),
            "other_rece_assets_pct": payload["signals"].get("other_receivables_to_assets_pct"),
            "combo_triggers": gate["combo_triggers"],
            "top_drivers": gate["top_drivers"],
        })
    return out


def merge_risk_monitor_signals(
    forensics_input: Dict[str, Any],
    risk_monitor_payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Ingest external risk-monitor JSON signals (pledge, insider selling, ST) cleanly."""
    out = dict(forensics_input)
    sig = dict(out.get("signals") or {})
    rm = risk_monitor_payload or {}

    # Support both flat dict and risk-monitor's nested dimensions structure
    dims = rm.get("dimensions") or rm.get("signals") or rm
    mapping = {
        "equity_pledge_ratio_pct": ("equity_pledge_ratio_pct", "pledge_ratio_pct", "equity_pledge"),
        "insider_net_sell_intensity": ("insider_net_sell_intensity", "insider_sell_intensity", "shareholder_risk"),
        "st_delist_risk_score": ("st_delist_risk_score", "st_delist"),
        "hype_fundamental_gap": ("hype_fundamental_gap",),
    }
    for target_k, aliases in mapping.items():
        for alias in aliases:
            v = dims.get(alias)
            if isinstance(v, dict):
                v = v.get("score") if v.get("score") is not None else v.get("value")
            fv = _to_float(v)
            if fv is not None:
                if target_k == "st_delist_risk_score":
                    sig[target_k] = max(float(sig.get(target_k) or 0.0), fv)
                else:
                    sig[target_k] = fv
                break

    out["signals"] = sig
    return out
