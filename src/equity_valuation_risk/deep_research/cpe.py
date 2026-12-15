"""Competitive Positioning Engine (CPE) scaffolding and quantitative peer-seeding utilities.

Pure Python, LLM-free module: generates contract-compliant CPE templates and
seeds quantitative peer-comparison claims from EVR CanonicalFinancialLedger inputs.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
from equity_valuation_risk.deep_research.case import ResearchCase, record_module_status

CPE_SCHEMA_VERSION = "0.1.0"


def _ensure_ledger(obj: CanonicalFinancialLedger | dict[str, Any]) -> CanonicalFinancialLedger:
    if isinstance(obj, CanonicalFinancialLedger):
        return obj
    if isinstance(obj, dict):
        return CanonicalFinancialLedger.from_dict(obj)
    raise TypeError(f"Expected CanonicalFinancialLedger or dict, got {type(obj).__name__}")


def _latest_pit_period(ledger: CanonicalFinancialLedger, as_of: str | None) -> FinancialPeriod | None:
    if as_of:
        eligible = ledger.pit_periods(as_of)
    else:
        eligible = sorted(ledger.periods, key=lambda p: p.report_period)
    return eligible[-1] if eligible else None


def _safe_ratio(num: float | None, denom: float | None) -> float | None:
    if num is None or denom is None or denom == 0:
        return None
    return num / denom


def _extract_peer_metrics(ledger: CanonicalFinancialLedger, as_of: str | None) -> dict[str, Any]:
    period = _latest_pit_period(ledger, as_of)
    if period is None:
        return {
            "ticker": ledger.symbol,
            "name": ledger.name or ledger.symbol,
            "report_period": None,
            "revenue": None,
            "operating_margin": None,
            "net_margin": None,
            "roe": None,
            "rd_ratio": None,
            "ocf_to_ni": None,
        }
    return {
        "ticker": ledger.symbol,
        "name": ledger.name or ledger.symbol,
        "report_period": period.report_period,
        "revenue": period.revenue,
        "operating_margin": _safe_ratio(period.operating_profit, period.revenue),
        "net_margin": _safe_ratio(period.net_profit_parent, period.revenue),
        "roe": _safe_ratio(period.net_profit_parent, period.parent_equity),
        "rd_ratio": _safe_ratio(period.total_rd, period.revenue) if period.total_rd else None,
        "ocf_to_ni": _safe_ratio(period.ocf, period.net_profit_parent),
    }


def _default_market_map(ticker: str, name: str, as_of_date: str) -> dict[str, Any]:
    return {
        "subject": {"ticker": ticker, "name": name or ticker, "as_of_date": as_of_date},
        "market_definition": {
            "scope": "",
            "geographic_scope": "",
            "value_chain_position": "",
            "notes": "待研究员补充市场边界与价值链定位",
        },
        "segments": [],
        "overall_concentration": {
            "cr3_pct": None,
            "cr5_pct": None,
            "hhi_approx": None,
            "notes": "",
        },
        "data_sources": [],
    }


def _default_peer_clusters(ticker: str, name: str, as_of_date: str) -> dict[str, Any]:
    return {
        "subject": {"ticker": ticker, "name": name or ticker},
        "as_of_date": as_of_date,
        "clusters": [],
        "excluded": [],
    }


def _default_claims(ticker: str, name: str, as_of_date: str) -> dict[str, Any]:
    return {
        "subject": {"ticker": ticker, "name": name or ticker},
        "as_of_date": as_of_date,
        "claims": [],
    }


def _default_verdict(ticker: str, name: str, as_of_date: str) -> dict[str, Any]:
    return {
        "subject": {"ticker": ticker, "name": name or ticker},
        "as_of_date": as_of_date,
        "position": "challenger",
        "moat_assessment": {
            "moat_type": [],
            "moat_strength": "none",
            "moat_trend": "stable",
            "rationale": "待基于已核验证据链补充护城河结论",
        },
        "premium_discount_view": {
            "direction": "fair",
            "key_drivers": [],
            "key_risks": [],
            "notes": "",
        },
        "confidence": 0.5,
        "key_uncertainties": ["竞争格局与同业证据尚未完成核验"],
        "summary": "CPE 初始模板，待补充证据并由研究员确认结论。",
        "schema_version": CPE_SCHEMA_VERSION,
    }


def scaffold_cpe(
    case_dir: str | Path,
    *,
    ticker: str,
    company_name: str = "",
    as_of_date: str | None = None,
    overwrite: bool = False,
) -> dict[str, Path]:
    """Create contract-compliant CPE four-file scaffolding in competitive_positioning/."""
    case = ResearchCase(Path(case_dir))
    case.competitive_positioning_dir.mkdir(parents=True, exist_ok=True)
    eff_as_of = as_of_date or date.today().isoformat()
    clean_ticker = str(ticker).strip()
    clean_name = str(company_name or clean_ticker).strip()

    templates: dict[str, tuple[Path, dict[str, Any]]] = {
        "market_map": (case.cpe_market_map_path, _default_market_map(clean_ticker, clean_name, eff_as_of)),
        "peer_clusters": (case.cpe_peer_clusters_path, _default_peer_clusters(clean_ticker, clean_name, eff_as_of)),
        "claims": (case.cpe_claims_path, _default_claims(clean_ticker, clean_name, eff_as_of)),
        "verdict": (case.cpe_verdict_path, _default_verdict(clean_ticker, clean_name, eff_as_of)),
    }

    written: dict[str, Path] = {}
    for key, (path, payload) in templates.items():
        if overwrite or not path.exists():
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written[key] = path

    record_module_status(
        case.root,
        "cpe",
        status="scaffolded",
        artifacts={k: str(v) for k, v in written.items()},
        summary={"ticker": clean_ticker, "as_of_date": eff_as_of},
    )
    return written


def _build_quant_claim(
    *,
    claim_id: str,
    dimension: str,
    metric_label: str,
    subject_name: str,
    subject_val: float,
    peer_avg: float,
    peer_count: int,
    report_period: str,
    as_of_date: str,
    is_pct: bool = True,
) -> dict[str, Any]:
    diff = subject_val - peer_avg
    if is_pct:
        subj_str = f"{subject_val * 100:.1f}%"
        peer_str = f"{peer_avg * 100:.1f}%"
        diff_str = f"{diff * 100:+.1f} pct"
        advantage = diff >= 0.02
        disadvantage = diff <= -0.02
    else:
        subj_str = f"{subject_val:,.2f}"
        peer_str = f"{peer_avg:,.2f}"
        ratio = subject_val / peer_avg if peer_avg else 1.0
        diff_str = f"{ratio:.2f}x 同行均值"
        advantage = ratio >= 1.25
        disadvantage = ratio <= 0.75

    direction = "advantage" if advantage else ("disadvantage" if disadvantage else "neutral")
    severity = "medium" if direction != "neutral" else "low"

    return {
        "id": claim_id,
        "dimension": dimension,
        "claim": (
            f"{subject_name} {report_period} {metric_label}为 {subj_str}，"
            f"相对 {peer_count} 家可比同行均值（{peer_str}）差异为 {diff_str}。"
        ),
        "direction": direction,
        "severity": severity,
        "supporting_evidence": [
            {
                "type": "quantitative",
                "description": f"基于 EVR CanonicalFinancialLedger 自动计算的 {report_period} {metric_label}横向对比",
                "source": "EVR CanonicalFinancialLedger (structured financial statements)",
                "source_type": "structured_data",
                "as_of_date": as_of_date,
                "confidence": 0.85,
                "is_inferred": False,
            }
        ],
        "counter_evidence": [],
        "confidence": 0.75,
        "status": "tentative",
    }


def seed_cpe_from_ledgers(
    case_dir: str | Path,
    subject_ledger: CanonicalFinancialLedger | dict[str, Any],
    peer_ledgers: list[CanonicalFinancialLedger | dict[str, Any]],
    *,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Seed quantitative peer-comparison claims and peer cluster drafts into a research case.

    Preserves any researcher-authored claims (non-``seed_quant_*`` IDs) already present.
    """
    subject = _ensure_ledger(subject_ledger)
    peers = [_ensure_ledger(p) for p in peer_ledgers]
    eff_as_of = as_of_date or subject.as_of or date.today().isoformat()

    scaffold_cpe(
        case_dir,
        ticker=subject.symbol,
        company_name=subject.name or subject.symbol,
        as_of_date=eff_as_of,
        overwrite=False,
    )
    case = ResearchCase(Path(case_dir))

    subj_m = _extract_peer_metrics(subject, eff_as_of)
    peer_ms = [_extract_peer_metrics(p, eff_as_of) for p in peers]
    report_period = subj_m["report_period"] or eff_as_of

    # Update peer_clusters.json only if clusters is currently empty
    clusters_doc = json.loads(case.cpe_peer_clusters_path.read_text(encoding="utf-8"))
    if not clusters_doc.get("clusters") and peers:
        clusters_doc["clusters"] = [
            {
                "id": "seed_quant_peers",
                "label": "EVR 自动导入可比同行（待研究员复核分组）",
                "rationale": "基于输入的 CanonicalFinancialLedger 列表自动生成的初始定量对标组",
                "peers": [
                    {
                        "ticker": p.symbol,
                        "name": p.name or p.symbol,
                        "exchange": "A",
                        "inclusion_reason": "由研究员在定量对标步骤中指定纳入",
                        "key_similarity": [],
                        "key_difference": [],
                    }
                    for p in peers
                ],
            }
        ]
        case.cpe_peer_clusters_path.write_text(
            json.dumps(clusters_doc, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # Build quantitative draft claims
    seeded_claims: list[dict[str, Any]] = []
    specs = [
        ("seed_quant_scale_revenue", "scale", "营业收入规模", "revenue", False),
        ("seed_quant_cost_op_margin", "cost", "营业利润率", "operating_margin", True),
        ("seed_quant_capital_roe", "capital", "归母净资产收益率（ROE）", "roe", True),
        ("seed_quant_tech_rd_ratio", "technology", "研发费用率", "rd_ratio", True),
    ]
    for cid, dim, label, field_name, is_pct in specs:
        s_val = subj_m.get(field_name)
        p_vals = [pm[field_name] for pm in peer_ms if pm.get(field_name) is not None]
        if s_val is None or not p_vals:
            continue
        p_avg = sum(p_vals) / len(p_vals)
        seeded_claims.append(
            _build_quant_claim(
                claim_id=cid,
                dimension=dim,
                metric_label=label,
                subject_name=subj_m["name"],
                subject_val=float(s_val),
                peer_avg=float(p_avg),
                peer_count=len(p_vals),
                report_period=report_period,
                as_of_date=eff_as_of,
                is_pct=is_pct,
            )
        )

    claims_doc = json.loads(case.cpe_claims_path.read_text(encoding="utf-8"))
    existing_claims = [
        c
        for c in (claims_doc.get("claims") or [])
        if not str(c.get("id", "")).startswith("seed_quant_")
    ]
    claims_doc["claims"] = existing_claims + seeded_claims
    claims_doc["as_of_date"] = eff_as_of
    case.cpe_claims_path.write_text(
        json.dumps(claims_doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    record_module_status(
        case.root,
        "cpe",
        status="seeded",
        artifacts={
            "market_map": str(case.cpe_market_map_path),
            "peer_clusters": str(case.cpe_peer_clusters_path),
            "claims": str(case.cpe_claims_path),
            "verdict": str(case.cpe_verdict_path),
        },
        summary={
            "peer_count": len(peers),
            "seeded_claim_count": len(seeded_claims),
            "total_claim_count": len(claims_doc["claims"]),
        },
    )

    return {
        "subject_metrics": subj_m,
        "peer_metrics": peer_ms,
        "seeded_claims": seeded_claims,
        "claims_path": str(case.cpe_claims_path),
    }
