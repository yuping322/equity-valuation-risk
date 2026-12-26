"""P2.4 Structured Variant Perception & 18-Month Catalyst Clock.

Enforces disciplined differentiation from market consensus (priced-in assumptions
vs. variant view) and gates BUY recommendations on at least one verifiable,
actionable catalyst within an 18-month window to mitigate value-trap risk.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
import math
from datetime import date
from pathlib import Path
from typing import Any

from equity_valuation_risk.deep_research.case import record_module_status
from equity_valuation_risk.common.numerics import atomic_write_json

VARIANT_PERCEPTION_SCHEMA_VERSION = "variant_perception/1.0"
_AVG_DAYS_PER_MONTH = 30.4375
_NEGATIVE_DIRECTIONS = frozenset({"negative", "bearish", "downside"})


def _parse_iso_date(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _is_non_empty_section(section: Any) -> bool:
    """Return True if a priced_in_assumptions or variant_view payload contains substantive content."""
    if isinstance(section, str):
        return bool(section.strip())
    if isinstance(section, list):
        return any(_is_non_empty_section(item) for item in section)
    if isinstance(section, dict):
        for key, value in section.items():
            if key in {"schema_version", "notes", "confidence"}:
                continue
            if value is None:
                continue
            if isinstance(value, bool):
                return True
            if isinstance(value, (int, float)) and math.isfinite(float(value)):
                return True
            if isinstance(value, str) and value.strip():
                return True
            if isinstance(value, (list, dict)) and _is_non_empty_section(value):
                return True
        return False
    return False


def _resolve_catalyst_months(catalyst: dict[str, Any], as_of: date | None) -> float | None:
    """Resolve the catalyst horizon in months from numeric fields or expected_date."""
    for field_name in ("expected_months", "horizon_months", "window_months"):
        raw_val = catalyst.get(field_name)
        if not isinstance(raw_val, bool) and isinstance(raw_val, (int, float)):
            fval = float(raw_val)
            if math.isfinite(fval):
                return fval

    expected_dt = _parse_iso_date(catalyst.get("expected_date"))
    if expected_dt is not None and as_of is not None:
        return round((expected_dt - as_of).days / _AVG_DAYS_PER_MONTH, 2)
    return None


def _is_catalyst_verifiable(catalyst: dict[str, Any]) -> bool:
    """Check whether a catalyst is objectively verifiable."""
    explicit_flag = catalyst.get("verifiable")
    if explicit_flag is False:
        return False

    event_text = (
        catalyst.get("event")
        or catalyst.get("title")
        or catalyst.get("description")
        or ""
    )
    if not isinstance(event_text, str) or not event_text.strip():
        return False

    has_verification_hook = any(
        isinstance(catalyst.get(field), str) and bool(str(catalyst.get(field)).strip())
        for field in (
            "verification_metric",
            "observable_signal",
            "verification_criteria",
            "source_ref",
            "source_url",
        )
    )
    if explicit_flag is True:
        return True
    return has_verification_hook


def build_variant_perception(
    *,
    ticker: str,
    company_name: str = "",
    as_of_date: str | None = None,
    priced_in_assumptions: dict[str, Any] | list[dict[str, Any]] | None = None,
    variant_view: dict[str, Any] | None = None,
    catalysts: list[dict[str, Any]] | None = None,
    case_dir: str | Path | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Construct a structured Variant Perception document and optionally persist it to ``case_dir``."""
    eff_as_of = as_of_date or shanghai_today_iso()
    clean_ticker = str(ticker).strip()
    clean_name = str(company_name or clean_ticker).strip()

    eff_priced_in: dict[str, Any] | list[dict[str, Any]] = (
        priced_in_assumptions
        if priced_in_assumptions is not None
        else {
            "implied_revenue_cagr_pct": None,
            "implied_terminal_margin_pct": None,
            "implied_roic_pct": None,
            "consensus_narrative": "",
            "key_assumptions": [],
        }
    )
    eff_variant: dict[str, Any] = (
        variant_view
        if variant_view is not None
        else {
            "core_thesis": "",
            "why_market_is_wrong": "",
            "key_disagreements": [],
            "expected_re_rating_drivers": [],
            "confidence": 0.5,
        }
    )

    normalized_catalysts: list[dict[str, Any]] = []
    for idx, raw_cat in enumerate(catalysts or []):
        if not isinstance(raw_cat, dict):
            continue
        cat = dict(raw_cat)
        cat.setdefault("id", f"CAT-{idx + 1:02d}")
        cat.setdefault("impact_direction", "positive")
        normalized_catalysts.append(cat)

    doc: dict[str, Any] = {
        "schema_version": VARIANT_PERCEPTION_SCHEMA_VERSION,
        "subject": {
            "ticker": clean_ticker,
            "name": clean_name,
            "as_of_date": eff_as_of,
        },
        "as_of_date": eff_as_of,
        "priced_in_assumptions": eff_priced_in,
        "variant_view": eff_variant,
        "catalysts": normalized_catalysts,
    }

    if case_dir is not None:
        case_root = Path(case_dir).expanduser()
        integrated_dir = case_root / "integrated"
        integrated_dir.mkdir(parents=True, exist_ok=True)
        vp_path = integrated_dir / "variant_perception.json"
        if overwrite or not vp_path.exists():
            atomic_write_json(vp_path, doc)
        evaluation = evaluate_catalyst_clock(doc)
        record_module_status(
            case_root,
            "variant_perception",
            status="evaluated",
            artifacts={"variant_perception": str(vp_path)},
            summary={
                "ticker": clean_ticker,
                "as_of_date": eff_as_of,
                "has_actionable_catalyst_18m": evaluation["has_actionable_catalyst_18m"],
                "buy_allowed_by_catalyst": evaluation["buy_allowed_by_catalyst"],
            },
        )

    return doc


