#!/usr/bin/env python3
"""Historical Point-in-Time (PIT) replay & rule precision/recall calibration utility."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class ReplayCase:
    case_id: str
    security_id: str
    as_of_date: str
    expected_triggered_rules: list[str]
    is_positive_event: bool
    features: dict[str, Any]
    event_date: str = ""
    description: str = ""


def load_replay_cases(path: str | Path) -> list[ReplayCase]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    cases: list[ReplayCase] = []
    items = raw if isinstance(raw, list) else raw.get("cases", [])
    for item in items:
        cases.append(
            ReplayCase(
                case_id=str(item["case_id"]),
                security_id=str(item["security_id"]),
                as_of_date=str(item.get("as_of_date") or item["event_date"]),
                expected_triggered_rules=list(
                    item.get("expected_triggered_rules", item.get("expected_rules", []))
                ),
                is_positive_event=bool(item.get("is_positive_event", True)),
                features=dict(item.get("features", {})),
                event_date=str(item.get("event_date", "")),
                description=str(item.get("description", "")),
            )
        )
    return cases


def run_pit_replay(
    cases: list[ReplayCase],
    scan_fn: Any,
) -> dict[str, Any]:
    """Replay historical labeled cases strictly PIT and compute recall/precision/FPR."""
    tp = fp = tn = fn = 0
    case_reports: list[dict[str, Any]] = []

    for c in cases:
        res = scan_fn(
            watchlist=[c.security_id],
            as_of_date=c.as_of_date,
            external_features={c.security_id: c.features},
        )
        triggered_ids = sorted(
            {a["rule_id"] for a in res.get("alerts", []) if a.get("triggered")}
        )
        expected_set = set(c.expected_triggered_rules)
        if c.is_positive_event:
            hit = bool(expected_set.intersection(triggered_ids)) if expected_set else bool(triggered_ids)
        else:
            # For negative events, ANY unexpected trigger is a false positive
            hit = bool(triggered_ids)

        if c.is_positive_event:
            if hit:
                tp += 1
            else:
                fn += 1
        else:
            if hit:
                fp += 1
            else:
                tn += 1

        case_reports.append(
            {
                "case_id": c.case_id,
                "security_id": c.security_id,
                "as_of_date": c.as_of_date,
                "is_positive_event": c.is_positive_event,
                "expected_rules": c.expected_triggered_rules,
                "triggered_rules": triggered_ids,
                "hit": hit,
            }
        )

    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    fpr = fp / (fp + tn) if (fp + tn) > 0 else 0.0

    return {
        "total_cases": len(cases),
        "metrics": {
            "tp": tp,
            "fp": fp,
            "tn": tn,
            "fn": fn,
            "recall": round(recall, 4),
            "precision": round(precision, 4),
            "false_positive_rate": round(fpr, 4),
        },
        "cases": case_reports,
    }
