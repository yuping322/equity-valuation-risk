"""Investigation dossier generator translating quantitative anomalies into agent tasks."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import period_sort_key

from equity_valuation_risk.common.numerics import strip_exchange_suffix

import math
from typing import Any
from urllib.parse import urlparse

from equity_valuation_risk.core.ledger import is_pit_available

_BENIGN_RESTATEMENT_REASONS: tuple[str, ...] = (
    "common_control_merger",
    "accounting_standard_change",
    "同一控制",
    "准则变更",
    "会计政策变更",
)

DOSSIER_SCHEMA_VERSION = "investigation_dossier/1.0"

RESTRICTED_CASH_GAP_RATIO_THRESHOLD = 0.20
PLEDGE_RATIO_THRESHOLD_PCT = 40.0
PLEDGE_NEAR_LIQUIDATION_THRESHOLD_PCT = 15.0
GOODWILL_TO_PARENT_EQUITY_THRESHOLD = 0.35


def _get_field(obj: Any, *keys: str, default: Any = None) -> Any:
    """Safely read the first matching key or attribute from a dict or object."""
    if obj is None:
        return default
    for key in keys:
        if isinstance(obj, dict):
            if key in obj and obj[key] is not None:
                return obj[key]
        else:
            val = getattr(obj, key, None)
            if val is not None:
                return val
    return default


def _as_float(value: Any) -> float | None:
    """Convert value to a finite float, returning None otherwise."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _is_valid_http_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return False
    parsed = urlparse(cleaned)
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _dedupe_urls(urls: list[Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in urls:
        if _is_valid_http_url(raw):
            cleaned = raw.strip()
            if cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def _extract_item_urls(items: list[Any]) -> list[str]:
    """Extract candidate URLs from announcement/letter dicts or objects (linkUrl / url)."""
    urls: list[Any] = []
    for item in items:
        if isinstance(item, str):
            urls.append(item)
            continue
        for key in ("linkUrl", "link_url", "url", "source_url", "announcement_url", "pdf_url"):
            val = _get_field(item, key)
            if val:
                urls.append(val)
    return _dedupe_urls(urls)


def _filter_pit_items(items: list[Any], as_of: str) -> list[Any]:
    if not as_of:
        return items
    kept: list[Any] = []
    for item in items:
        if isinstance(item, dict):
            dt = (
                item.get("known_at")
                or item.get("published_at")
                or item.get("date")
                or item.get("announcement_date")
                or item.get("announcementDate")
                or item.get("NOTICE_DATE")
            )
            if dt and not is_pit_available(str(dt), as_of):
                continue
        kept.append(item)
    return kept


def _is_financial_archetype(ledger: Any, verdict: Any) -> bool:
    raw = _get_field(ledger, "archetype") or _get_field(verdict, "archetype") or ""
    val = getattr(raw, "value", raw)
    return str(val).strip().upper() == "FINANCIAL"


def _is_benign_restatement(reason: Any) -> bool:
    if not reason:
        return False
    lower = str(reason).strip().lower()
    return any(tok in lower for tok in _BENIGN_RESTATEMENT_REASONS)


def _select_pit_latest_period(ledger: Any, seq: list[Any], as_of: str) -> Any | None:
    pit_fn = getattr(ledger, "pit_periods", None)
    if callable(pit_fn) and as_of:
        eligible = pit_fn(as_of)
        return eligible[-1] if eligible else None
    if not as_of:
        return seq[-1] if seq else None
    eligible = []
    for item in seq:
        known_at = _get_field(item, "known_at", "published_date")
        if known_at and not is_pit_available(str(known_at), as_of):
            continue
        eligible.append(item)
    if not eligible:
        return None
    eligible.sort(key=lambda p: period_sort_key(_get_field(p, "report_period", default="")))
    return eligible[-1]


def _collect_search_containers(ledger: Any, verdict: Any, as_of: str = "") -> list[Any]:
    """Build an ordered list of containers to search for financial and governance fields."""
    containers: list[Any] = []
    if ledger is not None:
        containers.append(ledger)
        for attr in (
            "latest_financials",
            "latest_period",
            "financials",
            "balance_sheet",
            "cash_flow",
            "income_statement",
            "metrics",
            "governance",
            "pledge",
            "restatement",
            "restatements",
        ):
            sub = _get_field(ledger, attr)
            if sub is not None:
                containers.append(sub)
        for list_attr in ("periods", "statements", "financial_periods"):
            seq = _get_field(ledger, list_attr)
            if isinstance(seq, list) and seq:
                latest = _select_pit_latest_period(ledger, seq, as_of)
                if latest is not None:
                    containers.append(latest)
                    for nested in ("balance_sheet", "cash_flow", "income_statement", "metrics"):
                        sub = _get_field(latest, nested)
                        if sub is not None:
                            containers.append(sub)
    if verdict is not None:
        containers.append(verdict)
        for attr in ("metrics", "forensics", "summary"):
            sub = _get_field(verdict, attr)
            if sub is not None:
                containers.append(sub)
    return containers


def _lookup_float(containers: list[Any], *names: str) -> float | None:
    for container in containers:
        val = _get_field(container, *names)
        num = _as_float(val)
        if num is not None:
            return num
    return None


def _lookup_value(containers: list[Any], *names: str) -> Any:
    for container in containers:
        val = _get_field(container, *names)
        if val is not None:
            return val
    return None


def _default_disclosure_urls(symbol: str, ledger: Any) -> list[str]:
    """Return any filing URLs attached to the ledger or a fallback CNINFO search URL."""
    urls: list[Any] = []
    for key in ("filing_urls", "report_urls", "announcement_urls", "candidate_urls"):
        val = _get_field(ledger, key)
        if isinstance(val, list):
            urls.extend(val)
        elif isinstance(val, str):
            urls.append(val)
    for key in ("annual_report_url", "latest_filing_url", "disclosure_url"):
        val = _get_field(ledger, key)
        if val:
            urls.append(val)
    deduped = _dedupe_urls(urls)
    if deduped:
        return deduped
    code = strip_exchange_suffix(symbol) if symbol else ""
    if code:
        return [f"https://www.cninfo.com.cn/new/fulltextSearch?notautosubmit=&keyWord={code}"]
    return []


def generate_investigation_dossier(ledger: Any, verdict: Any) -> dict[str, Any]:
    """Detect quantitative anomalies and build a targeted investigation dossier.

    Args:
        ledger: Financial and governance ledger (dataclass, object, or dict).
        verdict: Quantitative evaluation verdict (dataclass, object, or dict).

    Returns:
        A plain dictionary conforming to ``investigation_dossier/1.0`` containing
        ``quantitative_triggers`` with targeted agent tasks and ``candidate_urls``.
    """
    governance = _get_field(ledger, "governance")

    instrument_id = str(
        _get_field(ledger, "instrument_id", "id", "symbol", "code")
        or _get_field(verdict, "instrument_id", "symbol")
        or ""
    )
    symbol = str(
        _get_field(ledger, "symbol", "ticker", "code", "instrument_id")
        or _get_field(verdict, "symbol", "instrument_id")
        or instrument_id
    )
    as_of = str(
        _get_field(verdict, "decision_at", "as_of", "as_of_date")
        or _get_field(ledger, "as_of", "decision_at", "as_of_date", "report_date")
        or ""
    )
    containers = _collect_search_containers(ledger, verdict, as_of=as_of)
    is_financial = _is_financial_archetype(ledger, verdict)

    fallback_urls = _default_disclosure_urls(symbol or instrument_id, ledger)
    triggers: list[dict[str, Any]] = []

    # 1. RESTRICTED_CASH_SPIKE
    monetary_funds = _lookup_float(containers, "monetary_funds", "cash_and_bank_balances")
    cash_equiv_end = _lookup_float(
        containers, "cash_and_equivalents_end", "cash_and_cash_equivalents_end"
    )
    if not is_financial and monetary_funds is not None and cash_equiv_end is not None and monetary_funds > 0:
        cash_gap = monetary_funds - cash_equiv_end
        gap_ratio = cash_gap / monetary_funds
        if cash_gap > 0 and gap_ratio >= RESTRICTED_CASH_GAP_RATIO_THRESHOLD:
            severity = "CRITICAL" if gap_ratio >= 0.40 else "HIGH"
            triggers.append(
                {
                    "trigger_code": "RESTRICTED_CASH_SPIKE",
                    "severity": severity,
                    "summary": (
                        f"Gap of {cash_gap:,.2f} CNY ({gap_ratio * 100:.1f}% of monetary funds) "
                        "between monetary_funds and cash_and_equivalents_end."
                    ),
                    "metrics": {
                        "monetary_funds": monetary_funds,
                        "cash_and_equivalents_end": cash_equiv_end,
                        "unexplained_cash_gap_cny": round(cash_gap, 2),
                        "gap_ratio_pct": round(gap_ratio * 100.0, 2),
                    },
                    "agent_task": (
                        "Inspect the Monetary Funds and Restricted Assets footnotes in the latest "
                        "periodic filing to verify pledged deposits, frozen accounts, or finance-company "
                        "deposits, and submit an AccountingFootnoteFact (fact_type='restricted_cash')."
                    ),
                    "candidate_urls": list(fallback_urls),
                }
            )

    # 2. EXCHANGE_INQUIRY_LETTER
    inquiry_letters = (
        _get_field(governance, "inquiry_letters")
        or _get_field(ledger, "inquiry_letters")
        or []
    )
    if isinstance(inquiry_letters, list):
        inquiry_letters = _filter_pit_items(inquiry_letters, as_of)
    if isinstance(inquiry_letters, list) and len(inquiry_letters) > 0:
        letter_urls = _extract_item_urls(inquiry_letters)
        candidate_urls = letter_urls or list(fallback_urls)
        letter_summaries = [
            {
                "title": _get_field(
                    item, "title", "linkText", "displayTypeText", "subject", "name", default=""
                ),
                "date": _get_field(item, "date", "published_at", "announcement_date", default=""),
                "url": _get_field(item, "linkUrl", "link_url", "url", default=""),
            }
            for item in inquiry_letters
            if not isinstance(item, str)
        ]
        triggers.append(
            {
                "trigger_code": "EXCHANGE_INQUIRY_LETTER",
                "severity": "HIGH",
                "summary": f"Detected {len(inquiry_letters)} exchange inquiry letter(s) requiring review.",
                "metrics": {
                    "inquiry_letter_count": len(inquiry_letters),
                    "letters": letter_summaries,
                },
                "agent_task": (
                    "Read the exchange inquiry letter(s) and company response(s) from candidate_urls, "
                    "identify unresolved accounting or governance concerns, and submit EventFact entries "
                    "(event_type='exchange_inquiry')."
                ),
                "candidate_urls": candidate_urls,
            }
        )

    # 3. REGULATORY_MEASURE
    regulatory_measures = (
        _get_field(governance, "regulatory_measures")
        or _get_field(ledger, "regulatory_measures")
        or []
    )
    if isinstance(regulatory_measures, list):
        regulatory_measures = _filter_pit_items(regulatory_measures, as_of)
    if isinstance(regulatory_measures, list) and len(regulatory_measures) > 0:
        measure_urls = _extract_item_urls(regulatory_measures)
        candidate_urls = measure_urls or list(fallback_urls)
        measure_summaries = [
            {
                "title": _get_field(
                    item, "title", "linkText", "displayTypeText", "measure_type", "name", default=""
                ),
                "date": _get_field(item, "date", "published_at", "announcement_date", default=""),
                "url": _get_field(item, "linkUrl", "link_url", "url", default=""),
            }
            for item in regulatory_measures
            if not isinstance(item, str)
        ]
        triggers.append(
            {
                "trigger_code": "REGULATORY_MEASURE",
                "severity": "CRITICAL",
                "summary": f"Detected {len(regulatory_measures)} regulatory measure(s) or enforcement action(s).",
                "metrics": {
                    "regulatory_measure_count": len(regulatory_measures),
                    "measures": measure_summaries,
                },
                "agent_task": (
                    "Review CSRC or exchange regulatory measures, warning letters, or administrative "
                    "penalties from candidate_urls and submit EventFact entries (event_type='regulatory_measure')."
                ),
                "candidate_urls": candidate_urls,
            }
        )

    # 4. NEGATIVE_RESTATEMENT
    restatement_equity_diff = _lookup_float(containers, "restatement_equity_diff")
    restatement_net_profit_diff = _lookup_float(containers, "restatement_net_profit_diff")
    restatement_reason = _lookup_value(containers, "restatement_reason")
    if not _is_benign_restatement(restatement_reason) and (
        (restatement_equity_diff is not None and restatement_equity_diff < 0)
        or (restatement_net_profit_diff is not None and restatement_net_profit_diff < 0)
    ):
        restatement_urls = _dedupe_urls(
            [
                _lookup_value(containers, "restatement_url", "restatement_linkUrl"),
                *fallback_urls,
            ]
        )
        triggers.append(
            {
                "trigger_code": "NEGATIVE_RESTATEMENT",
                "severity": "CRITICAL",
                "summary": (
                    "Negative prior-period restatement detected "
                    f"(equity_diff={restatement_equity_diff}, net_profit_diff={restatement_net_profit_diff})."
                ),
                "metrics": {
                    "restatement_equity_diff": restatement_equity_diff,
                    "restatement_net_profit_diff": restatement_net_profit_diff,
                },
                "agent_task": (
                    "Retrieve the prior-period accounting error correction / restatement disclosure, "
                    "determine root cause (revenue recognition, inventory, or fraud), and submit "
                    "AccountingFootnoteFact and EventFact entries."
                ),
                "candidate_urls": restatement_urls,
            }
        )

    # 5. AUDITOR_CHANGE
    auditor_changed = bool(
        _get_field(governance, "auditor_changed_recently")
        or _get_field(ledger, "auditor_changed_recently")
    )
    if auditor_changed:
        auditor_urls = _dedupe_urls(
            [
                _get_field(governance, "auditor_change_url", "auditor_change_linkUrl"),
                _get_field(ledger, "auditor_change_url", "auditor_change_linkUrl"),
                *fallback_urls,
            ]
        )
        triggers.append(
            {
                "trigger_code": "AUDITOR_CHANGE",
                "severity": "HIGH",
                "summary": "Recent external auditor change flagged in governance records.",
                "metrics": {
                    "auditor_changed_recently": True,
                    "previous_auditor": _get_field(governance, "previous_auditor", default=None),
                    "current_auditor": _get_field(governance, "current_auditor", default=None),
                },
                "agent_task": (
                    "Inspect the auditor change announcement to check for late-season resignation, "
                    "disagreements over accounting policies, or downgrade to a smaller audit firm, "
                    "and submit an EventFact (event_type='auditor_change')."
                ),
                "candidate_urls": auditor_urls,
            }
        )

    # 6. PLEDGE_LIQUIDATION_RISK
    pledge_ratio_pct = _lookup_float(containers, "pledge_ratio_pct", "equity_pledge_ratio_pct")
    pledge_near_liq_pct = _lookup_float(containers, "pledge_near_liquidation_pct")
    if (pledge_ratio_pct is not None and pledge_ratio_pct >= PLEDGE_RATIO_THRESHOLD_PCT) or (
        pledge_near_liq_pct is not None
        and pledge_near_liq_pct >= PLEDGE_NEAR_LIQUIDATION_THRESHOLD_PCT
    ):
        pledge_urls = _dedupe_urls(
            [
                _lookup_value(containers, "pledge_url", "pledge_linkUrl"),
                *fallback_urls,
            ]
        )
        severity = (
            "CRITICAL"
            if (pledge_near_liq_pct is not None and pledge_near_liq_pct >= PLEDGE_NEAR_LIQUIDATION_THRESHOLD_PCT)
            or (pledge_ratio_pct is not None and pledge_ratio_pct >= 60.0)
            else "HIGH"
        )
        triggers.append(
            {
                "trigger_code": "PLEDGE_LIQUIDATION_RISK",
                "severity": severity,
                "summary": (
                    "Elevated controlling-shareholder share pledge / forced-liquidation risk "
                    f"(pledge_ratio_pct={pledge_ratio_pct}, pledge_near_liquidation_pct={pledge_near_liq_pct})."
                ),
                "metrics": {
                    "pledge_ratio_pct": pledge_ratio_pct,
                    "pledge_near_liquidation_pct": pledge_near_liq_pct,
                },
                "agent_task": (
                    "Verify controlling-shareholder share pledge announcements, margin-call warning "
                    "lines, and judicial freeze or auction notices, and submit an EventFact "
                    "(event_type='pledge_liquidation_risk')."
                ),
                "candidate_urls": pledge_urls,
            }
        )

    # 7. HIGH_GOODWILL_OVERHANG
    goodwill = _lookup_float(containers, "goodwill")
    parent_equity = _lookup_float(
        containers, "parent_equity", "total_parent_equity", "equity_parent", "shareholders_equity"
    )
    if goodwill is not None and parent_equity is not None and parent_equity > 0:
        gw_ratio = goodwill / parent_equity
        if gw_ratio >= GOODWILL_TO_PARENT_EQUITY_THRESHOLD:
            severity = "CRITICAL" if gw_ratio >= 0.50 else "HIGH"
            triggers.append(
                {
                    "trigger_code": "HIGH_GOODWILL_OVERHANG",
                    "severity": severity,
                    "summary": (
                        f"Goodwill ({goodwill:,.2f}) equals {gw_ratio * 100:.1f}% of parent equity "
                        f"({parent_equity:,.2f}), exceeding the {GOODWILL_TO_PARENT_EQUITY_THRESHOLD * 100:.0f}% threshold."
                    ),
                    "metrics": {
                        "goodwill": goodwill,
                        "parent_equity": parent_equity,
                        "goodwill_to_parent_equity_ratio": round(gw_ratio, 4),
                    },
                    "agent_task": (
                        "Inspect goodwill impairment test footnotes and acquired-subsidiary performance "
                        "commitments in the annual report to assess impairment risk, and submit "
                        "AccountingFootnoteFact (fact_type='goodwill_impairment_exposure')."
                    ),
                    "candidate_urls": list(fallback_urls),
                }
            )

    return {
        "schema_version": DOSSIER_SCHEMA_VERSION,
        "instrument_id": instrument_id,
        "symbol": symbol,
        "as_of": as_of,
        "quantitative_triggers": triggers,
    }
