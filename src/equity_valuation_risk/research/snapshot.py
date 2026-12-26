"""Versioned research snapshot builder and atomic local archive writer (P0 Task 06).

Implements the ``research_snapshot/1.0`` outer contract from
``docs/FUNDAMENTAL_RESEARCH_DESIGN.md`` (§3.1, §7.3):
- Deterministic content hashing (excluding runtime latency and machine paths)
- Strict RFC-8259 JSON serialization (``allow_nan=False``)
- Price-refresh invariance (locks researcher-confirmed WACC so EPV stays unchanged)
- Preliminary vs official snapshot separation
- Atomic temp-file write -> sha256 verification -> ``os.replace`` publishing
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.numerics import finite_float
from equity_valuation_risk.core.capital_allocation import (
    AnnualCapitalFlowPoint,
    CommitmentObservation,
    ManagementCommitment,
)
from equity_valuation_risk.core.ledger import CanonicalFinancialLedger
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.core.quality import evaluate_quality_and_capital_allocation
from equity_valuation_risk.presentation.markdown_report import render_verdict_markdown
from equity_valuation_risk.research.gaps import (
    DataGap,
    ModuleStatus,
    ResearchModuleResult,
)

SCHEMA_VERSION = "research_snapshot/1.0"
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_path_token(raw: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", str(raw or "").strip())
    return cleaned.strip("._") or "unknown"


@dataclass(frozen=True)
class ResearchRequest:
    """Explicit input contract for a deterministic research run (§3.1)."""

    instrument_id: str
    decision_at: str
    mode: str = "full"  # "full" | "price_refresh" | "preliminary"
    assumptions_version: str = "v1"
    rules_version: str = "v1.0.0"
    model_version: str = "1.0.0"
    previous_snapshot_id: str | None = None
    fixed_wacc: float | None = None

    def __post_init__(self) -> None:
        if self.mode not in {"full", "price_refresh", "preliminary"}:
            raise ValueError(
                f"Unsupported ResearchRequest.mode {self.mode!r}; "
                "expected 'full', 'price_refresh', or 'preliminary'"
            )
        if not str(self.instrument_id).strip():
            raise ValueError("ResearchRequest.instrument_id cannot be empty")
        if not str(self.decision_at).strip():
            raise ValueError("ResearchRequest.decision_at cannot be empty")


@dataclass
class ResearchSnapshot:
    """Versioned ``research_snapshot/1.0`` research archive payload."""

    snapshot_id: str
    instrument_id: str
    symbol: str
    name: str
    decision_at: str
    mode: str
    status: str  # "preliminary" | "official" | "backfill"
    previous_snapshot_id: str | None
    event_key: str | None
    run_key: str
    input_digest: str
    verdict: dict[str, Any]
    modules: dict[str, dict[str, Any]] = field(default_factory=dict)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    changes: dict[str, Any] = field(default_factory=dict)
    investigations: list[dict[str, Any]] = field(default_factory=list)
    summary_markdown: str = ""
    schema_version: str = SCHEMA_VERSION
    content_hash: str = ""
    manifest: dict[str, Any] = field(default_factory=dict)

    def compute_content_hash(self) -> str:
        """Compute deterministic SHA-256 over semantic payload (excludes paths/runtime)."""
        semantic = {
            "schema_version": self.schema_version,
            "instrument_id": self.instrument_id,
            "symbol": self.symbol,
            "name": self.name,
            "decision_at": self.decision_at,
            "mode": self.mode,
            "status": self.status,
            "previous_snapshot_id": self.previous_snapshot_id,
            "event_key": self.event_key,
            "input_digest": self.input_digest,
            "verdict": self.verdict,
            "modules": self.modules,
            "gaps": self.gaps,
            "warnings": self.warnings,
            "changes": self.changes,
            "investigations": self.investigations,
        }
        return _sha256_text(_canonical_json(semantic))

    def to_research_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "snapshot_id": self.snapshot_id,
            "instrument_id": self.instrument_id,
            "symbol": self.symbol,
            "name": self.name,
            "decision_at": self.decision_at,
            "mode": self.mode,
            "status": self.status,
            "previous_snapshot_id": self.previous_snapshot_id,
            "event_key": self.event_key,
            "run_key": self.run_key,
            "input_digest": self.input_digest,
            "content_hash": self.content_hash,
            "verdict": self.verdict,
            "modules": self.modules,
            "gaps": self.gaps,
            "warnings": self.warnings,
            "changes": self.changes,
            "investigations": self.investigations,
        }


def compute_input_digest(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    qualitative_facts: dict[str, Any] | None = None,
) -> str:
    """Compute a deterministic digest of normalized input ledger + facts."""
    ledger_dict = ledger.to_dict() if isinstance(ledger, CanonicalFinancialLedger) else ledger
    payload = {
        "ledger": ledger_dict,
        "qualitative_facts": qualitative_facts or {},
    }
    return _sha256_text(_canonical_json(payload))


def compute_run_key(
    request: ResearchRequest,
    input_digest: str,
    event_key: str | None = None,
) -> str:
    """Compute idempotent run key from event version, inputs, assumptions, rules & mode (§6.2)."""
    key_material = {
        "instrument_id": request.instrument_id,
        "decision_at": request.decision_at,
        "mode": request.mode,
        "assumptions_version": request.assumptions_version,
        "rules_version": request.rules_version,
        "model_version": request.model_version,
        "event_key": event_key or "",
        "input_digest": input_digest,
    }
    return _sha256_text(_canonical_json(key_material))[:24]


def _compute_snapshot_changes(
    current_verdict: dict[str, Any],
    previous_verdict: dict[str, Any] | None,
) -> dict[str, Any]:
    if not previous_verdict:
        return {"initial_archive": True, "deltas": {}}

    def _num_delta(curr: Any, prev: Any) -> dict[str, Any]:
        if (
            isinstance(curr, (int, float))
            and isinstance(prev, (int, float))
            and not isinstance(curr, bool)
            and not isinstance(prev, bool)
            and math.isfinite(curr)
            and math.isfinite(prev)
        ):
            return {"previous": prev, "current": curr, "delta": curr - prev}
        return {"previous": prev, "current": curr, "delta": None}

    curr_norm = current_verdict.get("normalized", {})
    prev_norm = previous_verdict.get("normalized", {})
    curr_exp = current_verdict.get("expectations", {})
    prev_exp = previous_verdict.get("expectations", {})
    curr_gate = current_verdict.get("augmented_gate", {})
    prev_gate = previous_verdict.get("augmented_gate", {})

    return {
        "initial_archive": False,
        "gate_action_changed": curr_gate.get("action") != prev_gate.get("action"),
        "previous_gate_action": prev_gate.get("action"),
        "current_gate_action": curr_gate.get("action"),
        "deltas": {
            "clean_nopat": _num_delta(curr_norm.get("clean_nopat"), prev_norm.get("clean_nopat")),
            "clean_fcf": _num_delta(curr_norm.get("clean_fcf"), prev_norm.get("clean_fcf")),
            "clean_epv_per_share": _num_delta(
                curr_exp.get("clean_epv_per_share"), prev_exp.get("clean_epv_per_share")
            ),
            "implied_5y_fcf_cagr": _num_delta(
                curr_exp.get("implied_5y_fcf_cagr"), prev_exp.get("implied_5y_fcf_cagr")
            ),
            "margin_of_safety_pct": _num_delta(
                curr_exp.get("margin_of_safety_pct"), prev_exp.get("margin_of_safety_pct")
            ),
        },
    }


def compute_restatement_diff(
    current_ledger: Mapping[str, Any],
    previous_snapshot: Mapping[str, Any] | None = None,
    *,
    current_verdict: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build structured restatement impact summary when a ledger reports restated periods."""
    affected_periods: list[dict[str, Any]] = []
    for period in current_ledger.get("periods") or ():
        if not isinstance(period, Mapping):
            continue
        np_diff = finite_float(period.get("restatement_net_profit_diff"), 0.0) or 0.0
        eq_diff = finite_float(period.get("restatement_equity_diff"), 0.0) or 0.0
        is_restated = bool(period.get("is_restatement", False))
        if abs(np_diff) > 1e-9 or abs(eq_diff) > 1e-9 or is_restated:
            affected_periods.append(
                {
                    "report_period": str(period.get("report_period") or ""),
                    "net_profit_diff": np_diff,
                    "equity_diff": eq_diff,
                    "reason": str(period.get("restatement_reason") or "restated_period"),
                }
            )
    if not affected_periods:
        return None

    raw_prev_verdict = (
        previous_snapshot.get("verdict")
        if isinstance(previous_snapshot, Mapping)
        else None
    )
    prev_verdict: Mapping[str, Any] = (
        raw_prev_verdict if isinstance(raw_prev_verdict, Mapping) else {}
    )
    raw_prev_norm = prev_verdict.get("normalized")
    prev_norm: Mapping[str, Any] = raw_prev_norm if isinstance(raw_prev_norm, Mapping) else {}
    raw_prev_exp = prev_verdict.get("expectations")
    prev_exp: Mapping[str, Any] = raw_prev_exp if isinstance(raw_prev_exp, Mapping) else {}

    curr_verdict_map: Mapping[str, Any] = (
        current_verdict if isinstance(current_verdict, Mapping) else {}
    )
    raw_curr_norm = curr_verdict_map.get("normalized")
    curr_norm: Mapping[str, Any] = raw_curr_norm if isinstance(raw_curr_norm, Mapping) else {}
    raw_curr_exp = curr_verdict_map.get("expectations")
    curr_exp: Mapping[str, Any] = raw_curr_exp if isinstance(raw_curr_exp, Mapping) else {}

    p_nopat = finite_float(prev_norm.get("clean_nopat"))
    c_nopat = finite_float(curr_norm.get("clean_nopat"))
    p_epv = finite_float(prev_exp.get("clean_epv_per_share"))
    c_epv = finite_float(curr_exp.get("clean_epv_per_share"))

    return {
        "affected_periods": affected_periods,
        "prior_clean_nopat": p_nopat,
        "current_clean_nopat": c_nopat,
        "clean_nopat_delta": (c_nopat - p_nopat) if (c_nopat is not None and p_nopat is not None) else None,
        "prior_clean_epv_per_share": p_epv,
        "current_clean_epv_per_share": c_epv,
        "clean_epv_delta": (c_epv - p_epv) if (c_epv is not None and p_epv is not None) else None,
    }


