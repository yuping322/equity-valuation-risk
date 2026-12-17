"""P2.3 Physically Isolated Short-Seller Red-Team & Pre-Mortem Engine.

Enforces strict physical isolation from ``competitive_positioning/`` so the
adversarial short-seller agent forms its bear thesis and pre-mortem scenarios
solely from quantitative filings, forensics, risk monitor, financial quality,
and valuation artifacts—free from confirmation bias.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from equity_valuation_risk.agent_bridge.facts_schema import (
    EvidenceAction,
    FactValidationError,
    SourceTier,
    validate_evidence_tier_for_action,
)
from equity_valuation_risk.deep_research.case import record_module_status

RED_TEAM_PACKET_SCHEMA_VERSION = "red_team_packet/1.0"
RED_TEAM_MEMO_SCHEMA_VERSION = "red_team_memo/1.0"

ALLOWED_RED_TEAM_SUBDIRS: tuple[str, ...] = (
    "raw/evr",
    "raw/forensics",
    "raw/risk_monitor",
    "financial_quality",
    "raw/valuation",
)
FORBIDDEN_RED_TEAM_SUBDIRS: tuple[str, ...] = ("competitive_positioning",)

_READABLE_SUFFIXES = frozenset({".json", ".jsonl", ".md", ".txt"})
_VALID_SEVERITIES = frozenset({"critical", "high", "medium", "low"})
_VALID_PROBABILITY_TIERS = frozenset({"high", "medium", "low"})
_REJECTED_REBUTTAL_STATUSES = frozenset({"unverified", "rejected", "failed", "stale", "disputed"})

# Map common disclosure aliases onto facts_schema.SourceTier while keeping
# Tier 3 media/rumor values intact so validate_evidence_tier_for_action rejects them.
_SOURCE_TIER_ALIASES: dict[str, SourceTier] = {
    "official_filing": SourceTier.OFFICIAL_FILING,
    "exchange_disclosure": SourceTier.OFFICIAL_FILING,
    "official_company": SourceTier.OFFICIAL_FILING,
    "regulator": SourceTier.OFFICIAL_FILING,
    "audited_filing": SourceTier.OFFICIAL_FILING,
    "industry_authority": SourceTier.INDUSTRY_AUTHORITY,
    "industry_association": SourceTier.INDUSTRY_AUTHORITY,
    "tier1_financial_media": SourceTier.TIER1_FINANCIAL_MEDIA,
    "unverified_rumor": SourceTier.UNVERIFIED_RUMOR,
}


class RedTeamIsolationError(PermissionError):
    """Raised when a red-team read attempts to access a forbidden or non-allowlisted path."""


def assert_red_team_path_allowed(case_dir: str | Path, target_path: str | Path) -> Path:
    """Verify that ``target_path`` lies strictly inside an allowlisted red-team subdirectory.

    Explicitly blocks ``competitive_positioning/`` (including via path traversal or
    symlinks) and any path outside ``ALLOWED_RED_TEAM_SUBDIRS``.
    """
    case_root = Path(case_dir).expanduser().resolve(strict=False)
    candidate = Path(target_path)
    if not candidate.is_absolute():
        candidate = case_root / candidate
    resolved = candidate.resolve(strict=False)

    try:
        rel = resolved.relative_to(case_root)
    except ValueError as exc:
        raise RedTeamIsolationError(
            f"Red-team path '{target_path}' escapes case directory '{case_root}'."
        ) from exc

    rel_parts = rel.parts
    for forbidden in FORBIDDEN_RED_TEAM_SUBDIRS:
        if forbidden in rel_parts:
            raise RedTeamIsolationError(
                f"Physical isolation violation: red-team engine is forbidden from reading "
                f"'{forbidden}/' (requested: '{rel.as_posix()}')."
            )

    rel_posix = rel.as_posix()
    for allowed in ALLOWED_RED_TEAM_SUBDIRS:
        if rel_posix == allowed or rel_posix.startswith(f"{allowed}/"):
            return resolved

    raise RedTeamIsolationError(
        f"Physical isolation violation: path '{rel_posix}' is outside allowlisted "
        f"red-team directories {ALLOWED_RED_TEAM_SUBDIRS}."
    )


def _read_allowed_file(case_root: Path, file_path: Path) -> Any:
    """Validate path against the isolation guard and parse its content."""
    safe_path = assert_red_team_path_allowed(case_root, file_path)
    raw_text = safe_path.read_text(encoding="utf-8")
    suffix = safe_path.suffix.lower()
    if suffix == ".json":
        try:
            return json.loads(raw_text)
        except json.JSONDecodeError:
            return {"_parse_error": "invalid_json", "raw_text": raw_text}
    if suffix == ".jsonl":
        records: list[Any] = []
        for line in raw_text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                records.append(json.loads(stripped))
            except json.JSONDecodeError:
                records.append({"_parse_error": "invalid_jsonl_line", "raw_text": stripped})
        return records
    return raw_text


def scaffold_red_team_packet(
    case_dir: str | Path,
    *,
    write_packet: bool = True,
) -> dict[str, Any]:
    """Assemble a physically isolated input packet for the short-seller red-team engine.

    Reads ONLY from ``raw/evr/``, ``raw/forensics/``, ``raw/risk_monitor/``,
    ``financial_quality/``, and ``raw/valuation/``. Never inspects or reads
    ``competitive_positioning/``.
    """
    case_root = Path(case_dir).expanduser().resolve(strict=False)
    sources: dict[str, dict[str, Any]] = {}
    included_files: list[str] = []
    missing_subdirs: list[str] = []

    for subdir in ALLOWED_RED_TEAM_SUBDIRS:
        subdir_path = assert_red_team_path_allowed(case_root, case_root / subdir)
        if not subdir_path.is_dir():
            sources[subdir] = {}
            missing_subdirs.append(subdir)
            continue

        bucket: dict[str, Any] = {}
        file_candidates = sorted(
            p for p in subdir_path.rglob("*") if p.is_file() and p.suffix.lower() in _READABLE_SUFFIXES
        )
        if not file_candidates:
            missing_subdirs.append(subdir)
        for file_path in file_candidates:
            # Re-verify every resolved file path (blocks symlinks pointing into competitive_positioning/)
            safe_path = assert_red_team_path_allowed(case_root, file_path)
            rel_to_case = safe_path.relative_to(case_root).as_posix()
            rel_to_subdir = safe_path.relative_to(subdir_path).as_posix()
            bucket[rel_to_subdir] = _read_allowed_file(case_root, safe_path)
            included_files.append(rel_to_case)
        sources[subdir] = bucket

    packet: dict[str, Any] = {
        "schema_version": RED_TEAM_PACKET_SCHEMA_VERSION,
        "case_dir": str(case_root),
        "isolation_policy": {
            "allowed_subdirs": list(ALLOWED_RED_TEAM_SUBDIRS),
            "forbidden_subdirs": list(FORBIDDEN_RED_TEAM_SUBDIRS),
            "competitive_positioning_excluded": True,
        },
        "included_files": included_files,
        "missing_subdirs": missing_subdirs,
        "sources": sources,
    }

    if write_packet:
        red_team_dir = case_root / "red_team"
        red_team_dir.mkdir(parents=True, exist_ok=True)
        packet_path = red_team_dir / "input_packet.json"
        packet_path.write_text(
            json.dumps(packet, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        packet["packet_path"] = str(packet_path)

    return packet


def _default_red_team_memo(ticker: str, company_name: str, as_of_date: str) -> dict[str, Any]:
    return {
        "schema_version": RED_TEAM_MEMO_SCHEMA_VERSION,
        "subject": {
            "ticker": ticker,
            "name": company_name or ticker,
            "as_of_date": as_of_date,
        },
        "isolation_attestation": {
            "allowed_input_dirs": list(ALLOWED_RED_TEAM_SUBDIRS),
            "competitive_positioning_accessed": False,
        },
        "market_bear_thesis": {
            "headline": f"待基于孤立财务与风险数据补充 {company_name or ticker} 的核心空头论点",
            "core_arguments": [
                "核查利润与经营现金流背离、应收/存货膨胀及表外负债风险",
                "核查高估值隐含增速与周期/资本开支拐点不匹配风险",
            ],
            "valuation_implied_risks": [],
            "consensus_blind_spots": [],
        },
        "pre_mortem_scenarios": [
            {
                "id": "PM-01",
                "title": "盈利质量失真与现金流断层导致估值体系崩塌",
                "probability_tier": "medium",
                "causal_chain": [
                    "应收账款与存货增速持续高于营收，应计项占比恶化",
                    "经营现金流净额连续低于归母净利润，渠道压货或信用宽松暴露",
                    "资产减值集中计提引发业绩变脸与戴维斯双杀",
                ],
                "estimated_downside_pct": -45.0,
                "severity": "critical",
                "leading_indicators": [
                    "OCF / 归母净利润连续两期 < 0.7",
                    "应收账款周转天数同比上升 > 15 天",
                ],
            },
            {
                "id": "PM-02",
                "title": "行业需求下修叠加价格战压缩毛利率与 ROIC",
                "probability_tier": "medium",
                "causal_chain": [
                    "下游资本开支放缓或产能过剩触发产品降价",
                    "固定成本摊销刚性导致毛利率与营业利润率大幅回撤",
                    "市场下修长期盈利中枢，估值倍数向周期股收敛",
                ],
                "estimated_downside_pct": -35.0,
                "severity": "high",
                "leading_indicators": [
                    "单季毛利率同比下降 >= 300 bps",
                    "存货周转天数创近 3 年新高",
                ],
            },
            {
                "id": "PM-03",
                "title": "资本开支错配、债务再融资或治理事件触发永久资本损失",
                "probability_tier": "low",
                "causal_chain": [
                    "逆周期激进扩产或高溢价并购推升有息负债与商誉",
                    "自由现金流转负并叠加控股股东质押/关联交易/监管问询",
                    "风险溢价飙升，股权价值出现不可逆折价",
                ],
                "estimated_downside_pct": -30.0,
                "severity": "medium",
                "leading_indicators": [
                    "净负债 / EBITDA 突破 3.0x",
                    "交易所问询函或重大担保/质押预警",
                ],
            },
        ],
        "kill_criteria": [
            {
                "id": "KC-01",
                "metric": "OCF / Net Income (TTM)",
                "threshold": "< 0.65 for 2 consecutive reporting periods",
                "data_source": "official_filing",
                "action_on_breach": "EXIT",
            },
            {
                "id": "KC-02",
                "metric": "Gross Margin YoY Change",
                "threshold": "<= -400 bps without offsetting volume-driven ROIC expansion",
                "data_source": "official_filing",
                "action_on_breach": "DOWNGRADE_TO_WATCH",
            },
            {
                "id": "KC-03",
                "metric": "Audit Opinion / Regulatory Enforcement",
                "threshold": "Non-standard audit opinion or formal regulatory investigation",
                "data_source": "exchange_disclosure",
                "action_on_breach": "EXIT",
            },
            {
                "id": "KC-04",
                "metric": "Interest-Bearing Debt / Cash & Short-Term Coverage",
                "threshold": "Short-term debt exceeds unrestricted cash and FCF turns negative",
                "data_source": "official_filing",
                "action_on_breach": "EXIT",
            },
        ],
        "rebuttals": [],
    }


def scaffold_red_team_memo(
    case_dir: str | Path,
    *,
    ticker: str,
    company_name: str = "",
    as_of_date: str | None = None,
    overwrite: bool = False,
) -> Path:
    """Create ``red_team/memo.json`` scaffold inside ``case_dir`` and return its path."""
    case_root = Path(case_dir).expanduser()
    red_team_dir = case_root / "red_team"
    red_team_dir.mkdir(parents=True, exist_ok=True)
    memo_path = red_team_dir / "memo.json"

    eff_as_of = as_of_date or date.today().isoformat()
    clean_ticker = str(ticker).strip()
    clean_name = str(company_name or clean_ticker).strip()

    if overwrite or not memo_path.exists():
        payload = _default_red_team_memo(clean_ticker, clean_name, eff_as_of)
        memo_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    record_module_status(
        case_root,
        "red_team",
        status="scaffolded",
        artifacts={"memo": str(memo_path)},
        summary={"ticker": clean_ticker, "as_of_date": eff_as_of},
    )
    return memo_path


def _resolve_source_tier(raw_tier: Any) -> SourceTier | None:
    """Resolve a raw tier string or SourceTier enum to ``facts_schema.SourceTier``."""
    if isinstance(raw_tier, SourceTier):
        return raw_tier
    if not isinstance(raw_tier, str):
        return None
    normalized = raw_tier.strip().lower()
    if normalized in _SOURCE_TIER_ALIASES:
        return _SOURCE_TIER_ALIASES[normalized]
    try:
        return SourceTier(normalized)
    except ValueError:
        return None


def _extract_rebuttal_evidence_tiers(rebuttal: dict[str, Any]) -> list[str]:
    """Extract raw source tier strings from a rebuttal record."""
    tiers: list[str] = []
    evidence_items = rebuttal.get("evidence") or rebuttal.get("supporting_evidence") or []
    if isinstance(evidence_items, list):
        for item in evidence_items:
            if isinstance(item, dict):
                raw = item.get("source_tier") or item.get("tier") or item.get("source_type")
                if raw is not None:
                    tiers.append(str(raw))
    direct_tier = rebuttal.get("source_tier") or rebuttal.get("tier")
    if direct_tier is not None:
        tiers.append(str(direct_tier))
    return tiers


def _validate_rebuttal_evidence(
    scenario_id: str,
    rebuttals_for_scenario: list[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]]]:
    """Verify at least one rebuttal carries Tier 1/2 authoritative evidence via facts_schema."""
    issues: list[dict[str, Any]] = []
    if not rebuttals_for_scenario:
        issues.append(
            {
                "code": "missing_rebuttal",
                "scenario_id": scenario_id,
                "message": f"Scenario '{scenario_id}' has no rebuttal.",
            }
        )
        return False, issues

    for idx, rebuttal in enumerate(rebuttals_for_scenario):
        status = str(rebuttal.get("status", "active")).strip().lower()
        if status in _REJECTED_REBUTTAL_STATUSES:
            issues.append(
                {
                    "code": "rebuttal_not_verified",
                    "scenario_id": scenario_id,
                    "message": f"Rebuttal #{idx + 1} for '{scenario_id}' has non-passing status '{status}'.",
                }
            )
            continue

        argument = (
            rebuttal.get("rebuttal")
            or rebuttal.get("argument")
            or rebuttal.get("rationale")
            or rebuttal.get("summary")
            or ""
        )
        if not isinstance(argument, str) or not argument.strip():
            issues.append(
                {
                    "code": "empty_rebuttal_argument",
                    "scenario_id": scenario_id,
                    "message": f"Rebuttal #{idx + 1} for '{scenario_id}' is missing substantive argument text.",
                }
            )
            continue

        raw_tiers = _extract_rebuttal_evidence_tiers(rebuttal)
        if not raw_tiers:
            issues.append(
                {
                    "code": "missing_rebuttal_evidence_tier",
                    "scenario_id": scenario_id,
                    "message": f"Rebuttal #{idx + 1} for '{scenario_id}' does not cite any source_tier.",
                }
            )
            continue

        has_authoritative_tier = False
        for raw_tier in raw_tiers:
            resolved_tier = _resolve_source_tier(raw_tier)
            if resolved_tier is None:
                issues.append(
                    {
                        "code": "unknown_source_tier",
                        "scenario_id": scenario_id,
                        "message": f"Unrecognized source_tier '{raw_tier}' in rebuttal for '{scenario_id}'.",
                    }
                )
                continue
            try:
                # Reuses facts_schema T1/T2 gate: allows OFFICIAL_FILING (T1) and
                # INDUSTRY_AUTHORITY (T2), rejects TIER1_FINANCIAL_MEDIA / UNVERIFIED_RUMOR (T3).
                validate_evidence_tier_for_action(
                    resolved_tier,
                    EvidenceAction.COMPETITIVE_ASSUMPTION,
                )
                has_authoritative_tier = True
                break
            except FactValidationError as exc:
                issues.append(
                    {
                        "code": "insufficient_evidence_tier",
                        "scenario_id": scenario_id,
                        "source_tier": raw_tier,
                        "message": (
                            f"Rebuttal for '{scenario_id}' rejected by Tier 1/2 evidence gate: {exc}"
                        ),
                    }
                )

        if has_authoritative_tier:
            return True, []

    return False, issues


def adjudicate_red_team(memo: dict[str, Any]) -> dict[str, Any]:
    """Adjudicate a red-team memo and enforce Tier 1/2 rebuttal gates for BUY eligibility.

    Rules:
    - Physical isolation breach (``competitive_positioning_accessed == True``) -> ``AVOID``.
    - Any unrebutted ``critical`` scenario -> ``buy_allowed=False``, ``recommended_cap_rating="AVOID"``.
    - Any unrebutted ``high`` scenario (or structural incompleteness) ->
      ``buy_allowed=False``, ``recommended_cap_rating="WATCH"``.
    - All ``critical`` and ``high`` scenarios rebutted with Tier 1/2 evidence
      (``official_filing`` / ``exchange_disclosure`` / ``industry_authority`` validated via
      ``facts_schema.validate_evidence_tier_for_action``) and complete schema ->
      ``buy_allowed=True``, ``recommended_cap_rating="BUY"``.
    """
    issues: list[dict[str, Any]] = []
    isolation_breach = False

    if not isinstance(memo, dict):
        return {
            "buy_allowed": False,
            "unrebutted_critical": [],
            "unrebutted_high": [],
            "recommended_cap_rating": "AVOID",
            "issues": [{"code": "invalid_memo", "message": "Red-team memo must be a JSON object."}],
        }

    isolation = memo.get("isolation_attestation")
    if isinstance(isolation, dict) and isolation.get("competitive_positioning_accessed") is True:
        isolation_breach = True
        issues.append(
            {
                "code": "isolation_violation",
                "message": "Red-team memo indicates competitive_positioning/ was accessed.",
            }
        )

    # Check market_bear_thesis
    bear_thesis = memo.get("market_bear_thesis")
    has_bear_thesis = False
    if isinstance(bear_thesis, str) and bear_thesis.strip():
        has_bear_thesis = True
    elif isinstance(bear_thesis, dict):
        headline = str(bear_thesis.get("headline") or "").strip()
        args = bear_thesis.get("core_arguments") or []
        has_bear_thesis = bool(headline or (isinstance(args, list) and any(str(a).strip() for a in args)))
    if not has_bear_thesis:
        issues.append(
            {
                "code": "missing_market_bear_thesis",
                "message": "Red-team memo must include a non-empty market_bear_thesis.",
            }
        )

    # Check kill_criteria (3-5 observable metrics)
    raw_kill = memo.get("kill_criteria")
    kill_criteria = raw_kill if isinstance(raw_kill, list) else []
    if len(kill_criteria) < 3 or len(kill_criteria) > 5:
        issues.append(
            {
                "code": "invalid_kill_criteria_count",
                "message": f"kill_criteria must contain 3 to 5 observable metrics (got {len(kill_criteria)}).",
            }
        )

    # Check pre_mortem_scenarios (>= 3)
    raw_scenarios = memo.get("pre_mortem_scenarios")
    scenarios = raw_scenarios if isinstance(raw_scenarios, list) else []
    if len(scenarios) < 3:
        issues.append(
            {
                "code": "insufficient_pre_mortem_scenarios",
                "message": f"pre_mortem_scenarios must contain at least 3 scenarios (got {len(scenarios)}).",
            }
        )

    # Index rebuttals by scenario_id
    raw_rebuttals = memo.get("rebuttals")
    rebuttals_list = raw_rebuttals if isinstance(raw_rebuttals, list) else []
    rebuttals_by_scenario: dict[str, list[dict[str, Any]]] = {}
    for item in rebuttals_list:
        if isinstance(item, dict):
            sid = str(item.get("scenario_id") or "").strip()
            if sid:
                rebuttals_by_scenario.setdefault(sid, []).append(item)

    unrebutted_critical: list[str] = []
    unrebutted_high: list[str] = []
    rebutted_scenarios: list[str] = []
    structural_ok = has_bear_thesis and (3 <= len(kill_criteria) <= 5) and (len(scenarios) >= 3)

    for idx, scenario in enumerate(scenarios):
        if not isinstance(scenario, dict):
            structural_ok = False
            issues.append(
                {
                    "code": "invalid_scenario_entry",
                    "message": f"pre_mortem_scenarios[{idx}] must be an object.",
                }
            )
            continue

        sid = str(scenario.get("id") or f"PM-{idx + 1:02d}").strip()
        severity = str(scenario.get("severity") or "").strip().lower()
        prob_tier = str(scenario.get("probability_tier") or "").strip().lower()
        causal_chain = scenario.get("causal_chain")
        downside = scenario.get("estimated_downside_pct")

        if severity not in _VALID_SEVERITIES:
            structural_ok = False
            issues.append(
                {
                    "code": "invalid_scenario_severity",
                    "scenario_id": sid,
                    "message": f"Scenario '{sid}' has invalid severity '{severity}'.",
                }
            )
        if prob_tier not in _VALID_PROBABILITY_TIERS:
            structural_ok = False
            issues.append(
                {
                    "code": "invalid_probability_tier",
                    "scenario_id": sid,
                    "message": f"Scenario '{sid}' has invalid probability_tier '{prob_tier}'.",
                }
            )
        if not causal_chain or (isinstance(causal_chain, list) and not any(str(x).strip() for x in causal_chain)):
            structural_ok = False
            issues.append(
                {
                    "code": "missing_causal_chain",
                    "scenario_id": sid,
                    "message": f"Scenario '{sid}' is missing a non-empty causal_chain.",
                }
            )
        if isinstance(downside, bool) or not isinstance(downside, (int, float)):
            structural_ok = False
            issues.append(
                {
                    "code": "missing_estimated_downside_pct",
                    "scenario_id": sid,
                    "message": f"Scenario '{sid}' must specify a numeric estimated_downside_pct.",
                }
            )

        if severity in {"critical", "high"}:
            rebutted, rebuttal_issues = _validate_rebuttal_evidence(
                sid,
                rebuttals_by_scenario.get(sid, []),
            )
            if rebutted:
                rebutted_scenarios.append(sid)
            else:
                issues.extend(rebuttal_issues)
                if severity == "critical":
                    unrebutted_critical.append(sid)
                else:
                    unrebutted_high.append(sid)

    if isolation_breach or unrebutted_critical:
        buy_allowed = False
        recommended_cap_rating = "AVOID"
    elif unrebutted_high or not structural_ok:
        buy_allowed = False
        recommended_cap_rating = "WATCH"
    else:
        buy_allowed = True
        recommended_cap_rating = "BUY"

    return {
        "buy_allowed": buy_allowed,
        "unrebutted_critical": unrebutted_critical,
        "unrebutted_high": unrebutted_high,
        "recommended_cap_rating": recommended_cap_rating,
        "issues": issues,
        "scenario_count": len(scenarios),
        "kill_criteria_count": len(kill_criteria),
        "rebutted_scenarios": rebutted_scenarios,
    }

# ==========================================================================
# Report-Audit Disjoint API (merged alongside v3.1)
# ==========================================================================

"""Physically isolated Red-Team adversarial challenge contract and IC rating gate.

