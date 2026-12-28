"""Authoritative Lixinger OpenAPI provider with strict Point-in-Time (PIT) enforcement."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import infer_period_slot, parse_iso_date, require_iso_date

import math
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from equity_valuation_risk.common.lixinger_client import (
    query_json as _default_query_json,
)
from equity_valuation_risk.common.lixinger_client import resolve_lixinger_token
from equity_valuation_risk.core.ledger import is_pit_available

from .cache import RateLimiter, TTLCache
from .protocol import (
    format_report_period,
    infer_archetype,
    normalize_audit_opinion,
    normalize_cn_symbol,
)

ALLOWED_FS_TYPES = frozenset({"non_financial", "bank", "insurance", "securities", "other_financial"})
_CN_ST_NAME_RE = re.compile(r"(?:^|\s)(?:\*ST|S\*ST|SST|ST(?![A-Z]))", re.IGNORECASE)

LIXINGER_FS_METRICS: list[str] = [
    # Income statement (q.ps.*) — verified against Lixinger cn/company/fs/non_financial spec
    "q.ps.oi.t",
    "q.ps.oi.t_r",
    "q.ps.oc.t",
    "q.ps.op.t",
    "q.ps.np.t",
    "q.ps.np.t_r",
    "q.ps.npatoshopc.t",
    "q.ps.npatoshopc.t_r",
    "q.ps.npadnrpatoshaopc.t",
    "q.ps.ite.t",
    "q.ps.ieife.t",
    "q.ps.iiife.t",
    "q.ps.rade.t",
    "q.ps.crade.t",
    "q.ps.ciofv.t",
    "q.ps.tfci_r.t",
    "q.ps.tfsp_r.t",
    # Balance sheet (q.bs.*)
    "q.bs.c_and_ce.t",
    "q.bs.st_b.t",
    "q.bs.ncl_w1y.t",
    "q.bs.lt_b.t",
    "q.bs.bp.t",
    "q.bs.ll.t",
    "q.bs.oei_pb.t",
    "q.bs.de.t",
    "q.bs.ta.t",
    "q.bs.ta.t_r",
    "q.bs.tl.t",
    "q.bs.te.t",
    "q.bs.teatoshopc.t",
    "q.bs.teatoshopc.t_r",
    "q.bs.mi.t",
    "q.bs.ar.t",
    "q.bs.o_r.t",
    "q.bs.inv.t",
    "q.bs.ap.t",
    "q.bs.gw.t",
    "q.bs.lt_ei.t",
    # Cash flow statement (q.cfs.*)
    "q.cfs.ncffoa.t",
    "q.cfs.ncffoa.t_r",
    "q.cfs.c_and_ce_at_eop.t",
    "q.cfs.cpfa_ia_and_ol_ta.t",
    "q.cfs.da.t",
]

# Fields tracked for .t vs .t_r restatement diffs
_RESTATEMENT_SPECS: tuple[tuple[str, str, str], ...] = (
    ("revenue", "ps", "oi"),
    ("net_income", "ps", "np"),
    ("net_profit_parent", "ps", "npatoshopc"),
    ("total_assets", "bs", "ta"),
    ("parent_equity", "bs", "teatoshopc"),
    ("ocf", "cfs", "ncffoa"),
)


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or val == "" or val == "--":
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _f0(val: float | None) -> float:
    return float(val) if val is not None else 0.0


def next_trading_day_open(published_date: str) -> str:
    """Return earliest T+1 weekday market open (``09:30:00+08:00``) for a T-day disclosure.

    Conservatively prevents intraday look-ahead bias for A-share disclosures published
    on day T (commonly after market close).
    """
    date_part = str(published_date or "").strip()[:10]
    if len(date_part) < 10:
        raise ValueError(f"Invalid published_date for PIT alignment: {published_date!r}")
    dt = require_iso_date(date_part, field_name='published_date') + timedelta(days=1)
    while dt.weekday() >= 5:  # Skip Saturday (5) and Sunday (6)
        dt += timedelta(days=1)
    return f"{dt.isoformat()}T09:30:00+08:00"


def _safe_next_trading_day_open(published_date: str) -> str:
    try:
        return next_trading_day_open(published_date)
    except ValueError:
        return ""


def _extract_pit_date(rec: dict[str, Any]) -> str:
    """Extract disclosure/publication date strictly prioritizing disclosure keys over ``date``."""
    pit_dt = (
        rec.get("reportDate")
        or rec.get("announcementDate")
        or rec.get("declarationDate")
        or rec.get("NOTICE_DATE")
        or rec.get("date")
        or ""
    )
    return str(pit_dt).strip()[:10]


def pit_filter_records(
    records: list[dict[str, Any]],
    as_of_date: str,
    *,
    strict_next_day: bool = False,
) -> list[dict[str, Any]]:
    """Filter records strictly by Point-in-Time disclosure date.

    Strictly prioritizes ``reportDate``, ``announcementDate``, and ``declarationDate``
    OVER ``date`` (which is the fiscal period end on financial statement rows).

    When ``strict_next_day=True``, a record published on day T is only visible once
    ``next_trading_day_open(T)`` is on or before ``as_of_date`` (preventing same-day
    post-close look-ahead).
    """
    cutoff = str(as_of_date).strip()
    cutoff_date = cutoff[:10]
    filtered: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        pit_str = _extract_pit_date(rec)
        if not pit_str:
            filtered.append(rec)
            continue
        if strict_next_day:
            try:
                avail = next_trading_day_open(pit_str)
            except ValueError:
                continue  # Fail-closed on malformed PIT date
            if is_pit_available(avail, cutoff):
                filtered.append(rec)
        else:
            if parse_iso_date(pit_str) is None:
                continue  # Fail-closed on malformed PIT date
            if pit_str <= cutoff_date:
                filtered.append(rec)
    return filtered


def _extract_lixinger_metric(
    row: dict[str, Any],
    section: str,
    field: str,
    suffix: str = "t",
) -> float | None:
    """Extract a Lixinger ``q.<section>.<field>.<suffix>`` value from nested or flat rows."""
    flat_key = f"q.{section}.{field}.{suffix}"
    if flat_key in row:
        return _to_float(row.get(flat_key))

    q_node = row.get("q")
    if isinstance(q_node, dict):
        sec_node = q_node.get(section)
        if isinstance(sec_node, dict):
            metric_node = sec_node.get(field)
            if isinstance(metric_node, dict):
                return _to_float(metric_node.get(suffix))
            if suffix == "t":
                return _to_float(metric_node)

    top_sec = row.get(section)
    if isinstance(top_sec, dict):
        metric_node = top_sec.get(field)
        if isinstance(metric_node, dict):
            return _to_float(metric_node.get(suffix))
        if suffix == "t":
            return _to_float(metric_node)
    return None


def compute_restatement_diff(
    t_val: float | None,
    tr_val: float | None,
    *,
    restatement_date: str | None = None,
    as_of_date: str | None = None,
) -> tuple[float | None, dict[str, float | None] | None, bool]:
    """Compute PIT-aware ``.t`` (original) vs ``.t_r`` (restated) restatement diff.

    Per Lixinger OpenAPI ``cn/company/fs/*`` specification:
    - ``.t`` is the originally reported period value (当期/累积原始值).
    - ``.t_r`` is the retrospectively adjusted / restated value (当期/累积回溯值).

    Returns ``(effective_value, diff_dict_or_none, pit_suppressed)``.
    If ``restatement_date`` is strictly after ``as_of_date``, the post-cutoff restatement
    is suppressed and the originally reported ``.t`` value is returned instead.
    """
    if (
        restatement_date
        and as_of_date
        and str(restatement_date)[:10] > str(as_of_date)[:10]
    ):
        effective = t_val if t_val is not None else tr_val
        return effective, None, True

    effective = tr_val if tr_val is not None else t_val
    if t_val is not None and tr_val is not None and abs(tr_val - t_val) > 1e-6:
        diff = round(tr_val - t_val, 4)
        diff_pct = round(diff / abs(t_val), 6) if abs(t_val) > 1e-9 else None
        return (
            effective,
            {
                "reported": t_val,
                "restated": tr_val,
                "diff": diff,
                "diff_pct": diff_pct,
            },
            False,
        )
    return effective, None, False


class LixingerProvider:
    """Authoritative Lixinger OpenAPI provider implementing ``DataProvider``.

    Returns canonical ledger dicts compatible with ``CanonicalFinancialLedger.from_dict``
    and supports dependency-injected ``query_fn`` for 100% offline deterministic testing.
    """

    def __init__(
        self,
        *,
        token: str | None = None,
        cache: TTLCache | None = None,
        rate_limiter: RateLimiter | None = None,
        query_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        strict_next_day_pit: bool = False,
        timeout: float = 30.0,
    ) -> None:
        self._token = token
        self.cache = cache or TTLCache(":memory:")
        self.rate_limiter = rate_limiter or RateLimiter(calls_per_second=4.0)
        self.strict_next_day_pit = strict_next_day_pit
        self._timeout = timeout
        self._is_custom_query_fn = query_fn is not None
        if query_fn is not None:
            self._query_fn: Callable[[str, dict[str, Any]], dict[str, Any]] = query_fn
        else:
            self._query_fn = lambda ep, params: _default_query_json(
                ep, params, token=self._token, timeout=self._timeout
            )

    @property
    def is_available(self) -> bool:
        if self._is_custom_query_fn:
            return True
        return bool(resolve_lixinger_token(self._token))

    def _call(
        self,
        endpoint: str,
        params: dict[str, Any],
        *,
        ttl_seconds: int = 14400,
    ) -> list[dict[str, Any]]:
        cache_key = TTLCache.make_key(f"lixinger:{endpoint}", params)
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        self.rate_limiter.wait()
        resp = self._query_fn(endpoint, dict(params))
        if not isinstance(resp, dict):
            raise RuntimeError(f"Lixinger API malformed response ({endpoint}): expected dict, got {type(resp).__name__}")
        if resp.get("code", 0) not in (0, 1):
            raise RuntimeError(
                f"Lixinger API error ({endpoint}): code={resp.get('code')} msg={resp.get('message') or resp.get('msg') or ''}"
            )
        data = resp.get("data", [])
        if not isinstance(data, list):
            return []
        self.cache.set(cache_key, data, ttl_seconds)
        return data

    def _safe_call(
        self,
        endpoint: str,
        params: dict[str, Any],
        warnings: list[str],
        *,
        ttl_seconds: int = 14400,
    ) -> list[dict[str, Any]]:
        try:
            return self._call(endpoint, params, ttl_seconds=ttl_seconds)
        except Exception as exc:
            warnings.append(f"lixinger:{endpoint} failed: {exc}")
            return []

    @staticmethod
    def _parse_fs_row(row: dict[str, Any], as_of: str) -> dict[str, Any]:
        period_end = str(row.get("date") or "")[:10]
        published_date = _extract_pit_date(row) or period_end
        known_at = _safe_next_trading_day_open(published_date) if len(published_date) == 10 else ""
        restatement_date = (
            row.get("restatementDate")
            or row.get("amendmentDate")
            or row.get("updateDate")
        )

        # Restatement-aware extraction for tracked metrics
        restatement_diffs: dict[str, dict[str, float | None]] = {}
        pit_suppressed = False
        tracked_values: dict[str, float | None] = {}
        for canonical_name, sec, field in _RESTATEMENT_SPECS:
            t_val = _extract_lixinger_metric(row, sec, field, "t")
            tr_val = _extract_lixinger_metric(row, sec, field, "t_r")
            eff, diff_rec, suppressed = compute_restatement_diff(
                t_val,
                tr_val,
                restatement_date=str(restatement_date)[:10] if restatement_date else None,
                as_of_date=as_of,
            )
            tracked_values[canonical_name] = eff
            if diff_rec is not None:
                restatement_diffs[canonical_name] = diff_rec
            if suppressed:
                pit_suppressed = True

        monetary_funds = _extract_lixinger_metric(row, "bs", "c_and_ce", "t")
        if monetary_funds is None:
            monetary_funds = _extract_lixinger_metric(row, "bs", "mf", "t")
        cash_and_equivalents_end = _extract_lixinger_metric(row, "cfs", "c_and_ce_at_eop", "t")
        restricted_cash_gap = (
            round(monetary_funds - cash_and_equivalents_end, 4)
            if (monetary_funds is not None and cash_and_equivalents_end is not None)
            else None
        )
        restricted_cash_ratio = (
            round(restricted_cash_gap / monetary_funds, 6)
            if (restricted_cash_gap is not None and monetary_funds is not None and monetary_funds > 0)
            else None
        )

        raw_q = row.get("q")
        q_node: dict[str, Any] = raw_q if isinstance(raw_q, dict) else {}
        raw_opinion = (
            row.get("auditOpinionType")
            or q_node.get("auditOpinionType")
            or row.get("audit_opinion")
        )
        audit_opinion = normalize_audit_opinion(raw_opinion)

        def _first_metric(*specs: tuple[str, str, str]) -> float | None:
            for sec, field, sfx in specs:
                val = _extract_lixinger_metric(row, sec, field, sfx)
                if val is not None:
                    return val
            return None

        rd_exp = _first_metric(("ps", "rade", "t"), ("ps", "r_d_e", "t"))
        cap_rd = _first_metric(("ps", "crade", "t"), ("bs", "de", "t"))
        deducted_np = _first_metric(("ps", "npadnrpatoshaopc", "t"), ("ps", "npatoshopc_nrgal", "t"))
        interest_income = _first_metric(("ps", "iiife", "t"), ("ps", "fe_ii", "t"))
        interest_expense = _first_metric(("ps", "ieife", "t"), ("ps", "fe_ie", "t"))
        income_tax = _first_metric(("ps", "ite", "t"), ("ps", "it", "t"))
        goodwill = _first_metric(("bs", "gw", "t"), ("bs", "g", "t"))
        fv_gain = _first_metric(("ps", "ciofv", "t"))
        top5_cust = _first_metric(("ps", "tfci_r", "t"))
        top5_supp = _first_metric(("ps", "tfsp_r", "t"))
        np_diff = (restatement_diffs.get("net_profit_parent") or {}).get("diff") or 0.0
        eq_diff = (restatement_diffs.get("parent_equity") or {}).get("diff") or 0.0

        return {
            # CanonicalFinancialLedger / FinancialPeriod fields
            "report_period": period_end,
            "period_type": (
                _pt if (_pt := infer_period_slot("", period_end)) != "UNKNOWN" else "FY"
            ),
            "published_date": published_date,
            "known_at": known_at,
            "revenue": _f0(tracked_values["revenue"]),
            "operating_profit": _f0(_extract_lixinger_metric(row, "ps", "op", "t")),
            "net_profit_parent": _f0(tracked_values["net_profit_parent"]),
            "deducted_net_profit": _f0(deducted_np),
            "ocf": _f0(tracked_values["ocf"]),
            "capex": abs(_f0(_extract_lixinger_metric(row, "cfs", "cpfa_ia_and_ol_ta", "t"))),
            "da": _f0(_extract_lixinger_metric(row, "cfs", "da", "t")),
            "monetary_funds": _f0(monetary_funds),
            "cash_and_equivalents_end": _f0(cash_and_equivalents_end),
            "interest_income": abs(_f0(interest_income)),
            "interest_expense": abs(_f0(interest_expense)),
            "short_term_debt": _f0(_extract_lixinger_metric(row, "bs", "st_b", "t")),
            "noncurrent_liab_1y": _f0(_extract_lixinger_metric(row, "bs", "ncl_w1y", "t")),
            "long_term_debt": _f0(_extract_lixinger_metric(row, "bs", "lt_b", "t")),
            "bonds_payable": _f0(_extract_lixinger_metric(row, "bs", "bp", "t")),
            "lease_liabilities": _f0(_extract_lixinger_metric(row, "bs", "ll", "t")),
            "perpetual_bonds": _f0(_extract_lixinger_metric(row, "bs", "oei_pb", "t")),
            "accounts_receivable": _f0(_extract_lixinger_metric(row, "bs", "ar", "t")),
            "other_receivables": _f0(_extract_lixinger_metric(row, "bs", "o_r", "t")),
            "inventory": _f0(_extract_lixinger_metric(row, "bs", "inv", "t")),
            "goodwill": _f0(goodwill),
            "total_assets": _f0(tracked_values["total_assets"]),
            "total_liabilities": _f0(_extract_lixinger_metric(row, "bs", "tl", "t")),
            "parent_equity": _f0(tracked_values["parent_equity"]),
            "capitalized_rd": _f0(cap_rd),
            "total_rd": _f0(rd_exp) + _f0(cap_rd),
            "fair_value_change_gain": _f0(fv_gain),
            "top5_customer_ratio": top5_cust,
            "top5_supplier_ratio": top5_supp,
            "audit_opinion": audit_opinion,
            "restatement_net_profit_diff": float(np_diff),
            "restatement_equity_diff": float(eq_diff),
            "restatement_reason": "lixinger_t_vs_t_r" if restatement_diffs else "",
            # Extended diagnostic metadata
            "period_end": period_end,
            "report_period_label": format_report_period(period_end),
            "cost_of_revenue": _extract_lixinger_metric(row, "ps", "oc", "t"),
            "net_income": tracked_values["net_income"],
            "income_tax": income_tax,
            "total_equity": _extract_lixinger_metric(row, "bs", "te", "t"),
            "minority_interest": _extract_lixinger_metric(row, "bs", "mi", "t"),
            "accounts_payable": _extract_lixinger_metric(row, "bs", "ap", "t"),
            "long_term_equity_investment": _extract_lixinger_metric(row, "bs", "lt_ei", "t"),
            "restricted_cash_gap": restricted_cash_gap,
            "restricted_cash_ratio": restricted_cash_ratio,
            "restatement_diffs": restatement_diffs,
            "has_restatement": bool(restatement_diffs),
            "restatement_pit_suppressed": pit_suppressed,
        }

    def fetch_ledger(
        self,
        symbol: str,
        as_of: str,
        lookback_years: int = 5,
    ) -> dict[str, Any]:
        """Fetch a PIT-safe canonical financial ledger from Lixinger OpenAPI."""
        code, secucode, _ = normalize_cn_symbol(symbol)
        as_of_full = str(as_of).strip()
        as_of_date = as_of_full[:10]
        end_dt = require_iso_date(as_of_date, field_name='as_of')
        start_fs = (end_dt - timedelta(days=365 * max(lookback_years, 1) + 120)).strftime("%Y-%m-%d")
        start_1y = (end_dt - timedelta(days=365)).strftime("%Y-%m-%d")
        start_180d = (end_dt - timedelta(days=180)).strftime("%Y-%m-%d")
        start_45d = (end_dt - timedelta(days=45)).strftime("%Y-%m-%d")

        warnings: list[str] = []

        # 1. Company basic profile & fsType routing (fallback to cn/company/profile if cn/company unavailable)
        prof_rows = self._safe_call("cn/company", {"stockCodes": [code]}, warnings, ttl_seconds=43200)
        if not prof_rows:
            fallback_rows = self._safe_call(
                "cn/company/profile", {"stockCodes": [code]}, warnings, ttl_seconds=43200
            )
            if fallback_rows:
                prof_rows = fallback_rows
        profile = prof_rows[0] if prof_rows else {"stockCode": code, "name": code}
        name = str(profile.get("name") or profile.get("companyName") or code).strip()
        raw_fs_type = str(profile.get("fsType") or "non_financial").strip().lower()
        fs_type = raw_fs_type if raw_fs_type in ALLOWED_FS_TYPES else "non_financial"
        upper_name = name.upper().replace(" ", "")
        is_st = bool(_CN_ST_NAME_RE.search(name)) or "*ST" in upper_name or "退" in upper_name

        # 2. Shenwan 2021 (sw_2021) industry classification
        # Note: live Lixinger cn/company/industries omits "level"; identify L3 by 6-digit code not ending in "00".
        ind_rows = self._safe_call("cn/company/industries", {"stockCode": code}, warnings, ttl_seconds=43200)
        sw_any = [r for r in ind_rows if r.get("source") == "sw_2021"]
        sw3 = [
            r
            for r in sw_any
            if r.get("level") == "three"
            or (
                not r.get("level")
                and len(str(r.get("stockCode") or "").strip()) == 6
                and not str(r.get("stockCode") or "").strip().endswith("00")
            )
        ]
        chosen_ind = sw3[0] if sw3 else (sw_any[-1] if sw_any else (ind_rows[0] if ind_rows else {}))
        industry_name = str(chosen_ind.get("name") or "").strip()
        industry_code = str(chosen_ind.get("stockCode") or "").strip()
        archetype = infer_archetype(fs_type, industry_name, name)

        # 3. Financial statements (routed by fs_type, strictly PIT-filtered)
        fs_raw = self._safe_call(
            f"cn/company/fs/{fs_type}",
            {
                "stockCodes": [code],
                "startDate": start_fs,
                "endDate": as_of_date,
                "metricsList": list(LIXINGER_FS_METRICS),
            },
            warnings,
            ttl_seconds=86400,
        )
        fs_pit = pit_filter_records(fs_raw, as_of_full, strict_next_day=self.strict_next_day_pit)
        # Deduplicate same period_end (keep latest PIT announcement / restatement)
        fs_by_end: dict[str, dict[str, Any]] = {}
        for r in sorted(
            fs_pit,
            key=lambda x: (str(x.get("date", ""))[:10], _extract_pit_date(x)),
        ):
            dt_key = str(r.get("date", ""))[:10]
            if dt_key:
                fs_by_end[dt_key] = r
        periods = [self._parse_fs_row(fs_by_end[k], as_of_date) for k in sorted(fs_by_end.keys())]

        # 4. Fundamental snapshot & candlesticks
        fund_raw = self._safe_call(
            f"cn/company/fundamental/{fs_type}",
            {
                "stockCodes": [code],
                "startDate": start_45d,
                "endDate": as_of_date,
                "metricsList": ["mc", "cmc", "fmc", "pe_ttm", "pb", "ps_ttm", "dyr", "sp"],
            },
            warnings,
            ttl_seconds=14400,
        )
        fund_pit = pit_filter_records(fund_raw, as_of_date)
        fund_pit.sort(key=lambda r: str(r.get("date", ""))[:10])
        latest_fund = fund_pit[-1] if fund_pit else {}

        candles_raw = self._safe_call(
            "cn/company/candlestick",
            {
                "stockCode": code,
                "type": "ex_rights",
                "startDate": start_45d,
                "endDate": as_of_date,
            },
            warnings,
            ttl_seconds=3600,
        )
        candles_pit = pit_filter_records(candles_raw, as_of_date)
        candles_pit.sort(key=lambda r: str(r.get("date", ""))[:10])
        latest_candle = candles_pit[-1] if candles_pit else {}

        # 5. Governance & risk events (inquiry, measures, pledge)
        inquiries = pit_filter_records(
            self._safe_call(
                "cn/company/inquiry",
                {"stockCode": code, "startDate": start_1y, "endDate": as_of_date},
                warnings,
                ttl_seconds=14400,
            ),
            as_of_full,
            strict_next_day=self.strict_next_day_pit,
        )
        measures = pit_filter_records(
            self._safe_call(
                "cn/company/measures",
                {"stockCode": code, "startDate": start_1y, "endDate": as_of_date},
                warnings,
                ttl_seconds=14400,
            ),
            as_of_full,
            strict_next_day=self.strict_next_day_pit,
        )
        pledges = pit_filter_records(
            self._safe_call(
                "cn/company/pledge",
                {"stockCode": code, "startDate": start_180d, "endDate": as_of_date},
                warnings,
                ttl_seconds=43200,
            ),
            as_of_full,
            strict_next_day=self.strict_next_day_pit,
        )
        pledges.sort(key=lambda r: str(r.get("date", ""))[:10])

        latest_pledge_ratio = 0.0
        if pledges:
            last_pledge = pledges[-1]
            raw_pr = None
            for pkey in (
                "accumulatedPledgePercentageOfTotalEquity",
                "pledgePercentageOfTotalEquity",
                "accumulatedPledgeRatioOfControllingShareholder",
                "pledgeRatio",
                "pledge_ratio_pct",
            ):
                raw_pr = _to_float(last_pledge.get(pkey))
                if raw_pr is not None:
                    break
            if raw_pr is not None:
                latest_pledge_ratio = round(raw_pr * 100.0 if raw_pr <= 1.0 else raw_pr, 4)

        # 6. Macro risk-free rate (10Y China Treasury yield)
        debt_raw = self._safe_call(
            "macro/national-debt",
            {
                "areaCode": "cn",
                "startDate": start_45d,
                "endDate": as_of_date,
                "metricsList": ["tcm_y10"],
            },
            warnings,
            ttl_seconds=43200,
        )
        debt_pit = pit_filter_records(debt_raw, as_of_date)
        debt_pit.sort(key=lambda r: str(r.get("date", ""))[:10])
        risk_free_rate = 0.022
        if debt_pit:
            raw_rf = _to_float(debt_pit[-1].get("tcm_y10"))
            if raw_rf is not None:
                risk_free_rate = round(raw_rf / 100.0 if raw_rf > 1.0 else raw_rf, 6)

        price = _to_float(latest_candle.get("close")) or _to_float(latest_fund.get("sp")) or 0.0
        mc = _to_float(latest_fund.get("mc")) or 0.0
        fmc = _to_float(latest_fund.get("fmc")) or _to_float(latest_fund.get("cmc")) or 0.0
        shares = round(mc / price, 2) if (mc > 0 and price > 0) else 0.0
        recent_amounts = [
            float(c["amount"]) for c in candles_pit[-20:] if _to_float(c.get("amount")) is not None
        ]
        adv_20d = round(sum(recent_amounts) / len(recent_amounts), 2) if recent_amounts else 0.0

        market_data = {
            "as_of": as_of_date,
            "price": price,
            "shares_outstanding": shares,
            "market_cap": mc,
            "float_market_cap": fmc,
            "pe_ttm": _to_float(latest_fund.get("pe_ttm")),
            "pb": _to_float(latest_fund.get("pb")),
            "ps_ttm": _to_float(latest_fund.get("ps_ttm")),
            "adv_20d": adv_20d,
            "risk_free_rate_10y": risk_free_rate,
            "sw_l3_industry": industry_name,
            "sw_l3_code": industry_code,
        }

        governance = {
            "pledge_ratio_pct": latest_pledge_ratio,
            "inquiry_letters": inquiries,
            "regulatory_measures": measures,
            "is_st": is_st,
            "delist_risk_flags": ["ST_DESIGNATED"] if is_st else [],
        }

        return {
            # CanonicalFinancialLedger.from_dict top-level contract
            "instrument_id": f"CN:{code}",
            "symbol": secucode,
            "name": name,
            "market": "CN",
            "as_of": as_of_date,
            "archetype": archetype,
            "periods": periods,
            "governance": governance,
            "market_data": market_data,
            "data_sources": ["lixinger_openapi"],
            # Extended provider metadata
            "code": code,
            "provider": "lixinger",
            "fs_type": fs_type,
            "profile": profile,
            "pledges": pledges,
            "provenance": {
                "provider": "lixinger",
                "as_of": as_of_date,
                "pit_enforced": True,
                "strict_next_day_pit": self.strict_next_day_pit,
                "warnings": warnings,
            },
        }