def _build_module_results(
    verdict_dict: dict[str, Any],
    model_version: str,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[str]]:
    norm = verdict_dict.get("normalized", {})
    exp = verdict_dict.get("expectations", {})
    gate = verdict_dict.get("augmented_gate", {})
    lineage = verdict_dict.get("data_lineage", {})

    gaps: list[dict[str, Any]] = []
    warnings: list[str] = list(lineage.get("warnings", []))

    norm_blocked = list(norm.get("normalization_window", {}).get("blocked_metrics", []))
    if not norm.get("archetype_supported", True):
        norm_status = ModuleStatus.NOT_APPLICABLE
    elif norm_blocked:
        norm_status = ModuleStatus.PARTIAL
        gaps.append(
            DataGap(
                gap_id="gap:normalizer:missing_fy",
                module="normalizer",
                missing_field="complete_fy_periods",
                missing_reason="not_disclosed",
                blocked_metrics=tuple(norm_blocked),
                fallback_method="latest_interim_period_only",
                remediation="Wait for complete annual report (FY) or 4 contiguous single quarters.",
            ).to_dict()
        )
    else:
        norm_status = ModuleStatus.OK

    exp_blocked = list(exp.get("blocked_metrics", []))
    regime = exp.get("regime_label", "UNSUPPORTED")
    if regime == "UNSUPPORTED":
        exp_status = ModuleStatus.NOT_APPLICABLE if not norm.get("archetype_supported", True) else ModuleStatus.BLOCKED
    elif exp_blocked:
        exp_status = ModuleStatus.PARTIAL
        for m in exp_blocked:
            gaps.append(
                DataGap(
                    gap_id=f"gap:expectations:{m}",
                    module="expectations",
                    missing_field="market_price_or_positive_fcf",
                    missing_reason="not_applicable" if m == "implied_5y_fcf_cagr" else "not_disclosed",
                    blocked_metrics=(m,),
                    fallback_method="intrinsic_epv_and_asset_floor_only",
                    remediation="Provide valid market price/shares or verify positive normalized FCF.",
                ).to_dict()
            )
    else:
        exp_status = ModuleStatus.OK

    modules = {
        "gate": ResearchModuleResult(
            module="gate",
            status=ModuleStatus.OK,
            metrics={
                "action": gate.get("action"),
                "fragility_score": gate.get("fragility_score"),
                "band": gate.get("band"),
            },
            warnings=tuple(gate.get("warnings", [])),
            model_version=model_version,
        ).to_dict(),
        "normalizer": ResearchModuleResult(
            module="normalizer",
            status=norm_status,
            metrics={
                "clean_nopat": norm.get("clean_nopat"),
                "clean_fcf": norm.get("clean_fcf"),
                "clean_net_debt": norm.get("clean_net_debt"),
                "clean_invested_capital": norm.get("clean_invested_capital"),
                "clean_roic": norm.get("clean_roic"),
                "clean_roic_status": norm.get("clean_roic_status"),
            },
            warnings=tuple(norm.get("notes", [])),
            model_version=model_version,
        ).to_dict(),
        "expectations": ResearchModuleResult(
            module="expectations",
            status=exp_status,
            metrics={
                "clean_asset_floor_per_share": exp.get("clean_asset_floor_per_share"),
                "clean_epv_per_share": exp.get("clean_epv_per_share"),
                "implied_5y_fcf_cagr": exp.get("implied_5y_fcf_cagr"),
                "margin_of_safety_pct": exp.get("margin_of_safety_pct"),
                "wacc_used": exp.get("wacc_used"),
                "regime_label": regime,
            },
            warnings=tuple(exp.get("notes", [])),
            model_version=model_version,
        ).to_dict(),
    }
    return modules, gaps, warnings