def evaluate_catalyst_clock(
    vp_doc: dict[str, Any],
    *,
    max_window_months: int = 18,
) -> dict[str, Any]:
    """Evaluate variant perception completeness and the 18-month verifiable catalyst clock.

    Requires:
    1. Non-empty ``priced_in_assumptions``
    2. Non-empty ``variant_view``
    3. At least 1 verifiable, positive-direction catalyst within ``max_window_months`` (default 18).
    """
    if max_window_months <= 0:
        raise ValueError(f"max_window_months must be positive, got {max_window_months}.")

    issues: list[dict[str, Any]] = []
    if not isinstance(vp_doc, dict):
        return {
            "max_window_months": max_window_months,
            "has_priced_in_assumptions": False,
            "has_variant_view": False,
            "has_actionable_catalyst_18m": False,
            "buy_allowed_by_catalyst": False,
            "value_trap_warning": True,
            "recommended_cap_rating": "WATCH",
            "actionable_catalysts": [],
            "out_of_window_catalysts": [],
            "unverifiable_catalysts": [],
            "issues": [{"code": "invalid_document", "message": "vp_doc must be a JSON object."}],
        }

    has_priced_in = _is_non_empty_section(vp_doc.get("priced_in_assumptions"))
    if not has_priced_in:
        issues.append(
            {
                "code": "missing_priced_in_assumptions",
                "message": "priced_in_assumptions is missing or empty.",
            }
        )

    has_variant_view = _is_non_empty_section(vp_doc.get("variant_view"))
    if not has_variant_view:
        issues.append(
            {
                "code": "missing_variant_view",
                "message": "variant_view is missing or empty.",
            }
        )

    raw_subject = vp_doc.get("subject")
    subject: dict[str, Any] = raw_subject if isinstance(raw_subject, dict) else {}
    as_of_dt = _parse_iso_date(vp_doc.get("as_of_date") or subject.get("as_of_date"))

    raw_catalysts = vp_doc.get("catalysts")
    catalysts = raw_catalysts if isinstance(raw_catalysts, list) else []

    actionable_catalysts: list[dict[str, Any]] = []
    out_of_window_catalysts: list[dict[str, Any]] = []
    unverifiable_catalysts: list[dict[str, Any]] = []

    for idx, cat in enumerate(catalysts):
        if not isinstance(cat, dict):
            issues.append(
                {
                    "code": "invalid_catalyst_entry",
                    "message": f"catalysts[{idx}] must be an object.",
                }
            )
            continue

        cid = str(cat.get("id") or f"CAT-{idx + 1:02d}").strip()
        direction = str(cat.get("impact_direction") or "positive").strip().lower()
        months_until = _resolve_catalyst_months(cat, as_of_dt)
        verifiable = _is_catalyst_verifiable(cat)

        summary_entry = {
            "id": cid,
            "event": cat.get("event") or cat.get("title") or cat.get("description") or "",
            "months_until": months_until,
            "impact_direction": direction,
            "verifiable": verifiable,
        }

        if not verifiable:
            unverifiable_catalysts.append(summary_entry)
            issues.append(
                {
                    "code": "unverifiable_catalyst",
                    "catalyst_id": cid,
                    "message": f"Catalyst '{cid}' lacks verifiable criteria or is marked unverifiable.",
                }
            )
            continue

        if direction in _NEGATIVE_DIRECTIONS:
            issues.append(
                {
                    "code": "non_positive_catalyst",
                    "catalyst_id": cid,
                    "message": f"Catalyst '{cid}' has direction '{direction}' and cannot unlock BUY.",
                }
            )
            continue

        if months_until is None:
            out_of_window_catalysts.append(summary_entry)
            issues.append(
                {
                    "code": "missing_catalyst_timeline",
                    "catalyst_id": cid,
                    "message": f"Catalyst '{cid}' is missing expected_months or valid expected_date.",
                }
            )
            continue

        if months_until < 0 or months_until > max_window_months:
            out_of_window_catalysts.append(summary_entry)
            issues.append(
                {
                    "code": "catalyst_outside_window",
                    "catalyst_id": cid,
                    "months_until": months_until,
                    "message": (
                        f"Catalyst '{cid}' timeline ({months_until} months) is outside the "
                        f"0-{max_window_months} month actionable window."
                    ),
                }
            )
            continue

        actionable_catalysts.append(summary_entry)

    has_actionable_catalyst_18m = len(actionable_catalysts) >= 1
    if not has_actionable_catalyst_18m:
        issues.append(
            {
                "code": "no_actionable_catalyst_within_window",
                "message": (
                    f"No verifiable positive catalyst found within {max_window_months} months; "
                    "BUY is blocked to avoid value-trap exposure."
                ),
            }
        )

    buy_allowed_by_catalyst = bool(has_priced_in and has_variant_view and has_actionable_catalyst_18m)
    recommended_cap_rating = "BUY" if buy_allowed_by_catalyst else "WATCH"

    return {
        "max_window_months": max_window_months,
        "has_priced_in_assumptions": has_priced_in,
        "has_variant_view": has_variant_view,
        "has_actionable_catalyst_18m": has_actionable_catalyst_18m,
        "buy_allowed_by_catalyst": buy_allowed_by_catalyst,
        "value_trap_warning": not has_actionable_catalyst_18m,
        "recommended_cap_rating": recommended_cap_rating,
        "actionable_catalysts": actionable_catalysts,
        "out_of_window_catalysts": out_of_window_catalysts,
        "unverifiable_catalysts": unverifiable_catalysts,
        "issues": issues,
    }