This module intentionally has ZERO imports from ``deep_research.cpe`` so the adversarial
review track remains structurally decoupled from the bullish competitive-positioning thesis.
"""


from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from equity_valuation_risk.deep_research.source_authority import (
    SourceAuthorityTier,
    classify_source_url,
)

MANDATORY_RED_TEAM_DIMENSIONS: tuple[str, ...] = (
    "single_quarter_deterioration",
    "consensus_miss",
    "policy_tax_tariff_cliff",
    "drawdown_rationale",
)

_ACTIONABLE_BULL_RATINGS: frozenset[str] = frozenset(
    {"BUY", "STRONG BUY", "STRONG_BUY", "ACCUMULATE", "OUTPERFORM", "OVERWEIGHT"}
)


@dataclass(frozen=True)
class RedTeamChallenge:
    """Single adversarial challenge raised by the isolated Red-Team track."""

    dimension: str
    severity: str  # "critical" | "high" | "medium" | "low"
    thesis_breaker: str
    evidence_urls: tuple[str, ...] = ()
    rebuttal: str = ""
    rebuttal_evidence_urls: tuple[str, ...] = ()
    resolved: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "severity": self.severity,
            "thesis_breaker": self.thesis_breaker,
            "evidence_urls": list(self.evidence_urls),
            "rebuttal": self.rebuttal,
            "rebuttal_evidence_urls": list(self.rebuttal_evidence_urls),
            "resolved": self.resolved,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RedTeamChallenge:
        return cls(
            dimension=str(data.get("dimension") or "").strip().lower(),
            severity=str(data.get("severity") or "medium").strip().lower(),
            thesis_breaker=str(data.get("thesis_breaker") or "").strip(),
            evidence_urls=tuple(
                str(u).strip() for u in (data.get("evidence_urls") or []) if str(u).strip()
            ),
            rebuttal=str(data.get("rebuttal") or "").strip(),
            rebuttal_evidence_urls=tuple(
                str(u).strip()
                for u in (data.get("rebuttal_evidence_urls") or [])
                if str(u).strip()
            ),
            resolved=bool(data.get("resolved", False)),
        )


@dataclass(frozen=True)
class RedTeamMemo:
    """Structured output of the isolated Red-Team adversarial review."""

    symbol: str
    as_of_date: str
    challenges: tuple[RedTeamChallenge, ...] = ()
    summary: str = ""
    created_by: str = "independent_red_team"
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "symbol": self.symbol,
            "as_of_date": self.as_of_date,
            "created_by": self.created_by,
            "summary": self.summary,
            "challenges": [c.to_dict() for c in self.challenges],
        }
        if self.extra:
            payload["extra"] = dict(self.extra)
        return payload

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RedTeamMemo:
        raw_challenges = data.get("challenges") or []
        challenges = tuple(
            RedTeamChallenge.from_mapping(item)
            for item in raw_challenges
            if isinstance(item, Mapping)
        )
        return cls(
            symbol=str(data.get("symbol") or "").strip(),
            as_of_date=str(data.get("as_of_date") or "").strip(),
            challenges=challenges,
            summary=str(data.get("summary") or "").strip(),
            created_by=str(data.get("created_by") or "independent_red_team").strip(),
        )


def _has_tier1_evidence(urls: Sequence[str]) -> bool:
    for url in urls:
        if classify_source_url(url).tier == SourceAuthorityTier.TIER_1_PRIMARY:
            return True
    return False


def evaluate_red_team_gate(
    memo: RedTeamMemo | Mapping[str, Any] | None,
    *,
    proposed_rating: str,
    quarterly_alerts: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Gate bullish IC ratings against mandatory Red-Team coverage and Tier-1 rebuttals."""
    norm_rating = str(proposed_rating or "").strip().upper()
    is_bull_call = norm_rating in _ACTIONABLE_BULL_RATINGS

    if memo is None:
        if is_bull_call:
            return {
                "gate_passed": False,
                "proposed_rating": norm_rating,
                "effective_rating_cap": "WATCH",
                "missing_dimensions": list(MANDATORY_RED_TEAM_DIMENSIONS),
                "unresolved_high_challenges": [],
                "blocking_reasons": [
                    f"Actionable bullish rating ({norm_rating}) requires an independent Red-Team memo."
                ],
            }
        return {
            "gate_passed": True,
            "proposed_rating": norm_rating,
            "effective_rating_cap": norm_rating or "WATCH",
            "missing_dimensions": [],
            "unresolved_high_challenges": [],
            "blocking_reasons": [],
        }

    resolved_memo = memo if isinstance(memo, RedTeamMemo) else RedTeamMemo.from_mapping(memo)
    covered_dims = {c.dimension for c in resolved_memo.challenges if c.dimension}
    missing_dims = [d for d in MANDATORY_RED_TEAM_DIMENSIONS if d not in covered_dims]

    blocking_reasons: list[str] = []
    unresolved_high: list[dict[str, Any]] = []

    if is_bull_call and missing_dims:
        blocking_reasons.append(
            "Red-Team memo missing mandatory adversarial dimensions: "
            + ", ".join(missing_dims)
        )

    for ch in resolved_memo.challenges:
        if ch.severity in {"high", "critical"}:
            has_t1 = _has_tier1_evidence(ch.rebuttal_evidence_urls)
            if not (ch.resolved and ch.rebuttal and has_t1):
                reason = (
                    f"[{ch.dimension}] {ch.severity.upper()} challenge lacks "
                    + (
                        "Tier-1 primary rebuttal evidence"
                        if (ch.resolved and ch.rebuttal and not has_t1)
                        else "a resolved rebuttal with Tier-1 primary evidence"
                    )
                )
                unresolved_high.append(
                    {
                        "dimension": ch.dimension,
                        "severity": ch.severity,
                        "thesis_breaker": ch.thesis_breaker,
                        "reason": reason,
                    }
                )
                if is_bull_call:
                    blocking_reasons.append(reason)

    # Ensure high-severity quarterly drift alerts cannot be silently ignored
    high_q_alerts = [
        a for a in quarterly_alerts if str(a.get("severity") or "").lower() in {"high", "critical"}
    ]
    if is_bull_call and high_q_alerts:
        sq_challenges = [
            c for c in resolved_memo.challenges if c.dimension == "single_quarter_deterioration"
        ]
        if not sq_challenges:
            blocking_reasons.append(
                "High-severity single-quarter drift alert detected without a corresponding "
                "'single_quarter_deterioration' Red-Team evaluation."
            )

    gate_passed = len(blocking_reasons) == 0
    return {
        "gate_passed": gate_passed,
        "proposed_rating": norm_rating,
        "effective_rating_cap": norm_rating if gate_passed else "HOLD",
        "missing_dimensions": missing_dims,
        "unresolved_high_challenges": unresolved_high,
        "blocking_reasons": blocking_reasons,
    }