def build_research_snapshot(
    request: ResearchRequest,
    ledger: CanonicalFinancialLedger | dict[str, Any],
    *,
    qualitative_facts: dict[str, Any] | None = None,
    previous_snapshot: ResearchSnapshot | dict[str, Any] | None = None,
    event_key: str | None = None,
    status: str | None = None,
    investigations: list[dict[str, Any]] | None = None,
    capital_flow_points: Sequence[AnnualCapitalFlowPoint] | None = None,
    commitments: Sequence[ManagementCommitment] | None = None,
    commitment_observations: Sequence[CommitmentObservation] = (),
    forecast_bundle: dict[str, Any] | None = None,
    valuation_attribution: dict[str, Any] | None = None,
    stress_test_results: Sequence[dict[str, Any]] | None = None,
    thesis_evaluations: Sequence[dict[str, Any]] | None = None,
    restatement_diff: dict[str, Any] | None = None,
) -> ResearchSnapshot:
    """Build a complete, deterministic ``ResearchSnapshot`` wrapping ``evaluate_ledger``."""
    prev_verdict: dict[str, Any] | None = None
    prev_snapshot_map: Mapping[str, Any] | None = None
    prev_id = request.previous_snapshot_id
    if isinstance(previous_snapshot, ResearchSnapshot):
        prev_verdict = previous_snapshot.verdict
        prev_snapshot_map = previous_snapshot.to_research_dict()
        prev_id = prev_id or previous_snapshot.snapshot_id
    elif isinstance(previous_snapshot, dict):
        prev_verdict = previous_snapshot.get("verdict")
        prev_snapshot_map = previous_snapshot
        prev_id = prev_id or previous_snapshot.get("snapshot_id")

    eff_fixed_wacc = request.fixed_wacc
    if request.mode == "price_refresh" and eff_fixed_wacc is None and prev_verdict:
        prev_wacc = prev_verdict.get("expectations", {}).get("wacc_used")
        if isinstance(prev_wacc, (int, float)) and not isinstance(prev_wacc, bool) and math.isfinite(float(prev_wacc)) and float(prev_wacc) > 0.0:
            eff_fixed_wacc = float(prev_wacc)

    canonical_ledger = (
        ledger if isinstance(ledger, CanonicalFinancialLedger) else CanonicalFinancialLedger.from_dict(ledger)
    )
    raw_ledger_dict = ledger if isinstance(ledger, Mapping) else canonical_ledger.to_dict()
    verdict = evaluate_ledger(
        canonical_ledger,
        qualitative_facts=qualitative_facts,
        decision_at=request.decision_at,
        fixed_wacc=eff_fixed_wacc,
    )
    verdict_dict = verdict.to_dict()
    input_digest = compute_input_digest(canonical_ledger, qualitative_facts)
    run_key = compute_run_key(request, input_digest, event_key=event_key)

    eff_status = status or ("preliminary" if request.mode == "preliminary" else "official")
    modules, gaps, warnings = _build_module_results(verdict_dict, request.model_version)

    # P2: Business Quality & Capital Allocation module
    quality_report = evaluate_quality_and_capital_allocation(
        canonical_ledger,
        verdict.normalized,
        decision_at=request.decision_at,
        capital_flow_points=capital_flow_points,
        commitments=commitments,
        commitment_observations=commitment_observations,
    )
    if not quality_report.applicable:
        q_status = ModuleStatus.NOT_APPLICABLE
    elif quality_report.blocked_metrics:
        q_status = ModuleStatus.PARTIAL
    else:
        q_status = ModuleStatus.OK
    modules["quality_and_capital_allocation"] = ResearchModuleResult(
        module="quality_and_capital_allocation",
        status=q_status,
        metrics=quality_report.to_dict(),
        warnings=quality_report.warnings,
        model_version=request.model_version,
    ).to_dict()

    if forecast_bundle is not None:
        sc_map = forecast_bundle.get("scenarios", {})
        sc_statuses = [
            str(v.get("status", "ok")) for v in sc_map.values() if isinstance(v, dict)
        ] if isinstance(sc_map, dict) else []
        if sc_statuses and all(s == "not_applicable" for s in sc_statuses):
            fc_status = ModuleStatus.NOT_APPLICABLE
        elif sc_statuses and all(s == "blocked" for s in sc_statuses):
            fc_status = ModuleStatus.BLOCKED
        elif any(s in {"blocked", "partial", "not_applicable"} for s in sc_statuses):
            fc_status = ModuleStatus.PARTIAL
        else:
            fc_status = ModuleStatus.OK
        modules["forecast"] = ResearchModuleResult(
            module="forecast",
            status=fc_status,
            metrics=dict(forecast_bundle),
            model_version=request.model_version,
        ).to_dict()
    if valuation_attribution is not None:
        attr_status = (
            ModuleStatus.PARTIAL
            if valuation_attribution.get("auto_publish_paused")
            else ModuleStatus.OK
        )
        modules["valuation_attribution"] = ResearchModuleResult(
            module="valuation_attribution",
            status=attr_status,
            metrics=dict(valuation_attribution),
            model_version=request.model_version,
        ).to_dict()
    if stress_test_results is not None:
        modules["stress_tests"] = ResearchModuleResult(
            module="stress_tests",
            status=ModuleStatus.OK,
            metrics={"outcomes": [dict(x) for x in stress_test_results]},
            model_version=request.model_version,
        ).to_dict()
    if thesis_evaluations is not None:
        modules["thesis_monitoring"] = ResearchModuleResult(
            module="thesis_monitoring",
            status=ModuleStatus.OK,
            metrics={"evaluations": [dict(x) for x in thesis_evaluations]},
            model_version=request.model_version,
        ).to_dict()
    if eff_status == "preliminary":
        warnings.append("Preliminary snapshot: does not overwrite latest official research baseline.")

    changes = _compute_snapshot_changes(verdict_dict, prev_verdict)
    eff_restatement = (
        restatement_diff
        if restatement_diff is not None
        else compute_restatement_diff(
            raw_ledger_dict,
            prev_snapshot_map,
            current_verdict=verdict_dict,
        )
    )
    if eff_restatement is not None:
        changes["restatement_diff"] = eff_restatement
    snapshot_id = f"{_safe_path_token(request.instrument_id)}_{request.decision_at[:10]}_{run_key[:12]}"

    base_md = render_verdict_markdown(verdict_dict)
    header_banner = (
        f"> **Snapshot Status**: `{eff_status}` | **Mode**: `{request.mode}` "
        f"| **Decision At**: `{request.decision_at}` | **Run Key**: `{run_key}`\n\n"
    )

    snapshot = ResearchSnapshot(
        snapshot_id=snapshot_id,
        instrument_id=verdict.instrument_id or request.instrument_id,
        symbol=verdict.symbol,
        name=verdict.name,
        decision_at=request.decision_at,
        mode=request.mode,
        status=eff_status,
        previous_snapshot_id=prev_id,
        event_key=event_key,
        run_key=run_key,
        input_digest=input_digest,
        verdict=verdict_dict,
        modules=modules,
        gaps=gaps,
        warnings=warnings,
        changes=changes,
        investigations=list(investigations or []),
        summary_markdown=header_banner + base_md,
    )
    snapshot.content_hash = snapshot.compute_content_hash()
    snapshot.manifest = {
        "schema_version": snapshot.schema_version,
        "snapshot_id": snapshot.snapshot_id,
        "instrument_id": snapshot.instrument_id,
        "decision_at": snapshot.decision_at,
        "mode": snapshot.mode,
        "status": snapshot.status,
        "previous_snapshot_id": snapshot.previous_snapshot_id,
        "event_key": snapshot.event_key,
        "run_key": snapshot.run_key,
        "assumptions_version": request.assumptions_version,
        "rules_version": request.rules_version,
        "model_version": request.model_version,
        "input_digest": snapshot.input_digest,
        "content_hash": snapshot.content_hash,
    }
    return snapshot


