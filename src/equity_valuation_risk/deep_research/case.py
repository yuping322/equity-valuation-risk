"""Research Case workspace layout and manifest management for subjective deep research."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.paths import default_research_dir
from equity_valuation_risk.common.numerics import atomic_write_json

MANIFEST_SCHEMA_VERSION = "research_case_manifest/1.0"


def normalize_ticker_slug(ticker: str) -> str:
    """Normalize a stock ticker into a safe, lowercase directory slug."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(ticker).strip()).strip("._-")
    return cleaned or "unknown"


@dataclass(frozen=True)
class ResearchCase:
    """Represents a standardized single-company deep research case directory."""

    root: Path

    @property
    def raw_dir(self) -> Path:
        return self.root / "raw"

    @property
    def raw_evr_dir(self) -> Path:
        return self.raw_dir / "evr"

    @property
    def normalized_dir(self) -> Path:
        return self.root / "normalized"

    @property
    def financial_quality_dir(self) -> Path:
        return self.root / "financial_quality"

    @property
    def competitive_positioning_dir(self) -> Path:
        return self.root / "competitive_positioning"

    @property
    def forensics_dir(self) -> Path:
        return self.root / "forensics"

    @property
    def risk_monitor_dir(self) -> Path:
        return self.root / "risk_monitor"

    @property
    def integrated_dir(self) -> Path:
        return self.root / "integrated"

    @property
    def manifest_path(self) -> Path:
        return self.integrated_dir / "manifest.json"

    @property
    def evr_ledger_path(self) -> Path:
        return self.raw_evr_dir / "ledger.json"

    @property
    def evr_verdict_path(self) -> Path:
        return self.raw_evr_dir / "verdict.json"

    @property
    def evr_dossier_path(self) -> Path:
        return self.raw_evr_dir / "dossier.json"

    @property
    def forensics_gate_path(self) -> Path:
        return self.forensics_dir / "forensics_gate.json"

    @property
    def forensics_scorecard_path(self) -> Path:
        return self.forensics_dir / "fragility_scorecard.json"

    @property
    def forensics_graph_path(self) -> Path:
        return self.forensics_dir / "red_flag_graph.json"

    @property
    def forensics_monitor_plan_path(self) -> Path:
        return self.forensics_dir / "90d_monitor_plan.json"

    @property
    def risk_assessment_path(self) -> Path:
        return self.risk_monitor_dir / "risk_assessment.json"

    @property
    def financial_facts_path(self) -> Path:
        return self.normalized_dir / "financial_facts.json"

    @property
    def evidence_path(self) -> Path:
        return self.normalized_dir / "evidence.jsonl"

    @property
    def fq_adjustments_path(self) -> Path:
        return self.financial_quality_dir / "adjustments.json"

    @property
    def fq_red_flags_path(self) -> Path:
        return self.financial_quality_dir / "red_flags.json"

    @property
    def fq_verdict_path(self) -> Path:
        return self.financial_quality_dir / "verdict.json"

    @property
    def cpe_market_map_path(self) -> Path:
        return self.competitive_positioning_dir / "market_map.json"

    @property
    def cpe_peer_clusters_path(self) -> Path:
        return self.competitive_positioning_dir / "peer_clusters.json"

    @property
    def cpe_claims_path(self) -> Path:
        return self.competitive_positioning_dir / "claims.json"

    @property
    def cpe_verdict_path(self) -> Path:
        return self.competitive_positioning_dir / "verdict.json"

    @property
    def qa_report_path(self) -> Path:
        return self.integrated_dir / "qa_report.json"

    @property
    def ic_memo_path(self) -> Path:
        return self.integrated_dir / "ic_memo.md"

    @property
    def raw_forensics_dir(self) -> Path:
        return self.raw_dir / "forensics"

    @property
    def raw_risk_monitor_dir(self) -> Path:
        return self.raw_dir / "risk_monitor"

    @property
    def raw_valuation_dir(self) -> Path:
        return self.raw_dir / "valuation"

    @property
    def raw_earnings_dir(self) -> Path:
        return self.raw_dir / "earnings"

    @property
    def fq_quarterly_drift_path(self) -> Path:
        return self.financial_quality_dir / "quarterly_drift.json"

    @property
    def fq_qoe_bridge_path(self) -> Path:
        return self.financial_quality_dir / "qoe_bridge.json"

    @property
    def fq_market_forensics_path(self) -> Path:
        return self.financial_quality_dir / "market_forensics.json"

    @property
    def red_team_dir(self) -> Path:
        return self.root / "red_team"

    @property
    def red_team_memo_path(self) -> Path:
        return self.red_team_dir / "memo.json"

    @property
    def red_team_packet_path(self) -> Path:
        return self.red_team_dir / "packet.json"

    @property
    def variant_perception_path(self) -> Path:
        return self.integrated_dir / "variant_perception.json"

    @property
    def thesis_ledger_path(self) -> Path:
        return self.integrated_dir / "thesis_ledger.json"

    @property
    def kill_switch_path(self) -> Path:
        return self.integrated_dir / "kill_switch.json"

    @property
    def valuation_route_path(self) -> Path:
        return self.raw_valuation_dir / "route.json"

    @property
    def cyclical_norm_path(self) -> Path:
        return self.raw_valuation_dir / "cyclical_norm.json"

    @property
    def inputs_dir(self) -> Path:
        return self.root / "inputs"

    @property
    def qualitative_facts_path(self) -> Path:
        return self.inputs_dir / "qualitative_facts.json"

    @property
    def assumptions_path(self) -> Path:
        return self.inputs_dir / "assumptions.json"

    @property
    def archive_dir(self) -> Path:
        return self.root / "archive"

    def ensure_base_dirs(self) -> None:
        """Create base case directories without creating competitive_positioning/ prematurely."""
        for path in (
            self.raw_dir / "filings",
            self.raw_dir / "market",
            self.raw_dir / "industry",
            self.raw_evr_dir,
            self.normalized_dir,
            self.financial_quality_dir,
            self.integrated_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


def resolve_case_dir(
    ticker: str,
    *,
    as_of_date: str | None = None,
    base_dir: str | Path | None = None,
    case_dir: str | Path | None = None,
) -> Path:
    """Resolve the target case directory path."""
    if case_dir is not None:
        return Path(case_dir).expanduser()
    root = Path(base_dir).expanduser() if base_dir is not None else default_research_dir()
    eff_date = (as_of_date or shanghai_today_iso()).replace("-", "")
    slug = normalize_ticker_slug(ticker)
    return root / f"case_{eff_date}_{slug}"


def load_manifest(case_dir: str | Path) -> dict[str, Any]:
    """Load integrated/manifest.json if present, else return an empty dict."""
    path = ResearchCase(Path(case_dir)).manifest_path
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def init_case(
    ticker: str,
    *,
    company_name: str = "",
    as_of_date: str | None = None,
    base_dir: str | Path | None = None,
    case_dir: str | Path | None = None,
) -> ResearchCase:
    """Idempotently initialize a standardized research case workspace and its manifest."""
    eff_as_of = as_of_date or shanghai_today_iso()
    target = resolve_case_dir(
        ticker,
        as_of_date=eff_as_of,
        base_dir=base_dir,
        case_dir=case_dir,
    )
    case = ResearchCase(target)
    case.ensure_base_dirs()

    now_iso = datetime.now(UTC).isoformat()
    manifest = load_manifest(target)
    if not manifest:
        manifest = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "created_at": now_iso,
            "subject": {
                "ticker": str(ticker).strip(),
                "name": str(company_name or ticker).strip(),
                "as_of_date": eff_as_of,
            },
            "modules": {},
        }
    else:
        subject = manifest.setdefault("subject", {})
        if ticker and not subject.get("ticker"):
            subject["ticker"] = str(ticker).strip()
        if company_name:
            subject["name"] = str(company_name).strip()
        if as_of_date:
            subject["as_of_date"] = as_of_date
    manifest["updated_at"] = now_iso
    atomic_write_json(case.manifest_path, manifest)
    return case


def record_module_status(
    case_dir: str | Path,
    module_name: str,
    *,
    status: str,
    artifacts: dict[str, str] | None = None,
    summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record an independent module's execution status and artifact paths in manifest.json."""
    case = ResearchCase(Path(case_dir))
    case.integrated_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(case.root)
    now_iso = datetime.now(UTC).isoformat()
    if not manifest:
        manifest = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "created_at": now_iso,
            "subject": {},
            "modules": {},
        }
    modules = manifest.setdefault("modules", {})
    entry: dict[str, Any] = {
        "status": status,
        "updated_at": now_iso,
    }
    if artifacts:
        entry["artifacts"] = dict(artifacts)
    if summary:
        entry["summary"] = dict(summary)
    modules[module_name] = entry
    manifest["updated_at"] = now_iso
    atomic_write_json(case.manifest_path, manifest)
    return manifest
