"""Tushare Pro fundamental data provider implementing ``DataProvider``.

Calls Tushare Pro's direct HTTP JSON gateway (``https://api.tushare.pro``) using
``requests`` without requiring the ``tushare`` SDK package. Strictly scoped to
subjective fundamental equity research (3 statements, audit opinion, daily valuation
anchors, dividends, share pledge, buybacks, and main business segments).

Key engineering guarantees:
- Strict Point-in-Time filtering via ``f_ann_date`` (fallback ``ann_date``) <= ``as_of``
- Consolidated statement selection (``report_type == "1"``) with revision tracking
  (``update_flag``) and automatic restatement diff calculation
- Explicit missing-field provenance (no silent zero-filling illusion)
- Graceful degradation per endpoint when a token lacks Tushare point tier
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import parse_iso_date, require_iso_date

import math
import os
import re
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import requests

from equity_valuation_risk.core.ledger import is_pit_available
from equity_valuation_risk.core.observations import (
    ObservationStatus,
    parse_optional_float,
)

from equity_valuation_risk.common.numerics import safe_float, parse_update_flag, safe_int
from .cache import RateLimiter, TTLCache
from .lixinger_provider import next_trading_day_open
from .protocol import (
    format_report_period,
    infer_archetype,
    normalize_audit_opinion,
    normalize_cn_symbol,
)

TUSHARE_API_URL = "https://api.tushare.pro"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; Google-Agent; "
    "+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
)
_CN_ST_NAME_RE = re.compile(r"(?:^|\s)(?:\*ST|S\*ST|SST|ST(?![A-Z]))", re.IGNORECASE)

PostJsonFn = Callable[[str, dict[str, Any]], dict[str, Any]]


class TushareAPIError(RuntimeError):
    """Raised when Tushare Pro HTTP API returns a non-zero business error code."""

    def __init__(self, api_name: str, code: int | str, message: str) -> None:
        self.api_name = api_name
        self.code = code
        self.message = message
        super().__init__(f"Tushare API {api_name} failed (code={code}): {message}")


_PERMANENT_ERROR_KEYWORDS = ("权限", "积分", "permission", "token", "invalid")
_RETRYABLE_ERROR_CODES = frozenset({"429", "-2001", "500", "502", "503", "504"})
_RETRYABLE_ERROR_KEYWORDS = (
    "每分钟最多访问",
    "每小时最多访问",
    "访问频率",
    "频率限制",
    "请求频繁",
    "too many",
    "rate limit",
    "系统繁忙",
    "service unavailable",
    "timeout",
    "timed out",
)


def _is_retryable_tushare_error(code: int | str, message: str) -> bool:
    """Return True only for transient/rate-limit errors; permanent auth/points errors fail fast."""
    msg_lower = str(message or "").lower()
    if any(kw in msg_lower for kw in _PERMANENT_ERROR_KEYWORDS):
        return False
    if str(code) in _RETRYABLE_ERROR_CODES:
        return True
    return any(kw in msg_lower for kw in _RETRYABLE_ERROR_KEYWORDS)


def _fmt_ymd_compact(iso_date: str) -> str:
    return str(iso_date or "")[:10].replace("-", "")


def _fmt_ymd_iso(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return s


def _is_nominee_holder(hname: str) -> bool:
    low = hname.lower().replace(" ", "")
    return any(
        tok in low
        for tok in (
            "hkscc",
            "香港中央结算",
            "中央证券登记",
            "中国证券登记结算",
            "中央结算",
        )
    )


def _effective_control_stakes(
    top_rows: list[tuple[str, float, str]],
) -> list[tuple[str, float]]:
    """Compute effective shareholder stakes for control-stability gap.

    Filters omnibus/nominee clearing accounts (e.g. HKSCC) and merges
    exact-ratio same-group parent/subsidiary entries sharing a 4-char prefix.
    """
    non_nom = [(n, r) for n, r, _ in top_rows if not _is_nominee_holder(n)]
    base = non_nom if non_nom else [(n, r) for n, r, _ in top_rows]
    merged: list[tuple[str, float]] = []
    for hname, hr in base:
        prefix = hname[:4] if len(hname) >= 4 else ""
        if (
            merged
            and prefix
            and merged[-1][0].startswith(prefix)
            and abs(merged[-1][1] - hr) <= 1e-3
        ):
            merged[-1] = (merged[-1][0], merged[-1][1] + hr)
        else:
            merged.append((hname, hr))
    merged.sort(key=lambda x: -x[1])
    return merged


def _is_st_name(name: str) -> bool:
    raw = str(name or "").strip()
    compact = raw.upper().replace(" ", "")
    return bool(_CN_ST_NAME_RE.search(raw)) or "*ST" in compact or "退" in compact


def _extract_opt(
    row: dict[str, Any],
    keys: tuple[str, ...],
    *,
    field_name: str,
    missing_fields: list[str],
    scale: float = 1.0,
) -> float:
    """Extract numeric field while explicitly recording missing keys in ``missing_fields``."""
    for key in keys:
        if key in row and row[key] is not None and row[key] != "":
            val, status = parse_optional_float(row[key])
            if status == ObservationStatus.REPORTED and val is not None:
                return val * scale
    missing_fields.append(field_name)
    return 0.0


def _extract_nullable_opt(
    row: dict[str, Any],
    keys: tuple[str, ...],
    *,
    field_name: str,
    missing_fields: list[str],
    scale: float = 1.0,
) -> float | None:
    """Extract an optional numeric field returning ``None`` when absent."""
    for key in keys:
        if key in row and row[key] is not None and row[key] != "":
            val, status = parse_optional_float(row[key])
            if status == ObservationStatus.REPORTED and val is not None:
                return val * scale
    missing_fields.append(field_name)
    return None


def _infer_period_type(end_iso: str) -> str:
    if end_iso.endswith("-03-31"):
        return "Q1"
    if end_iso.endswith("-06-30"):
        return "H1"
    if end_iso.endswith("-09-30"):
        return "Q3"
    return "FY"


def _pick_pit_revision(
    rows: list[dict[str, Any]],
    as_of: str,
    *,
    strict_next_day_pit: bool = False,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Select consolidated PIT-visible rows per ``end_date`` and retain revision history."""
    by_period: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        report_type = str(row.get("report_type") or "1").strip()
        if report_type not in {"1", ""}:
            continue
        end_iso = _fmt_ymd_iso(row.get("end_date"))
        if not end_iso:
            continue
        pub_iso = _fmt_ymd_iso(row.get("f_ann_date") or row.get("ann_date"))
        if not pub_iso:
            continue
        try:
            known_at = next_trading_day_open(pub_iso) if strict_next_day_pit else pub_iso
        except ValueError:
            continue
        if not is_pit_available(known_at, as_of):
            continue
        enriched = dict(row)
        enriched["_end_iso"] = end_iso
        enriched["_pub_iso"] = pub_iso
        enriched["_known_at"] = known_at
        by_period.setdefault(end_iso, []).append(enriched)

    selected: dict[str, dict[str, Any]] = {}
    for end_iso, candidates in by_period.items():
        # Prefer latest update_flag (1 = restated/updated > 0 = original), then latest ann_date
        candidates.sort(
            key=lambda r: (
                parse_update_flag(r.get("update_flag"), default=0),
                _fmt_ymd_iso(r.get("f_ann_date") or r.get("ann_date")),
            )
        )
        selected[end_iso] = candidates[-1]
    return selected, by_period