def _atomic_write_text(target: Path, text: str) -> str:
    """Write text to a temp file, verify SHA-256 hash, and atomically rename."""
    target.parent.mkdir(parents=True, exist_ok=True)
    expected_hash = _sha256_text(text)
    import threading

    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp_path.write_text(text, encoding="utf-8")
    actual_hash = _sha256_text(tmp_path.read_text(encoding="utf-8"))
    if actual_hash != expected_hash:
        tmp_path.unlink(missing_ok=True)
        raise OSError(f"Checksum mismatch while writing {target}")
    os.replace(tmp_path, target)
    return actual_hash


def write_snapshot_atomic(research_root: str | Path, snapshot: ResearchSnapshot) -> Path:
    """Atomically publish all immutable snapshot files under ``<research_root>/companies/...``."""
    root = Path(research_root)
    snap_dir = (
        root
        / "companies"
        / _safe_path_token(snapshot.instrument_id)
        / "snapshots"
        / _safe_path_token(snapshot.snapshot_id)
    )
    snap_dir.mkdir(parents=True, exist_ok=True)

    research_text = json.dumps(
        snapshot.to_research_dict(), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
    )
    changes_text = json.dumps(
        snapshot.changes, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
    )
    investigations_text = json.dumps(
        snapshot.investigations, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
    )

    artifact_hashes = {
        "research.json": _atomic_write_text(snap_dir / "research.json", research_text),
        "summary.md": _atomic_write_text(snap_dir / "summary.md", snapshot.summary_markdown),
        "changes.json": _atomic_write_text(snap_dir / "changes.json", changes_text),
        "investigations.json": _atomic_write_text(
            snap_dir / "investigations.json", investigations_text
        ),
    }
    manifest = dict(snapshot.manifest)
    manifest["artifact_hashes"] = artifact_hashes
    manifest_text = json.dumps(
        manifest, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
    )
    _atomic_write_text(snap_dir / "manifest.json", manifest_text)
    snapshot.manifest = manifest
    return snap_dir


__all__ = [
    "SCHEMA_VERSION",
    "ResearchRequest",
    "ResearchSnapshot",
    "build_research_snapshot",
    "compute_input_digest",
    "compute_restatement_diff",
    "compute_run_key",
    "write_snapshot_atomic",
]
