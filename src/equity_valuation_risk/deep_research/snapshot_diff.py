"""Recurring-run cross-sectional snapshot diff engine (v3.1.8).

Compares two periodic deep-research run summaries to surface actionable deltas:
1. Newly entered PASS / WATCH candidates
2. Deteriorations into REDUCE / VETO
3. High-quality watchlist names whose upside just crossed the trigger threshold
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Sequence


def _norm_key(rec: Mapping[str, Any]) -> str:
    mkt = str(rec.get("market") or "").strip().upper()
    sym = str(rec.get("symbol") or rec.get("ticker") or "").strip().upper()
    return f"{mkt}:{sym}" if mkt else sym


def _ks(rec: Mapping[str, Any]) -> str:
    return str(rec.get("effective_kill_switch") or rec.get("kill_switch") or "PASS").strip().upper()


def _upside(rec: Mapping[str, Any]) -> float | None:
    val = rec.get("upside_pct")
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return float(val)
    return None


def compute_snapshot_diff(
    prev_records: Sequence[Mapping[str, Any]],
    curr_records: Sequence[Mapping[str, Any]],
    *,
    upside_trigger_pct: float = 20.0,
) -> Dict[str, Any]:
    """Compute actionable changes between a prior and current deep-research snapshot."""
    prev_map = {_norm_key(r): r for r in prev_records if _norm_key(r)}
    curr_map = {_norm_key(r): r for r in curr_records if _norm_key(r)}

    newly_entered_pass_watch: List[Dict[str, Any]] = []
    deteriorated_to_reduce_veto: List[Dict[str, Any]] = []
    new_upside_triggers: List[Dict[str, Any]] = []
    stale_target_warnings: List[Dict[str, Any]] = []
    grade_changes: List[Dict[str, Any]] = []
    thesis_falsifications: List[Dict[str, Any]] = []

    for key, cur in sorted(curr_map.items()):
        prv = prev_map.get(key)
        c_ks = _ks(cur)
        c_grade = str(cur.get("fqe_grade") or "N/A")
        c_up = _upside(cur)
        c_stale = bool(cur.get("target_price_stale", False))
        base_entry = {
            "key": key,
            "symbol": cur.get("symbol") or cur.get("ticker"),
            "name": cur.get("name") or cur.get("company_name"),
            "market": cur.get("market"),
            "curr_ks": c_ks,
            "curr_grade": c_grade,
            "curr_upside_pct": round(c_up, 2) if c_up is not None else None,
            "target_price_stale": c_stale,
            "target_price_stale_reason": cur.get("target_price_stale_reason") or "",
        }

        c_thesis = str(cur.get("thesis_state") or "").strip().upper()
        c_thesis_triggers = list(cur.get("thesis_triggers") or [])

        if prv is None:
            if c_ks in ("PASS", "WATCH"):
                newly_entered_pass_watch.append({**base_entry, "prev_ks": "NEW"})
            if c_ks in ("PASS", "WATCH") and c_grade in ("A", "B") and c_up is not None and c_up >= upside_trigger_pct:
                if c_stale:
                    stale_target_warnings.append({**base_entry, "prev_upside_pct": None})
                else:
                    new_upside_triggers.append({**base_entry, "prev_upside_pct": None})
            if c_thesis in ("FALSIFIED_DOWNGRADE", "NEEDS_INVESTIGATION"):
                thesis_falsifications.append({
                    **base_entry,
                    "prev_thesis_state": "NEW",
                    "curr_thesis_state": c_thesis,
                    "thesis_triggers": c_thesis_triggers,
                })
            continue

        p_ks = _ks(prv)
        p_grade = str(prv.get("fqe_grade") or "N/A")
        p_up = _upside(prv)

        if p_ks in ("REDUCE", "VETO") and c_ks in ("PASS", "WATCH"):
            newly_entered_pass_watch.append({**base_entry, "prev_ks": p_ks})
        elif p_ks in ("PASS", "WATCH") and c_ks in ("REDUCE", "VETO"):
            deteriorated_to_reduce_veto.append({**base_entry, "prev_ks": p_ks})

        if (
            c_ks in ("PASS", "WATCH")
            and c_grade in ("A", "B")
            and c_up is not None
            and c_up >= upside_trigger_pct
            and (p_up is None or p_up < upside_trigger_pct or p_ks in ("REDUCE", "VETO"))
        ):
            if c_stale:
                stale_target_warnings.append({**base_entry, "prev_upside_pct": round(p_up, 2) if p_up is not None else None})
            else:
                new_upside_triggers.append({**base_entry, "prev_upside_pct": round(p_up, 2) if p_up is not None else None})

        if p_grade != c_grade and p_grade != "N/A" and c_grade != "N/A":
            grade_changes.append({**base_entry, "prev_grade": p_grade})

        p_thesis = str(prv.get("thesis_state") or "").strip().upper()
        if c_thesis in ("FALSIFIED_DOWNGRADE", "NEEDS_INVESTIGATION") and (
            p_thesis != c_thesis or c_thesis == "FALSIFIED_DOWNGRADE"
        ):
            thesis_falsifications.append({
                **base_entry,
                "prev_thesis_state": p_thesis or "NONE",
                "curr_thesis_state": c_thesis,
                "thesis_triggers": c_thesis_triggers,
            })

    return {
        "prev_count": len(prev_map),
        "curr_count": len(curr_map),
        "upside_trigger_pct": upside_trigger_pct,
        "newly_entered_pass_watch": newly_entered_pass_watch,
        "deteriorated_to_reduce_veto": deteriorated_to_reduce_veto,
        "new_upside_triggers": new_upside_triggers,
        "stale_target_warnings": stale_target_warnings,
        "grade_changes": grade_changes,
        "thesis_falsifications": thesis_falsifications,
    }