class TushareProvider:
    """Tushare Pro fundamental data provider implementing ``DataProvider``."""

    def __init__(
        self,
        token: str | None = None,
        *,
        cache: TTLCache | None = None,
        rate_limiter: RateLimiter | None = None,
        post_json_fn: PostJsonFn | None = None,
        strict_next_day_pit: bool = False,
        timeout: float = 25.0,
        retries: int = 3,
        rate_limit_retries: int = 3,
        rate_limit_backoff: float = 15.0,
        sleep_fn: Callable[[float], None] | None = None,
        default_rf_10y: float = 0.022,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.token = (token if token is not None else os.getenv("TUSHARE_TOKEN", "")).strip()
        self.cache = cache or TTLCache(":memory:")
        self.rate_limiter = rate_limiter or RateLimiter(calls_per_second=3.0)
        self._custom_post_json_fn = post_json_fn
        self.strict_next_day_pit = strict_next_day_pit
        self.timeout = timeout
        self.retries = max(1, int(retries))
        self.rate_limit_retries = max(1, int(rate_limit_retries))
        self.rate_limit_backoff = max(0.0, float(rate_limit_backoff))
        self._sleep = sleep_fn or time.sleep
        self.default_rf_10y = default_rf_10y
        self.user_agent = user_agent

    @property
    def is_available(self) -> bool:
        return bool(self.token) or self._custom_post_json_fn is not None

    def _http_post(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._custom_post_json_fn is not None:
            return self._custom_post_json_fn(TUSHARE_API_URL, payload)
        if not self.token:
            raise ValueError("TUSHARE_TOKEN is required for live TushareProvider requests.")

        last_err: Exception | None = None
        headers = {"User-Agent": self.user_agent, "Content-Type": "application/json"}
        with requests.Session() as sess:
            sess.headers.update(headers)
            for attempt in range(self.retries):
                try:
                    resp = sess.post(TUSHARE_API_URL, json=payload, timeout=self.timeout)
                    resp.raise_for_status()
                    return resp.json()
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    if attempt < self.retries - 1:
                        self._sleep(1.0 * (attempt + 1))
        raise RuntimeError(f"Tushare POST failed after {self.retries} retries: {last_err}")

    def query_table(
        self,
        api_name: str,
        params: dict[str, Any] | None = None,
        *,
        fields: str | None = None,
        ttl_seconds: int = 14400,
    ) -> list[dict[str, Any]]:
        """Query a Tushare Pro table endpoint and return rows as list of dicts."""
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        cache_key = TTLCache.make_key(
            f"tushare:{api_name}",
            {"params": clean_params, "fields": fields or ""},
        )
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        all_rows: list[dict[str, Any]] = []
        page_offset = safe_int(clean_params.get("offset"), 0) if "offset" in clean_params else 0
        caller_explicit_paging = "offset" in clean_params or "limit" in clean_params
        truncated = False
        max_pages = 20
        for page_idx in range(max_pages):
            req_params = dict(clean_params)
            if page_idx > 0:
                req_params["offset"] = page_offset
            body: dict[str, Any] = {
                "api_name": api_name,
                "token": self.token,
                "params": req_params,
            }
            if fields:
                body["fields"] = fields

            resp: dict[str, Any] = {}
            for rl_attempt in range(self.rate_limit_retries):
                self.rate_limiter.wait()
                resp = self._http_post(body)
                if not isinstance(resp, dict):
                    raise TushareAPIError(api_name, -1, f"Unexpected response type: {type(resp).__name__}")
                code = resp.get("code")
                if code in (0, "0", None):
                    break
                msg = str(resp.get("msg") or "unknown error")
                if _is_retryable_tushare_error(code, msg) and rl_attempt < self.rate_limit_retries - 1:
                    self._sleep(self.rate_limit_backoff * (rl_attempt + 1))
                    continue
                raise TushareAPIError(api_name, code, msg)

            data = resp.get("data")
            if not isinstance(data, dict):
                break
            col_names = data.get("fields") or []
            items = data.get("items") or []
            page_rows = [dict(zip(col_names, row, strict=False)) for row in items]
            all_rows.extend(page_rows)
            has_more = bool(data.get("has_more"))
            if not has_more or not items or caller_explicit_paging:
                break
            page_offset += len(items)
            if page_idx == max_pages - 1:
                truncated = True
        if not truncated:
            self.cache.set(cache_key, all_rows, ttl_seconds)
        return all_rows

    def _safe_query(
        self,
        api_name: str,
        params: dict[str, Any],
        warnings: list[str],
        missing_endpoints: list[str],
        *,
        fields: str | None = None,
        ttl_seconds: int = 14400,
    ) -> list[dict[str, Any]]:
        try:
            return self.query_table(api_name, params, fields=fields, ttl_seconds=ttl_seconds)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"tushare:{api_name} unavailable: {exc}")
            missing_endpoints.append(api_name)
            return []

    def fetch_dividend_records(self, symbol: str, as_of: str) -> list[dict[str, Any]]:
        """Fetch PIT-filtered dividend records (distinguishing proposal vs implemented)."""
        _, ts_code, _ = normalize_cn_symbol(symbol)
        rows = self.query_table("dividend", {"ts_code": ts_code})
        out: list[dict[str, Any]] = []
        for r in rows:
            ann_iso = _fmt_ymd_iso(r.get("ann_date") or r.get("imp_ann_date") or r.get("ex_date"))
            if ann_iso and not is_pit_available(ann_iso, as_of):
                continue
            cash_val, cash_status = parse_optional_float(r.get("cash_div_tax"))
            stk_val, _ = parse_optional_float(r.get("stk_div"))
            out.append(
                {
                    "end_date": _fmt_ymd_iso(r.get("end_date")),
                    "ann_date": ann_iso,
                    "ex_date": _fmt_ymd_iso(r.get("ex_date")),
                    "div_proc": str(r.get("div_proc") or ""),
                    "cash_div_tax": cash_val,
                    "cash_div_status": cash_status.value,
                    "stk_div": stk_val,
                }
            )
        return out

    def fetch_repurchase_records(self, symbol: str, as_of: str) -> list[dict[str, Any]]:
        """Fetch PIT-filtered share repurchase records."""
        _, ts_code, _ = normalize_cn_symbol(symbol)
        rows = self.query_table("repurchase", {"ts_code": ts_code})
        out: list[dict[str, Any]] = []
        for r in rows:
            ann_iso = _fmt_ymd_iso(r.get("ann_date"))
            if ann_iso and not is_pit_available(ann_iso, as_of):
                continue
            amt, amt_status = parse_optional_float(r.get("amount"))
            vol, _ = parse_optional_float(r.get("vol"))
            out.append(
                {
                    "ann_date": ann_iso,
                    "end_date": _fmt_ymd_iso(r.get("end_date")),
                    "proc": str(r.get("proc") or ""),
                    "amount": amt,
                    "amount_status": amt_status.value,
                    "vol": vol,
                }
            )
        return out

    def fetch_main_business_segments(self, symbol: str, as_of: str) -> list[dict[str, Any]]:
        """Fetch PIT-filtered main business revenue/cost/profit segment breakdown."""
        _, ts_code, _ = normalize_cn_symbol(symbol)
        rows = self.query_table("fina_mainbz", {"ts_code": ts_code, "type": "P"})
        out: list[dict[str, Any]] = []
        for r in rows:
            ann_iso = _fmt_ymd_iso(r.get("ann_date"))
            if ann_iso and not is_pit_available(ann_iso, str(as_of)[:10]):
                continue
            end_iso = _fmt_ymd_iso(r.get("end_date"))
            if end_iso and end_iso > str(as_of)[:10]:
                continue
            sales, sales_status = parse_optional_float(r.get("bz_sales"))
            cost, _ = parse_optional_float(r.get("bz_cost"))
            profit, _ = parse_optional_float(r.get("bz_profit"))
            out.append(
                {
                    "end_date": end_iso,
                    "bz_item": str(r.get("bz_item") or ""),
                    "bz_sales": sales,
                    "bz_sales_status": sales_status.value,
                    "bz_cost": cost,
                    "bz_profit": profit,
                }
            )
        return out

    def fetch_ledger(
        self,
        symbol: str,
        as_of: str,
        lookback_years: int = 5,
    ) -> dict[str, Any]:
        """Fetch a PIT-safe canonical financial ledger from Tushare Pro."""
        code, ts_code, _ = normalize_cn_symbol(symbol)
        cutoff = str(as_of)[:10]
        as_of_d = require_iso_date(cutoff, field_name='as_of')
        start_d = as_of_d - timedelta(days=366 * max(1, int(lookback_years)) + 180)
        start_compact = start_d.strftime("%Y%m%d")
        end_compact = as_of_d.strftime("%Y%m%d")

        warnings: list[str] = []
        missing_endpoints: list[str] = []

        # 1. Company basic metadata
        basics = self._safe_query("stock_basic", {"ts_code": ts_code}, warnings, missing_endpoints, ttl_seconds=43200)
        basic_row = basics[0] if basics else {}
        name = str(basic_row.get("name") or code)
        industry = str(basic_row.get("industry") or "")
        archetype = infer_archetype("", industry, name)

        # 2. Financial statements + indicators + audit
        inc_rows = self._safe_query(
            "income", {"ts_code": ts_code, "start_date": start_compact, "end_date": end_compact}, warnings, missing_endpoints
        )
        bs_rows = self._safe_query(
            "balancesheet", {"ts_code": ts_code, "start_date": start_compact, "end_date": end_compact}, warnings, missing_endpoints
        )
        cf_rows = self._safe_query(
            "cashflow", {"ts_code": ts_code, "start_date": start_compact, "end_date": end_compact}, warnings, missing_endpoints
        )
        fi_rows = self._safe_query(
            "fina_indicator", {"ts_code": ts_code, "start_date": start_compact, "end_date": end_compact}, warnings, missing_endpoints
        )
        audit_rows = self._safe_query(
            "fina_audit", {"ts_code": ts_code, "start_date": start_compact, "end_date": end_compact}, warnings, missing_endpoints
        )

        inc_sel, inc_revs = _pick_pit_revision(inc_rows, cutoff, strict_next_day_pit=self.strict_next_day_pit)
        bs_sel, bs_revs = _pick_pit_revision(bs_rows, cutoff, strict_next_day_pit=self.strict_next_day_pit)
        cf_sel, _ = _pick_pit_revision(cf_rows, cutoff, strict_next_day_pit=self.strict_next_day_pit)
        fi_sel, _ = _pick_pit_revision(fi_rows, cutoff, strict_next_day_pit=self.strict_next_day_pit)

        audit_by_end: dict[str, dict[str, Any]] = {}
        for r in sorted(
            audit_rows,
            key=lambda x: (_fmt_ymd_iso(x.get("ann_date")), _fmt_ymd_iso(x.get("end_date"))),
        ):
            ann_iso = _fmt_ymd_iso(r.get("ann_date"))
            end_iso = _fmt_ymd_iso(r.get("end_date"))
            if not end_iso or not ann_iso:
                continue
            try:
                audit_known_at = next_trading_day_open(ann_iso) if self.strict_next_day_pit else ann_iso
            except ValueError:
                continue
            if not is_pit_available(audit_known_at, cutoff):
                continue
            audit_by_end[end_iso] = r

        all_ends = sorted(set(inc_sel) | set(bs_sel) | set(cf_sel))
        periods: list[dict[str, Any]] = []
        missing_by_period: dict[str, list[str]] = {}

        for end_iso in all_ends:
            inc = inc_sel.get(end_iso, {})
            bs = bs_sel.get(end_iso, {})
            cf = cf_sel.get(end_iso, {})
            fi = fi_sel.get(end_iso, {})
            aud = audit_by_end.get(end_iso, {})

            pub_dates = [
                d
                for d in (inc.get("_pub_iso"), bs.get("_pub_iso"), cf.get("_pub_iso"), fi.get("_pub_iso"))
                if d
            ]
            known_dates = [
                d
                for d in (inc.get("_known_at"), bs.get("_known_at"), cf.get("_known_at"), fi.get("_known_at"))
                if d
            ]
            pub_iso = max(pub_dates) if pub_dates else end_iso
            known_at = max(known_dates) if known_dates else pub_iso

            missing_fields: list[str] = []
            revenue = _extract_opt(inc, ("revenue", "total_revenue"), field_name="revenue", missing_fields=missing_fields)
            operating_profit = _extract_opt(inc, ("operate_profit",), field_name="operating_profit", missing_fields=missing_fields)
            net_profit_parent = _extract_opt(inc, ("n_income_attr_p",), field_name="net_profit_parent", missing_fields=missing_fields)
            deducted_np = _extract_opt(fi, ("profit_dedt",), field_name="deducted_net_profit", missing_fields=missing_fields)
            ocf = _extract_opt(cf, ("n_cashflow_act",), field_name="ocf", missing_fields=missing_fields)
            capex = abs(_extract_opt(cf, ("c_pay_acq_const_fiolta",), field_name="capex", missing_fields=missing_fields))

            da_parts = [
                parse_optional_float(cf.get(k))[0]
                for k in ("depr_fa_coga_dpba", "amort_intang_assets", "lt_amort_deferred_exp")
            ]
            if any(v is not None for v in da_parts):
                da = sum(v for v in da_parts if v is not None)
            else:
                missing_fields.append("da")
                da = 0.0

            monetary_funds = _extract_opt(bs, ("money_cap",), field_name="monetary_funds", missing_fields=missing_fields)
            cash_end = _extract_opt(cf, ("c_cash_equ_end_period",), field_name="cash_and_equivalents_end", missing_fields=missing_fields)
            interest_income = abs(_extract_opt(inc, ("int_inc", "fin_exp_int_inc"), field_name="interest_income", missing_fields=missing_fields))
            interest_expense = abs(_extract_opt(inc, ("int_exp", "fin_exp_int_exp"), field_name="interest_expense", missing_fields=missing_fields))
            st_debt = _extract_opt(bs, ("st_borr",), field_name="short_term_debt", missing_fields=missing_fields)
            noncur_1y = _extract_opt(bs, ("non_cur_liab_due_1y",), field_name="noncurrent_liab_1y", missing_fields=missing_fields)
            lt_debt = _extract_opt(bs, ("lt_borr",), field_name="long_term_debt", missing_fields=missing_fields)
            bonds = _extract_opt(bs, ("bond_payable",), field_name="bonds_payable", missing_fields=missing_fields)
            leases = _extract_opt(bs, ("lease_liab",), field_name="lease_liabilities", missing_fields=missing_fields)
            perpetual_bonds = _extract_opt(
                bs,
                ("oth_eqt_tools_p_shr", "oth_eqt_tools"),
                field_name="perpetual_bonds",
                missing_fields=missing_fields,
            )
            restricted_cash_gap: float | None = None
            restricted_cash_ratio: float | None = None
            if (
                "monetary_funds" not in missing_fields
                and "cash_and_equivalents_end" not in missing_fields
                and monetary_funds > 0
            ):
                restricted_cash_gap = round(max(0.0, monetary_funds - cash_end), 2)
                restricted_cash_ratio = round(restricted_cash_gap / monetary_funds, 6)
            ar = _extract_opt(bs, ("accounts_receiv",), field_name="accounts_receivable", missing_fields=missing_fields)
            contract_assets = _extract_opt(bs, ("contract_assets",), field_name="contract_assets", missing_fields=missing_fields)
            other_rec = _extract_opt(bs, ("oth_receiv",), field_name="other_receivables", missing_fields=missing_fields)
            prepay = _extract_opt(bs, ("prepayment",), field_name="prepayments", missing_fields=missing_fields)
            inventory = _extract_opt(bs, ("inventories",), field_name="inventory", missing_fields=missing_fields)
            goodwill = _extract_opt(bs, ("goodwill",), field_name="goodwill", missing_fields=missing_fields)
            total_assets = _extract_opt(bs, ("total_assets",), field_name="total_assets", missing_fields=missing_fields)
            total_liab = _extract_opt(bs, ("total_liab",), field_name="total_liabilities", missing_fields=missing_fields)
            parent_equity = _extract_opt(
                bs, ("total_hldr_eqy_exc_min_int", "total_hldr_eqy_inc_min_int"), field_name="parent_equity", missing_fields=missing_fields
            )
            fv_gain = _extract_opt(inc, ("fv_value_chg_gain",), field_name="fair_value_change_gain", missing_fields=missing_fields)
            nr_gain = _extract_opt(fi, ("extra_item",), field_name="non_recurring_gain", missing_fields=missing_fields)
            total_rd = _extract_opt(inc, ("rd_exp",), field_name="total_rd", missing_fields=missing_fields)
            cost_of_revenue = _extract_nullable_opt(
                inc, ("oper_cost", "total_cogs"), field_name="cost_of_revenue", missing_fields=missing_fields
            )
            gross_profit = (
                (revenue - cost_of_revenue)
                if ("revenue" not in missing_fields and cost_of_revenue is not None)
                else None
            )
            sell_exp_val = parse_optional_float(inc.get("sell_exp"))[0]
            admin_exp_val = parse_optional_float(inc.get("admin_exp"))[0]
            if sell_exp_val is not None or admin_exp_val is not None:
                sga_expense: float | None = (sell_exp_val or 0.0) + (admin_exp_val or 0.0)
            else:
                missing_fields.append("sga_expense")
                sga_expense = None
            contract_liabilities = _extract_opt(
                bs, ("contract_liab", "adv_receipts"), field_name="contract_liabilities", missing_fields=missing_fields
            )
            accounts_payable = _extract_opt(
                bs, ("acct_payable",), field_name="accounts_payable", missing_fields=missing_fields
            )
            notes_payable = _extract_opt(
                bs, ("notes_payable",), field_name="notes_payable", missing_fields=missing_fields
            )
            cip = _extract_opt(
                bs, ("cip", "cip_total"), field_name="cip", missing_fields=missing_fields
            )
            fixed_assets = _extract_opt(
                bs, ("fix_assets", "fix_assets_total"), field_name="fixed_assets", missing_fields=missing_fields
            )
            minority_equity = _extract_opt(
                bs, ("minority_int",), field_name="minority_equity", missing_fields=missing_fields
            )
            minority_profit = _extract_opt(
                inc, ("minority_gain",), field_name="minority_profit", missing_fields=missing_fields
            )
            credit_imp_inc = parse_optional_float(inc.get("credit_impa_loss"))[0]
            credit_imp_cf = parse_optional_float(cf.get("credit_impa_loss"))[0]
            if credit_imp_inc is not None:
                credit_impairment_loss = credit_imp_inc
            elif credit_imp_cf is not None:
                credit_impairment_loss = credit_imp_cf
            else:
                missing_fields.append("credit_impairment_loss")
                credit_impairment_loss = 0.0
            asset_impairment_loss = _extract_opt(
                inc, ("assets_impair_loss",), field_name="asset_impairment_loss", missing_fields=missing_fields
            )

            # Restatement diff if both update_flag=0 (original) and update_flag=1 (updated) exist
            restatement_np_diff = 0.0
            restatement_eq_diff = 0.0
            restatement_reason = ""
            if len(inc_revs.get(end_iso, [])) >= 2:
                orig_np, _ = parse_optional_float(inc_revs[end_iso][0].get("n_income_attr_p"))
                new_np, _ = parse_optional_float(inc_revs[end_iso][-1].get("n_income_attr_p"))
                if orig_np is not None and new_np is not None and abs(new_np - orig_np) > 1e-6:
                    restatement_np_diff = new_np - orig_np
                    restatement_reason = "tushare_update_flag_restatement"
            if len(bs_revs.get(end_iso, [])) >= 2:
                orig_eq, _ = parse_optional_float(bs_revs[end_iso][0].get("total_hldr_eqy_exc_min_int"))
                new_eq, _ = parse_optional_float(bs_revs[end_iso][-1].get("total_hldr_eqy_exc_min_int"))
                if orig_eq is not None and new_eq is not None and abs(new_eq - orig_eq) > 1e-6:
                    restatement_eq_diff = new_eq - orig_eq
                    restatement_reason = restatement_reason or "tushare_update_flag_restatement"

            rp_label = format_report_period(end_iso)
            missing_by_period[rp_label] = missing_fields
            periods.append(
                {
                    "report_period": rp_label,
                    "published_date": pub_iso,
                    "known_at": known_at,
                    "revenue": revenue,
                    "operating_profit": operating_profit,
                    "net_profit_parent": net_profit_parent,
                    "deducted_net_profit": deducted_np,
                    "ocf": ocf,
                    "capex": capex,
                    "da": da,
                    "monetary_funds": monetary_funds,
                    "cash_and_equivalents_end": cash_end,
                    "interest_income": interest_income,
                    "interest_expense": interest_expense,
                    "short_term_debt": st_debt,
                    "noncurrent_liab_1y": noncur_1y,
                    "long_term_debt": lt_debt,
                    "bonds_payable": bonds,
                    "lease_liabilities": leases,
                    "perpetual_bonds": perpetual_bonds,
                    "restricted_cash_gap": restricted_cash_gap,
                    "restricted_cash_ratio": restricted_cash_ratio,
                    "accounts_receivable": ar,
                    "contract_assets": contract_assets,
                    "other_receivables": other_rec,
                    "prepayments": prepay,
                    "inventory": inventory,
                    "goodwill": goodwill,
                    "total_assets": total_assets,
                    "total_liabilities": total_liab,
                    "parent_equity": parent_equity,
                    "capitalized_rd": 0.0,
                    "total_rd": total_rd,
                    "fair_value_change_gain": fv_gain,
                    "non_recurring_gain": nr_gain,
                    "period_type": _infer_period_type(end_iso),
                    "cost_of_revenue": cost_of_revenue,
                    "gross_profit": gross_profit,
                    "sga_expense": sga_expense,
                    "contract_liabilities": contract_liabilities,
                    "accounts_payable": accounts_payable,
                    "notes_payable": notes_payable,
                    "cip": cip,
                    "fixed_assets": fixed_assets,
                    "minority_equity": minority_equity,
                    "minority_profit": minority_profit,
                    "credit_impairment_loss": credit_impairment_loss,
                    "asset_impairment_loss": asset_impairment_loss,
                    "audit_opinion": normalize_audit_opinion(aud.get("audit_result")),
                    "restatement_net_profit_diff": restatement_np_diff,
                    "restatement_equity_diff": restatement_eq_diff,
                    "restatement_reason": restatement_reason,
                }
            )

        # 3. Market valuation snapshot (daily_basic)
        mkt_start = (as_of_d - timedelta(days=20)).strftime("%Y%m%d")
        daily_rows = self._safe_query(
            "daily_basic",
            {"ts_code": ts_code, "start_date": mkt_start, "end_date": end_compact},
            warnings,
            missing_endpoints,
            ttl_seconds=3600,
        )
        daily_rows = [
            r for r in daily_rows if (td := _fmt_ymd_iso(r.get("trade_date"))) and td <= cutoff
        ]
        daily_rows.sort(key=lambda r: _fmt_ymd_iso(r.get("trade_date")))
        market_data: dict[str, Any] | None = None
        if daily_rows:
            latest_mkt = daily_rows[-1]
            price_val, _ = parse_optional_float(latest_mkt.get("close"))
            total_share_wan, _ = parse_optional_float(latest_mkt.get("total_share"))
            total_mv_wan, _ = parse_optional_float(latest_mkt.get("total_mv"))
            circ_mv_wan, _ = parse_optional_float(latest_mkt.get("circ_mv"))
            pe_ttm, _ = parse_optional_float(latest_mkt.get("pe_ttm"))
            pb, _ = parse_optional_float(latest_mkt.get("pb"))
            ps_ttm, _ = parse_optional_float(latest_mkt.get("ps_ttm"))

            shares = (total_share_wan * 1e4) if total_share_wan is not None else 0.0
            mcap = (total_mv_wan * 1e4) if total_mv_wan is not None else 0.0
            float_mcap = (circ_mv_wan * 1e4) if circ_mv_wan is not None else 0.0
            market_data = {
                "as_of": _fmt_ymd_iso(latest_mkt.get("trade_date")) or cutoff,
                "price": price_val if price_val is not None and math.isfinite(price_val) else 0.0,
                "shares_outstanding": shares,
                "market_cap": mcap,
                "float_market_cap": float_mcap,
                "pe_ttm": pe_ttm,
                "pb": pb,
                "ps_ttm": ps_ttm,
                "risk_free_rate_10y": self.default_rf_10y,
                "sw_l3_industry": industry,
            }

        # 4. Trading microstructure & Governance snapshot (strictly PIT-filtered)
        cutoff_dt = require_iso_date(cutoff, field_name='as_of')
        cutoff_ymd = cutoff.replace("-", "")

        # 4a. Daily price/turnover (adv_20d, price_return_5d, price_drawdown_60d_pct)
        adv_20d = 0.0
        price_return_5d: float | None = None
        price_drawdown_60d_pct = 0.0
        daily_start_ymd = (cutoff_dt - timedelta(days=110)).strftime("%Y%m%d")
        daily_rows = self._safe_query(
            "daily",
            {"ts_code": ts_code, "start_date": daily_start_ymd, "end_date": cutoff_ymd},
            warnings,
            missing_endpoints,
        )
        daily_rows = [
            r for r in daily_rows
            if (td := _fmt_ymd_iso(r.get("trade_date"))) and td <= cutoff
        ]
        daily_rows.sort(key=lambda r: _fmt_ymd_iso(r.get("trade_date")))
        if daily_rows:
            # Tushare daily.amount is in thousands of CNY (千元)
            amts = []
            closes = []
            for r in daily_rows:
                a_val, _ = parse_optional_float(r.get("amount"))
                c_val, _ = parse_optional_float(r.get("close"))
                if a_val is not None and a_val > 0:
                    amts.append(a_val * 1000.0)
                if c_val is not None and c_val > 0:
                    closes.append(c_val)
            if amts:
                recent_amts = amts[-20:]
                adv_20d = round(sum(recent_amts) / len(recent_amts), 2)
            if len(closes) >= 6 and closes[-6] > 0:
                price_return_5d = round(closes[-1] / closes[-6] - 1.0, 4)
            if closes:
                hi_60 = max(closes[-60:])
                if hi_60 > 0:
                    price_drawdown_60d_pct = round(max(0.0, (1.0 - closes[-1] / hi_60) * 100.0), 2)
        if market_data is not None:
            market_data["adv_20d"] = adv_20d
            market_data["price_return_5d"] = price_return_5d

        # 4b. Equity pledge (pledge_stat)
        pledge_rows = self._safe_query(
            "pledge_stat", {"ts_code": ts_code}, warnings, missing_endpoints
        )
        pledge_rows = [
            r
            for r in pledge_rows
            if (
                (ann_d := _fmt_ymd_iso(r.get("ann_date")))
                and is_pit_available(ann_d, cutoff)
            )
            or (
                not _fmt_ymd_iso(r.get("ann_date"))
                and (end_d := _fmt_ymd_iso(r.get("end_date")))
                and is_pit_available(end_d, cutoff)
            )
        ]
        pledge_rows.sort(key=lambda r: (_fmt_ymd_iso(r.get("end_date")), _fmt_ymd_iso(r.get("ann_date"))))
        pledge_ratio = 0.0
        if pledge_rows:
            pr, _ = parse_optional_float(pledge_rows[-1].get("pledge_ratio"))
            if pr is not None:
                pledge_ratio = pr

        # 4c. Restricted share lockup unlocks (share_float, next 90d, PIT ann_date <= cutoff)
        lockup_unlock_30d_pct = 0.0
        lockup_unlock_90d_pct = 0.0
        lockup_unlock_adv_multiple = 0.0
        days_to_next_unlock: int | None = None
        lockup_data_verified = False
        pre_missing_len = len(missing_endpoints)
        sf_end_ymd = (cutoff_dt + timedelta(days=95)).strftime("%Y%m%d")
        sf_rows = self._safe_query(
            "share_float",
            {"ts_code": ts_code, "start_date": cutoff_ymd, "end_date": sf_end_ymd},
            warnings,
            missing_endpoints,
        )
        if "share_float" not in missing_endpoints[pre_missing_len:]:
            lockup_data_verified = True
            days_to_next_unlock = 999
            mcap_now = safe_float((market_data or {}).get("market_cap"), 0.0)
            for r in sf_rows:
                ann_d = _fmt_ymd_iso(r.get("ann_date"))
                if ann_d and ann_d > cutoff:
                    continue
                flt_d = _fmt_ymd_iso(r.get("float_date"))
                if not flt_d or flt_d < cutoff:
                    continue
                flt_dt = parse_iso_date(flt_d)
                if flt_dt is None:
                    continue
                delta_days = (flt_dt - cutoff_dt).days
                if delta_days > 90:
                    continue
                ratio_val, _ = parse_optional_float(r.get("float_ratio"))
                if ratio_val is not None and ratio_val > 0:
                    # Tushare share_float.float_ratio is in % (e.g. 5.2 means 5.2%) or decimal (<1);
                    # if float_share & shares_outstanding exist, derive exact pct directly
                    flt_sh, _ = parse_optional_float(r.get("float_share"))
                    tot_sh = safe_float((market_data or {}).get("shares_outstanding"), 0.0)
                    if flt_sh is not None and flt_sh > 0 and tot_sh > 0:
                        pct = (flt_sh / tot_sh) * 100.0
                    else:
                        pct = ratio_val * 100.0 if ratio_val <= 1.0 else ratio_val
                    lockup_unlock_90d_pct += pct
                    if delta_days <= 30:
                        lockup_unlock_30d_pct += pct
                    if delta_days < days_to_next_unlock:
                        days_to_next_unlock = delta_days
            lockup_unlock_30d_pct = round(lockup_unlock_30d_pct, 4)
            lockup_unlock_90d_pct = round(lockup_unlock_90d_pct, 4)
            if lockup_unlock_90d_pct > 0 and mcap_now > 0 and adv_20d > 0:
                lockup_unlock_adv_multiple = round((mcap_now * (lockup_unlock_90d_pct / 100.0)) / adv_20d, 4)

        # 4d. Major holder reductions (stk_holdertrade, trailing 180d, PIT ann_date <= cutoff)
        major_holder_reduction_pct = 0.0
        reduction_pressure_days: float | None = None
        holdertrade_data_verified = False
        pre_missing_len = len(missing_endpoints)
        ht_start_ymd = (cutoff_dt - timedelta(days=180)).strftime("%Y%m%d")
        ht_rows = self._safe_query(
            "stk_holdertrade",
            {"ts_code": ts_code, "start_date": ht_start_ymd, "end_date": cutoff_ymd},
            warnings,
            missing_endpoints,
        )
        if "stk_holdertrade" not in missing_endpoints[pre_missing_len:]:
            holdertrade_data_verified = True
            for r in ht_rows:
                ann_d = _fmt_ymd_iso(r.get("ann_date"))
                if ann_d and ann_d > cutoff:
                    continue
                if str(r.get("in_de") or "").strip().upper() != "DE":
                    continue
                chg_r, _ = parse_optional_float(r.get("change_ratio"))
                if chg_r is not None and chg_r > 0:
                    major_holder_reduction_pct += chg_r
            major_holder_reduction_pct = round(major_holder_reduction_pct, 4)
            mcap_now = safe_float((market_data or {}).get("market_cap"), 0.0)
            if major_holder_reduction_pct > 0 and mcap_now > 0 and adv_20d > 0:
                reduction_pressure_days = round((mcap_now * (major_holder_reduction_pct / 100.0)) / adv_20d, 2)
            else:
                reduction_pressure_days = 0.0

        # 4e. Top-10 shareholder structure & 4Q turnover (top10_holders, PIT ann_date <= cutoff)
        controller_stability_gap: float | None = None
        top10_holder_turnover_4q: float | None = None
        institutional_holder_ratio_change_4q: float | None = None
        t10_start_ymd = (cutoff_dt - timedelta(days=560)).strftime("%Y%m%d")
        t10_rows = self._safe_query(
            "top10_holders",
            {"ts_code": ts_code, "start_date": t10_start_ymd, "end_date": cutoff_ymd},
            warnings,
            missing_endpoints,
        )
        by_end: dict[str, list[dict[str, Any]]] = {}
        for r in t10_rows:
            ann_d = _fmt_ymd_iso(r.get("ann_date"))
            end_d = _fmt_ymd_iso(r.get("end_date"))
            if not end_d or end_d > cutoff:
                continue
            if ann_d and ann_d > cutoff:
                continue
            by_end.setdefault(end_d, []).append(r)
        if by_end:
            sorted_ends = sorted(by_end.keys())
            latest_end = sorted_ends[-1]
            # Deduplicate by holder_name within period, keep top 10 by hold_ratio
            def _clean_top10(rows_in: list[dict[str, Any]]) -> list[tuple[str, float, str]]:
                seen: dict[str, tuple[float, str]] = {}
                for row in rows_in:
                    hname = str(row.get("holder_name") or "").strip()
                    if not hname:
                        continue
                    hr, _ = parse_optional_float(row.get("hold_ratio"))
                    if hr is None:
                        continue
                    htype = str(row.get("holder_type") or "").strip()
                    if hname not in seen or hr > seen[hname][0]:
                        seen[hname] = (hr, htype)
                items = [(k, v[0], v[1]) for k, v in seen.items()]
                items.sort(key=lambda x: -x[1])
                return items[:10]

            lat_top = _clean_top10(by_end[latest_end])
            eff_stakes = _effective_control_stakes(lat_top)
            if len(eff_stakes) >= 2:
                controller_stability_gap = round(
                    max(0.0, (eff_stakes[0][1] - eff_stakes[1][1]) / 100.0), 4
                )
            elif len(eff_stakes) == 1:
                controller_stability_gap = round(max(0.0, eff_stakes[0][1] / 100.0), 4)

            # Find reference quarter ~4 quarters (~300-450 days) prior
            lat_dt = parse_iso_date(latest_end)
            ref_end = None
            if lat_dt is not None:
                for cand_end in reversed(sorted_ends[:-1]):
                    cand_dt = parse_iso_date(cand_end)
                    if cand_dt is None:
                        continue
                    gap_d = (lat_dt - cand_dt).days
                    if 270 <= gap_d <= 460:
                        ref_end = cand_end
                        break
            if ref_end is not None and lat_top:
                ref_top = _clean_top10(by_end[ref_end])
                if ref_top:
                    lat_names = {x[0] for x in lat_top}
                    ref_names = {x[0] for x in ref_top}
                    denom = max(len(lat_names), 1)
                    top10_holder_turnover_4q = round(len(lat_names - ref_names) / denom, 4)

                    def _is_inst(hname: str, htype: str) -> bool:
                        if htype and any(k in htype for k in ("自然人", "个人")):
                            return False
                        return len(hname) > 4

                    lat_inst = sum(x[1] for x in lat_top if _is_inst(x[0], x[2])) / 100.0
                    ref_inst = sum(x[1] for x in ref_top if _is_inst(x[0], x[2])) / 100.0
                    institutional_holder_ratio_change_4q = round(lat_inst - ref_inst, 4)

        auditor_changed = False
        fy_auditors = [
            (end_iso, str(audit_by_end[end_iso].get("audit_agency") or "").strip())
            for end_iso in sorted(audit_by_end)
            if end_iso.endswith("12-31") and str(audit_by_end[end_iso].get("audit_agency") or "").strip()
        ]
        if len(fy_auditors) >= 2 and fy_auditors[-1][1] != fy_auditors[-2][1]:
            auditor_changed = True

        governance: dict[str, Any] = {
            "pledge_ratio_pct": pledge_ratio,
            "lockup_unlock_30d_pct": lockup_unlock_30d_pct,
            "lockup_unlock_90d_pct": lockup_unlock_90d_pct,
            "lockup_unlock_adv_multiple": lockup_unlock_adv_multiple,
            "days_to_next_unlock": days_to_next_unlock,
            "lockup_data_verified": lockup_data_verified,
            "major_holder_reduction_pct": major_holder_reduction_pct,
            "reduction_pressure_days": reduction_pressure_days,
            "holdertrade_data_verified": holdertrade_data_verified,
            "controller_stability_gap": controller_stability_gap,
            "top10_holder_turnover_4q": top10_holder_turnover_4q,
            "institutional_holder_ratio_change_4q": institutional_holder_ratio_change_4q,
            "price_drawdown_60d_pct": price_drawdown_60d_pct,
            "auditor_changed_recently": auditor_changed,
            "is_st": _is_st_name(name),
            "inquiry_letters": [],
            "regulatory_measures": [],
            "inquiry_data_verified": False,
        }

        return {
            "instrument_id": f"CN:{code}",
            "symbol": ts_code,
            "code": code,
            "name": name,
            "market": "CN",
            "as_of": cutoff,
            "industry": industry,
            "archetype": archetype,
            "provider": "tushare",
            "periods": periods,
            "market_data": market_data,
            "governance": governance,
            "data_sources": ["tushare:pro_api"],
            "provenance": {
                "provider": "tushare",
                "as_of": cutoff,
                "pit_enforced": True,
                "strict_next_day_pit": self.strict_next_day_pit,
                "missing_endpoints": missing_endpoints,
                "missing_fields_by_period": missing_by_period,
                "unverified_governance_fields": ["inquiry_letters", "regulatory_measures"],
                "warnings": warnings,
            },
        }


__all__ = [
    "TUSHARE_API_URL",
    "TushareAPIError",
    "TushareProvider",
]
