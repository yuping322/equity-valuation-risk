"""Deep Research QA — evidence-chain, contract, and cross-engine consistency auditor.

Migrated from lixinger-openapi deep-research plugin (v0.3), with merge-conflict
bugs repaired, package-relative resource loading via ``common.paths``, and
Phase 2 cross-engine checks against EVR ``FundamentalVerdict``.
"""

from __future__ import annotations

import math

from collections.abc import Sequence

from equity_valuation_risk.common.paths import (
    deep_research_contracts_dir,
    deep_research_rules_dir,
)
from equity_valuation_risk.deep_research.case import ResearchCase, record_module_status
from equity_valuation_risk.deep_research.red_team import evaluate_red_team_gate
from equity_valuation_risk.deep_research.source_authority import (
    audit_case_sources,
    extract_urls_from_sources,
)

import argparse
import json

from equity_valuation_risk.common.numerics import first_finite
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from equity_valuation_risk.common.numerics import atomic_write_json, safe_int, strict_json_dumps

_COMMON_NAME_TICKER_MAP = {
    "宁德时代": "300750",
    "贵州茅台": "600519",
    "比亚迪": "002594",
    "中国平安": "601318",
    "招商银行": "600036",
    "腾讯控股": "00700",
    "阿里巴巴": "BABA",
}
_COMPANY_SUFFIX_PATTERN = re.compile(
    r"(?:股份有限公司|集团股份有限公司|集团有限公司|控股有限公司|控股集团|有限公司|股份公司|集团|公司)$"
)
_WS_PATTERN = re.compile(r"\s+")

EXPECTED_SCORE_KEYS = {
    "earnings_quality",
    "accrual_quality",
    "cash_quality",
    "balance_sheet_quality",
    "governance_quality",
    "overall",
}
VALID_GRADES = {"A", "B", "C", "D"}
VALID_POSITIONS = {"leader", "challenger", "niche", "follower"}
VALID_MOAT_STRENGTHS = {"wide", "narrow", "none"}
VALID_MOAT_TRENDS = {"widening", "stable", "narrowing"}
VALID_CLAIM_DIRECTIONS = {"advantage", "disadvantage", "neutral"}
VALID_CLAIM_SEVERITIES = {"high", "medium", "low"}
VALID_CLAIM_STATUSES = {"confirmed", "tentative", "disputed", "stale"}
VALID_PD_DIRECTIONS = {"premium", "discount", "fair"}
VALID_SOURCE_TYPES = {
    "official_company",
    "regulator",
    "industry_association",
    "structured_data",
    "reputable_media",
}
AUTHORITATIVE_SOURCE_TYPES = {"official_company", "regulator", "industry_association"}
AUTHORITATIVE_SOURCE_KEYWORDS = (
    "证监会",
    "交易所",
    "国家统计局",
    "财政部",
    "发改委",
    "银保监",
    "央行",
    "公司公告",
    "annual report",
    "10-k",
    "10-q",
    "sec",
    "csrc",
    "hkex",
    "sse",
    "szse",
)

NUMERIC_PATTERN = re.compile(r"[-+]?\d+(?:[.,]\d+)?(?:%|倍|bp|bps|亿元|万元|万|亿)?")
KEYWORD_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_/-]{1,}|[\u4e00-\u9fff]{2,}")


FQE_CONTRACT_PATH = deep_research_contracts_dir() / "fqe-output-contract.json"
CPE_CONTRACT_PATH = deep_research_contracts_dir() / "cpe-output-contract.json"
FQE_RULES_PATH = deep_research_rules_dir() / "fqe_mvp_rules.json"

@dataclass
class Issue:
    severity: str  # Critical | Warning | Info
    location: str
    description: str
    impact: str
    suggested_fix: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "severity": self.severity,
            "location": self.location,
            "description": self.description,
            "impact": self.impact,
            "suggested_fix": self.suggested_fix,
        }


def _new_constraint_coverage() -> Dict[str, Any]:
    return {"evaluated": 0, "passed": 0, "by_rule": {}}


def _record_constraint(
    coverage: Optional[Dict[str, Any]], rule: str, passed: bool
) -> None:
    if coverage is None:
        return
    coverage["evaluated"] = coverage.get("evaluated", 0) + 1
    if passed:
        coverage["passed"] = coverage.get("passed", 0) + 1
    by_rule = coverage.setdefault("by_rule", {})
    stat = by_rule.setdefault(rule, {"evaluated": 0, "passed": 0})
    stat["evaluated"] += 1
    if passed:
        stat["passed"] += 1


def _is_authoritative_source(ev: Dict[str, Any]) -> bool:
    if ev.get("source_type") in AUTHORITATIVE_SOURCE_TYPES:
        return True
    source = str(ev.get("source") or "").lower()
    return any(k in source for k in AUTHORITATIVE_SOURCE_KEYWORDS)


def _extract_numeric_keyword_fragments(text: str) -> Set[Tuple[str, str]]:
    fragments: Set[Tuple[str, str]] = set()
    if not text:
        return fragments
    keyword_matches = list(KEYWORD_PATTERN.finditer(text))
    for n in NUMERIC_PATTERN.finditer(text):
        num = n.group(0).replace(",", "").strip().lower()
        if not num:
            continue
        anchor = n.start()
        nearest_kw = ""
        best_dist = None
        for kw in keyword_matches:
            dist = min(abs(anchor - kw.start()), abs(anchor - kw.end()))
            if best_dist is None or dist < best_dist:
                best_dist = dist
                nearest_kw = kw.group(0).lower()
        if nearest_kw:
            fragments.add((num, nearest_kw))
    return fragments


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_semver(version: Any) -> Optional[Tuple[int, int, int]]:
    if not isinstance(version, str):
        return None
    m = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)\s*$", version)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _get_version(
    obj: Dict[str, Any], keys: Tuple[str, ...], default: Optional[str] = None
) -> Optional[str]:
    for k in keys:
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return default


def _compare_versions(left: Optional[str], right: Optional[str]) -> Optional[int]:
    left_sem = _parse_semver(left)
    right_sem = _parse_semver(right)
    if left_sem is None or right_sem is None:
        return None
    if left_sem < right_sem:
        return -1
    if left_sem > right_sem:
        return 1
    return 0
def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (ValueError, TypeError):
        return None


def _read_evidence_ids(path: Path) -> Tuple[Set[str], List[Issue]]:
    ids: Set[str] = set()
    issues: List[Issue] = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            issues.append(
                Issue(
                    severity="Warning",
                    location=f"{path}:{line_no}",
                    description=f"evidence.jsonl 第 {line_no} 行解析失败：{type(e).__name__}: {e}",
                    impact="证据 ID 无法读取，可能影响证据链校验",
                    suggested_fix="检查该行 JSON 格式是否正确",
                )
            )
            continue
        if "id" in obj:
            ids.add(str(obj["id"]))
    return ids, issues


# ---------------------------------------------------------------------------
# FQE checks
# ---------------------------------------------------------------------------


def _check_required_files(case_dir: Path) -> Tuple[List[Issue], Dict[str, Path]]:
    issues: List[Issue] = []
    paths = {
        "normalized_financial_facts": case_dir / "normalized" / "financial_facts.json",
        "normalized_evidence": case_dir / "normalized" / "evidence.jsonl",
        "fq_adjustments": case_dir / "financial_quality" / "adjustments.json",
        "fq_red_flags": case_dir / "financial_quality" / "red_flags.json",
        "fq_verdict": case_dir / "financial_quality" / "verdict.json",
    }
    for k, p in paths.items():
        if not p.exists():
            issues.append(
                Issue(
                    severity="Critical",
                    location=str(p),
                    description=f"缺少必需输出文件：{k}",
                    impact="无法复盘/回归测试/下游消费该 case 的中间产物",
                    suggested_fix="重新运行引擎脚本生成该文件，或修复输出路径约定",
                )
            )
    return issues, paths


def _check_bridge(
    adjustments: Dict[str, Any], verdict: Dict[str, Any], case_dir: Path
) -> List[Issue]:
    issues: List[Issue] = []
    a_rep = adjustments.get("reported_net_income")
    a_adj = adjustments.get("adjusted_net_income")
    v_rep = verdict.get("normalized_earnings", {}).get("reported_net_income")
    v_adj = verdict.get("normalized_earnings", {}).get("adjusted_net_income")
    if a_rep != v_rep or a_adj != v_adj:
        issues.append(
            Issue(
                severity="Critical",
                location=str(case_dir / "financial_quality"),
                description=(
                    f"normalized earnings 桥接口径不一致：adjustments.json "
                    f"(reported={a_rep}, adjusted={a_adj}) vs verdict.json "
                    f"(reported={v_rep}, adjusted={v_adj})"
                ),
                impact="下游读取时无法确定真实的 normalized earnings 口径",
                suggested_fix="确保 verdict.json 直接引用 adjustments.json 的 reported/adjusted 值或同源计算",
            )
        )
    return issues


def _check_scores(verdict: Dict[str, Any], case_dir: Path) -> List[Issue]:
    issues: List[Issue] = []
    scores = verdict.get("scores")
    verdict_block = verdict.get("verdict") or {}
    loc = str(case_dir / "financial_quality" / "verdict.json")

    if not isinstance(scores, dict):
        issues.append(
            Issue(
                severity="Critical",
                location=loc,
                description="verdict.json 缺少 scores 字段或类型错误",
                impact="下游无法读取各维度评分",
                suggested_fix="重新运行 fqe_mvp.py 生成 verdict.json",
            )
        )
        return issues

    missing_keys = EXPECTED_SCORE_KEYS - set(scores.keys())
    if missing_keys:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description=f"scores 缺少字段：{sorted(missing_keys)}",
                impact="评分维度不完整，可能是旧版本引擎输出",
                suggested_fix="升级到最新 fqe_mvp.py（v0.3+）重新生成",
            )
        )

    for k, v in scores.items():
        numeric_v = _safe_float(v)
        if numeric_v is None:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"scores.{k}={v} 类型转换失败",
                    impact="评分值无法解析为数值，可能影响 grade 计算",
                    suggested_fix="检查对应维度的计算逻辑，确保输出为数值类型",
                )
            )
        elif not (0.0 <= numeric_v <= 1.0):
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"scores.{k}={v} 超出 [0,1] 范围或类型错误",
                    impact="评分异常，可能影响 grade 计算",
                    suggested_fix="检查对应维度的计算逻辑",
                )
            )

    from equity_valuation_risk.common.numerics import finite_float as _ff_qa

    overall = _ff_qa(scores.get("overall"))
    grade = verdict_block.get("grade")
    if overall is not None and grade is not None:
        if grade not in VALID_GRADES:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"verdict.grade={grade!r} 不在合法值 {VALID_GRADES} 内",
                    impact="grade 字段异常，下游分级逻辑可能出错",
                    suggested_fix="检查 _grade_from_overall 函数",
                )
            )
        else:
            expected_grade = (
                "A"
                if overall >= 0.80
                else "B"
                if overall >= 0.65
                else "C"
                if overall >= 0.45
                else "D"
            )
            if grade != expected_grade:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=loc,
                        description=f"overall={overall:.4f} 对应期望 grade={expected_grade}，但实际 grade={grade}",
                        impact="grade 与 overall 分数不一致，可能是手工覆盖或版本不匹配",
                        suggested_fix="确认 grade 是否为手工覆盖；若非预期，重新运行引擎",
                    )
                )

    confidence = verdict_block.get("confidence")
    if confidence is not None:
        numeric_confidence = _safe_float(confidence)
        if numeric_confidence is None:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"verdict.confidence={confidence} 类型转换失败",
                    impact="置信度字段无法解析为数值",
                    suggested_fix="检查 _build_verdict 中的 confidence 计算，确保输出为数值类型",
                )
            )
        elif not (0.0 <= numeric_confidence <= 1.0):
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"verdict.confidence={confidence} 超出 [0,1] 范围",
                    impact="置信度字段异常",
                    suggested_fix="检查 _build_verdict 中的 confidence 计算",
                )
            )
    return issues


def _check_red_flag_evidence_refs(
    red_flags_obj: Dict[str, Any], evidence_ids: Set[str], case_dir: Path
) -> List[Issue]:
    issues: List[Issue] = []
    red_flags = red_flags_obj.get("red_flags") or []
    for rf in red_flags:
        rf_id = rf.get("id", "<unknown>")
        refs = rf.get("evidence_refs")
        if not refs:
            issues.append(
                Issue(
                    severity="Warning",
                    location=str(case_dir / "financial_quality" / "red_flags.json"),
                    description=f"红旗 {rf_id} 缺少 evidence_refs",
                    impact="证据链断裂，无法追溯红旗依据",
                    suggested_fix="至少提供指标级证据引用（MVP）",
                )
            )
            continue
        for r in refs:
            if str(r) not in evidence_ids:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=str(case_dir / "normalized" / "evidence.jsonl"),
                        description=f"红旗 {rf_id} 引用的 evidence id 不存在：{r}",
                        impact="证据引用不可解析，影响 QA 与报告生成",
                        suggested_fix="确保生成 evidence.jsonl 时包含所有 evidence_refs",
                    )
                )
    return issues


def _check_period_count(financial_facts: Dict[str, Any], case_dir: Path) -> List[Issue]:
    issues: List[Issue] = []
    periods = financial_facts.get("periods") or []
    if len(periods) < 5:
        issues.append(
            Issue(
                severity="Warning",
                location=str(case_dir / "normalized" / "financial_facts.json"),
                description=f"历史期间不足 5 年：当前 periods={len(periods)}",
                impact="趋势/红旗判断可能失真或缺失",
                suggested_fix="补齐至少 5 年年报",
            )
        )
    return issues


# ---------------------------------------------------------------------------
# CPE checks
# ---------------------------------------------------------------------------


def _check_cpe_files(case_dir: Path) -> Tuple[List[Issue], Dict[str, Optional[Path]]]:
    """
    CPE 文件为可选（不是所有 case 都做竞争格局分析）。
    - 目录不存在 → Info（FQE-only 流程，正常）
    - 目录存在但为空（或只有 .cpe_pending 标记）→ Info（CPE 待填充）
    - 目录存在且有部分文件但不完整 → Warning
    - 目录存在且四个文件齐全 → 进入内容校验
    """
    issues: List[Issue] = []
    cpe_dir = case_dir / "competitive_positioning"
    cpe_paths: Dict[str, Optional[Path]] = {
        "market_map": cpe_dir / "market_map.json",
        "peer_clusters": cpe_dir / "peer_clusters.json",
        "claims": cpe_dir / "claims.json",
        "cpe_verdict": cpe_dir / "verdict.json",
    }

    if not cpe_dir.exists():
        issues.append(
            Issue(
                severity="Info",
                location=str(cpe_dir),
                description="competitive_positioning/ 目录不存在，CPE 检查跳过（FQE-only 流程）",
                impact="无竞争格局分析，integrated 结论缺少定性维度",
                suggested_fix="如需 CPE，手工创建四个文件（参考 examples/catl_300750/）",
            )
        )
        return issues, {k: None for k in cpe_paths}

    # 目录存在：检查实际内容
    non_marker_files = [
        f for f in cpe_dir.iterdir() if f.is_file() and f.name != ".cpe_pending"
    ]

    if not non_marker_files:
        # 空目录或只有标记文件
        issues.append(
            Issue(
                severity="Info",
                location=str(cpe_dir),
                description="competitive_positioning/ 目录存在但为空（CPE 待填充）",
                impact="无竞争格局分析，integrated 结论缺少定性维度",
                suggested_fix="手工创建四个文件（参考 examples/catl_300750/），或删除空目录",
            )
        )
        return issues, {k: None for k in cpe_paths}

    # 有部分文件：检查完整性
    missing = [k for k, p in cpe_paths.items() if p is None or not p.exists()]
    if missing:
        for k in missing:
            issues.append(
                Issue(
                    severity="Warning",
                    location=str(cpe_dir / f"{k.replace('cpe_', '')}.json"),
                    description=f"CPE 缺少文件：{k}",
                    impact="竞争格局分析不完整",
                    suggested_fix="补充该文件，参考 cpe-output-contract.json",
                )
            )
    return issues, cpe_paths


def _check_cpe_claims(
    claims_obj: Dict[str, Any],
    case_dir: Path,
    constraint_coverage: Optional[Dict[str, Any]] = None,
) -> List[Issue]:
    """校验 claims.json 的结构完整性和证据链。"""
    issues: List[Issue] = []
    loc = str(case_dir / "competitive_positioning" / "claims.json")
    claims = claims_obj.get("claims") or []

    if not claims:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description="claims.json 中 claims 列表为空",
                impact="竞争格局分析无实质内容",
                suggested_fix="至少填写 3 条竞争主张（advantage/disadvantage 各至少 1 条）",
            )
        )
        return issues

    for claim in claims:
        cid = claim.get("id", "<unknown>")

        # direction 合法性
        direction = claim.get("direction")
        if direction not in VALID_CLAIM_DIRECTIONS:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"claim {cid}: direction={direction!r} 不合法，应为 {VALID_CLAIM_DIRECTIONS}",
                    impact="方向字段异常，下游分类逻辑出错",
                    suggested_fix="修正 direction 字段",
                )
            )

        # severity 合法性
        severity = claim.get("severity")
        if severity not in VALID_CLAIM_SEVERITIES:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"claim {cid}: severity={severity!r} 不合法",
                    impact="严重程度字段异常",
                    suggested_fix="修正 severity 字段",
                )
            )

        # status 合法性
        status = claim.get("status")
        if status not in VALID_CLAIM_STATUSES:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"claim {cid}: status={status!r} 不合法，应为 {VALID_CLAIM_STATUSES}",
                    impact="状态字段异常",
                    suggested_fix="修正 status 字段",
                )
            )

        # confidence 范围
        confidence = claim.get("confidence")
        if confidence is None:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"claim {cid}: confidence 缺失",
                    impact="置信度字段缺失",
                    suggested_fix="填写 [0,1] 范围内的 confidence",
                )
            )
        else:
            numeric_confidence = _safe_float(confidence)
            if numeric_confidence is None:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=loc,
                        description=f"claim {cid}: confidence={confidence} 类型转换失败",
                        impact="置信度字段无法解析为数值",
                        suggested_fix="填写 [0,1] 范围内的 confidence，确保为数值类型",
                    )
                )
            elif not (0.0 <= numeric_confidence <= 1.0):
                issues.append(
                    Issue(
                        severity="Warning",
                        location=loc,
                        description=f"claim {cid}: confidence={confidence} 超出 [0,1] 范围",
                        impact="置信度字段异常",
                        suggested_fix="填写 [0,1] 范围内的 confidence",
                    )
                )

        # supporting_evidence 不得为空
        supporting = claim.get("supporting_evidence") or []
        if not supporting:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"claim {cid}: supporting_evidence 为空",
                    impact="主张无证据支撑，证据链断裂",
                    suggested_fix="至少提供 1 条 supporting_evidence（可为定性描述）",
                )
            )
        else:
            for i, ev in enumerate(supporting):
                ev_conf = ev.get("confidence")
                if ev_conf is None:
                    issues.append(
                        Issue(
                            severity="Info",
                            location=loc,
                            description=f"claim {cid} supporting_evidence[{i}]: confidence 缺失",
                            impact="证据置信度字段缺失",
                            suggested_fix="填写 [0,1] 范围内的 confidence",
                        )
                    )
                else:
                    numeric_ev_conf = _safe_float(ev_conf)
                    if numeric_ev_conf is None:
                        issues.append(
                            Issue(
                                severity="Info",
                                location=loc,
                                description=f"claim {cid} supporting_evidence[{i}]: confidence={ev_conf} 类型转换失败",
                                impact="证据置信度字段无法解析为数值",
                                suggested_fix="填写 [0,1] 范围内的 confidence，确保为数值类型",
                            )
                        )
                    elif not (0.0 <= numeric_ev_conf <= 1.0):
                        issues.append(
                            Issue(
                                severity="Info",
                                location=loc,
                                description=f"claim {cid} supporting_evidence[{i}]: confidence={ev_conf} 超出 [0,1] 范围",
                                impact="证据置信度字段异常",
                                suggested_fix="填写 [0,1] 范围内的 confidence",
                            )
                        )
                # 时间敏感事实的 as_of_date 检查
                has_source = bool(str(ev.get("source") or "").strip())
                has_as_of_date = bool(str(ev.get("as_of_date") or "").strip())
                _record_constraint(
                    constraint_coverage, "claims_evidence_source_as_of_required", has_source and has_as_of_date
                )
                if not has_source or not has_as_of_date:
                    issues.append(
                        Issue(
                            severity="Warning",
                            location=loc,
                            description=f"claim {cid} supporting_evidence[{i}] 缺少 {'source' if not has_source else ''}{' / ' if (not has_source and not has_as_of_date) else ''}{'as_of_date' if not has_as_of_date else ''}",
                            impact="时间敏感 evidence 缺少来源或时点，主张时效性与可追溯性不足",
                            suggested_fix="补充 source 与 as_of_date（YYYY-MM-DD）；并将该 claim.status 至少降级为 tentative 直至证据补齐",
                        )
                    )
            # 高 severity claims 的 evidence 数量和来源检查
            if severity == "high":
                _record_constraint(
                    constraint_coverage, "high_severity_min_supporting_evidence", len(supporting) >= 2
                )
                if len(supporting) < 2:
                    issues.append(
                        Issue(
                            severity="Warning",
                            location=loc,
                            description=f"claim {cid}: severity=high 但 supporting_evidence 数量={len(supporting)}<2",
                            impact="高严重度主张证据不足，可信度存疑",
                            suggested_fix="补充至少 2 条 supporting_evidence",
                        )
                    )
                has_authoritative = any(_is_authoritative_source(ev) for ev in supporting)
                _record_constraint(
                    constraint_coverage, "high_severity_authoritative_source_required", has_authoritative
                )
                if not has_authoritative:
                    issues.append(
                        Issue(
                            severity="Warning",
                            location=loc,
                            description=f"claim {cid}: severity=high 但无官方/监管来源 evidence",
                            impact="高严重度主张缺乏官方/监管/行业协会等权威来源支撑",
                            suggested_fix=f"补充至少 1 条权威 evidence（source_type 属于 {sorted(AUTHORITATIVE_SOURCE_TYPES)}，或 source 命中监管/官方白名单）",
                        )
                    )

    # 检查是否同时有 advantage 和 disadvantage（平衡性）
    directions = [c.get("direction") for c in claims]
    if "advantage" not in directions:
        issues.append(
            Issue(
                severity="Info",
                location=loc,
                description="claims 中没有 advantage 类主张",
                impact="分析可能过于悲观，缺乏平衡性",
                suggested_fix="补充至少 1 条 advantage 主张",
            )
        )
    if "disadvantage" not in directions:
        issues.append(
            Issue(
                severity="Info",
                location=loc,
                description="claims 中没有 disadvantage 类主张",
                impact="分析可能过于乐观，缺乏平衡性",
                suggested_fix="补充至少 1 条 disadvantage 主张",
            )
        )

    return issues


def _check_cpe_peer_clusters(
    peer_clusters_obj: Dict[str, Any], case_dir: Path
) -> List[Issue]:
    """校验 peer_clusters.json 的结构完整性。"""
    issues: List[Issue] = []
    loc = str(case_dir / "competitive_positioning" / "peer_clusters.json")
    clusters = peer_clusters_obj.get("clusters") or []

    if not clusters:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description="peer_clusters.json 中 clusters 列表为空",
                impact="无 peer 比较基础，竞争格局分析缺乏参照",
                suggested_fix="至少定义 1 个 cluster，包含 2+ peers",
            )
        )
        return issues

    for cluster in clusters:
        cid = cluster.get("id", "<unknown>")
        peers = cluster.get("peers") or []
        if not peers:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"cluster {cid}: peers 列表为空",
                    impact="该 cluster 无实质内容",
                    suggested_fix="至少填写 1 个 peer",
                )
            )
            continue
        for peer in peers:
            if not peer.get("inclusion_reason"):
                issues.append(
                    Issue(
                        severity="Info",
                        location=loc,
                        description=f"cluster {cid} peer {peer.get('ticker', '?')}: 缺少 inclusion_reason",
                        impact="peer 纳入理由不明，可追溯性弱",
                        suggested_fix="填写 inclusion_reason",
                    )
                )

    return issues


def _check_cpe_verdict(
    cpe_verdict_obj: Dict[str, Any],
    claims_obj: Optional[Dict[str, Any]],
    case_dir: Path,
    constraint_coverage: Optional[Dict[str, Any]] = None,
) -> List[Issue]:
    """校验 CPE verdict.json 的结构完整性与合理性。"""
    issues: List[Issue] = []
    loc = str(case_dir / "competitive_positioning" / "verdict.json")

    position = cpe_verdict_obj.get("position")
    if position not in VALID_POSITIONS:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description=f"cpe verdict.position={position!r} 不合法，应为 {VALID_POSITIONS}",
                impact="定位字段异常",
                suggested_fix="修正 position 字段",
            )
        )

    moat = cpe_verdict_obj.get("moat_assessment") or {}
    if moat.get("moat_strength") not in VALID_MOAT_STRENGTHS:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description=f"moat_strength={moat.get('moat_strength')!r} 不合法，应为 {VALID_MOAT_STRENGTHS}",
                impact="护城河强度字段异常",
                suggested_fix="修正 moat_strength 字段",
            )
        )
    if moat.get("moat_trend") not in VALID_MOAT_TRENDS:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description=f"moat_trend={moat.get('moat_trend')!r} 不合法，应为 {VALID_MOAT_TRENDS}",
                impact="护城河趋势字段异常",
                suggested_fix="修正 moat_trend 字段",
            )
        )
    if not moat.get("rationale"):
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description="moat_assessment.rationale 为空",
                impact="护城河判断无文字说明，可追溯性弱",
                suggested_fix="填写 rationale",
            )
        )

    pdv = cpe_verdict_obj.get("premium_discount_view") or {}
    if pdv.get("direction") not in VALID_PD_DIRECTIONS:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description=f"premium_discount_view.direction={pdv.get('direction')!r} 不合法，应为 {VALID_PD_DIRECTIONS}",
                impact="溢价/折价方向字段异常",
                suggested_fix="修正 direction 字段",
            )
        )
    key_drivers = pdv.get("key_drivers") or []
    if not key_drivers:
        issues.append(
            Issue(
                severity="Info",
                location=loc,
                description="premium_discount_view.key_drivers 为空",
                impact="溢价/折价驱动因素缺失",
                suggested_fix="填写至少 1 条 key_drivers",
            )
        )
    if not pdv.get("key_risks"):
        issues.append(
            Issue(
                severity="Info",
                location=loc,
                description="premium_discount_view.key_risks 为空",
                impact="风险因素缺失，分析不平衡",
                suggested_fix="填写至少 1 条 key_risks",
            )
        )

    claim_fragments: Set[Tuple[str, str]] = set()
    for claim in (claims_obj or {}).get("claims", []):
        claim_fragments |= _extract_numeric_keyword_fragments(
            strict_json_dumps(claim, ensure_ascii=False, indent=None, default=str)
        )

    verdict_fragments: Set[Tuple[str, str]] = set()
    for idx, driver in enumerate(key_drivers):
        driver_text = strict_json_dumps(driver, ensure_ascii=False, indent=None, default=str) if isinstance(driver, dict) else str(driver)
        fragments = _extract_numeric_keyword_fragments(driver_text)
        verdict_fragments |= fragments
        if fragments:
            source = ""
            as_of_date = ""
            if isinstance(driver, dict):
                source = str(driver.get("source") or "").strip()
                as_of_date = str(driver.get("as_of_date") or "").strip()
            has_required_fields = bool(source and as_of_date)
            _record_constraint(
                constraint_coverage, "verdict_numeric_driver_source_as_of_required", has_required_fields
            )
            if not has_required_fields:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=loc,
                        description=f"premium_discount_view.key_drivers[{idx}] 含数字但缺少 source/as_of_date",
                        impact="时间敏感驱动项不可追溯，verdict 可靠性下降",
                        suggested_fix="补充 source 与 as_of_date（YYYY-MM-DD）；并将相关判断暂降为 tentative",
                    )
                )

    unexpected_fragments = sorted(verdict_fragments - claim_fragments)
    _record_constraint(
        constraint_coverage, "verdict_no_new_numeric_fragments_vs_claims", len(unexpected_fragments) == 0
    )
    if unexpected_fragments:
        pretty = [f"{num} + {kw}" for num, kw in unexpected_fragments[:5]]
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description=f"verdict 引入 claims 未出现的新关键数字片段：{pretty}",
                impact="verdict 与 claims 证据链不闭合，可能存在未披露推导",
                suggested_fix="将相关数字补充进 claims/evidence，或在 verdict 移除对应数字化断言",
            )
        )

    confidence = cpe_verdict_obj.get("confidence")
    if confidence is None:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description="cpe verdict.confidence 缺失",
                impact="置信度字段缺失",
                suggested_fix="填写 [0,1] 范围内的 confidence",
            )
        )
    else:
        numeric_confidence = _safe_float(confidence)
        if numeric_confidence is None:
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"cpe verdict.confidence={confidence} 类型转换失败",
                    impact="置信度字段无法解析为数值",
                    suggested_fix="填写 [0,1] 范围内的 confidence，确保为数值类型",
                )
            )
        elif not (0.0 <= numeric_confidence <= 1.0):
            issues.append(
                Issue(
                    severity="Warning",
                    location=loc,
                    description=f"cpe verdict.confidence={confidence} 超出 [0,1] 范围",
                    impact="置信度字段异常",
                    suggested_fix="填写 [0,1] 范围内的 confidence",
                )
            )

    if not cpe_verdict_obj.get("summary"):
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description="cpe verdict.summary 为空",
                impact="竞争格局结论无文字摘要",
                suggested_fix="填写 summary",
            )
        )

    return issues


def _check_cpe_fqe_consistency(
    fq_verdict: Dict[str, Any],
    cpe_verdict_obj: Dict[str, Any],
    case_dir: Path,
) -> List[Issue]:
    """
    FQE × CPE 交叉一致性检查：
    - FQE grade D + CPE position leader → 警告（财务质量与竞争地位矛盾）
    - FQE grade A + CPE moat_trend narrowing → Info（提示关注护城河收窄）
    """
    issues: List[Issue] = []
    loc = str(case_dir / "integrated")

    fq_grade = (fq_verdict.get("verdict") or {}).get("grade")
    cpe_position = cpe_verdict_obj.get("position")
    moat_trend = (cpe_verdict_obj.get("moat_assessment") or {}).get("moat_trend")
    pd_direction = (cpe_verdict_obj.get("premium_discount_view") or {}).get("direction")

    if fq_grade == "D" and cpe_position == "leader":
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description="FQE grade=D（财务质量差）但 CPE position=leader（竞争地位强），两者存在矛盾",
                impact="可能存在财务质量恶化先于竞争地位下滑的风险，或 CPE 结论过于乐观",
                suggested_fix="核查 FQE 红旗是否反映结构性问题；重新评估 CPE position 是否需要降级",
            )
        )

    if fq_grade in ("C", "D") and pd_direction == "premium":
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description=f"FQE grade={fq_grade}（财务质量偏弱）但 CPE premium_discount_view=premium，需谨慎",
                impact="估值溢价判断与财务质量信号不一致，可能高估内在价值",
                suggested_fix="在 integrated 结论中明确说明溢价的前提条件和财务质量改善路径",
            )
        )

    if fq_grade == "A" and moat_trend == "narrowing":
        issues.append(
            Issue(
                severity="Info",
                location=loc,
                description="FQE grade=A（财务质量好）但 CPE moat_trend=narrowing（护城河收窄），需关注趋势",
                impact="当前财务质量良好，但竞争优势趋势向下，未来盈利质量可能承压",
                suggested_fix="在 key_uncertainties 中记录护城河收窄的具体驱动因素",
            )
        )

    return issues


def _normalize_subject_identifier(identifier: str) -> Dict[str, Any]:
    """
    规范化主体标识符，尝试提取 ticker 或规范化公司名。

    返回格式:
        {
            "raw": 原始输入,
            "type": "ticker" | "company_name" | "empty",
            "normalized": 规范化后的值（ticker 或小写公司名）,
        }
    """
    raw = identifier.strip()
    if not raw:
        return {"raw": raw, "type": "empty", "normalized": ""}

    ticker = _normalize_ticker(raw)
    if ticker:
        return {"raw": raw, "type": "ticker", "normalized": ticker}

    return {"raw": raw, "type": "company_name", "normalized": _normalize_company_name(raw)}


def _normalize_ticker(value: str) -> str:
    raw = str(value or "").strip().upper()
    if not raw:
        return ""

    ticker_pattern = r"^[A-Z0-9]{1,10}(?:\.[A-Z]{1,4})?$"
    if not re.match(ticker_pattern, raw):
        return ""

    base = raw.split(".", 1)[0]
    if base.isdigit():
        # A 股常见 6 位代码，港股常见 5 位代码（补齐时保持原位数）
        return base.zfill(6) if len(base) <= 6 else base
    return base


def _normalize_company_name(name: str) -> str:
    normalized = _WS_PATTERN.sub("", str(name or "").strip()).lower()
    normalized = _COMPANY_SUFFIX_PATTERN.sub("", normalized)
    return normalized


def _check_subject_consistency(
    financial_facts: Dict[str, Any],
    cpe_verdict_obj: Dict[str, Any],
    case_dir: Path,
) -> List[Issue]:
    """
    P1: 校验 FQE 和 CPE 是否研究同一个主体。
    FQE financial_facts.company vs CPE verdict.subject.ticker/name

    匹配策略：
    1) 多字段匹配：FQE financial_facts.company/(可选)ticker；CPE verdict.subject.ticker/name；
    2) 明确不一致（ticker 冲突）才报 Critical；
    3) 无法确认一致时报 Warning，提示补齐标准化标识字段。
    """
    issues: List[Issue] = []
    fq_company = str(financial_facts.get("company") or "").strip()
    fq_ticker = str(financial_facts.get("ticker") or "").strip()
    cpe_subject = cpe_verdict_obj.get("subject") or {}
    cpe_ticker = str(cpe_subject.get("ticker") or "").strip()
    cpe_name = str(cpe_subject.get("name") or "").strip()

    fq_company_norm = _normalize_company_name(fq_company) if fq_company else ""
    fq_ticker_norm = _normalize_ticker(fq_ticker)
    fq_from_company = _normalize_subject_identifier(fq_company)
    if fq_from_company["type"] == "ticker":
        fq_ticker_norm = fq_ticker_norm or fq_from_company["normalized"]

    cpe_ticker_norm = _normalize_ticker(cpe_ticker)
    cpe_name_norm = _normalize_company_name(cpe_name) if cpe_name else ""

    fq_tickers = {t for t in [fq_ticker_norm] if t}
    cpe_tickers = {t for t in [cpe_ticker_norm] if t}
    fq_names = {n for n in [fq_company_norm] if n}
    cpe_names = {n for n in [cpe_name_norm] if n}

    common_name_map_norm = {
        _normalize_company_name(k): _normalize_ticker(v)
        for k, v in _COMMON_NAME_TICKER_MAP.items()
    }
    reverse_map_norm = {v: k for k, v in common_name_map_norm.items() if v}

    for n in list(fq_names):
        mapped_ticker = common_name_map_norm.get(n)
        if mapped_ticker:
            fq_tickers.add(mapped_ticker)
    for n in list(cpe_names):
        mapped_ticker = common_name_map_norm.get(n)
        if mapped_ticker:
            cpe_tickers.add(mapped_ticker)
    for t in list(fq_tickers):
        mapped_name = reverse_map_norm.get(t)
        if mapped_name:
            fq_names.add(mapped_name)
    for t in list(cpe_tickers):
        mapped_name = reverse_map_norm.get(t)
        if mapped_name:
            cpe_names.add(mapped_name)

    if not fq_company and not fq_ticker:
        return issues

    if fq_tickers and cpe_tickers and fq_tickers.intersection(cpe_tickers):
        return issues

    if fq_names and cpe_names and fq_names.intersection(cpe_names):
        return issues

    if fq_tickers and cpe_tickers and not fq_tickers.intersection(cpe_tickers):
        issues.append(
            Issue(
                severity="Critical",
                location=str(case_dir),
                description=(
                    f"FQE 主体（company={fq_company!r}, ticker={fq_ticker!r}）与 "
                    f"CPE 主体（ticker={cpe_ticker!r}, name={cpe_name!r}）ticker 明确冲突，"
                    f"标准化后 FQE={sorted(fq_tickers)}, CPE={sorted(cpe_tickers)}"
                ),
                impact="FQE 与 CPE 分析的可能不是同一家公司，交叉结论不可用",
                suggested_fix="统一使用标准 ticker（去交易所后缀、统一大小写）并回溯 case 输入来源",
            )
        )
        return issues

    issues.append(
        Issue(
            severity="Warning",
            location=str(case_dir),
            description=(
                f"FQE 主体（company={fq_company!r}, ticker={fq_ticker!r}）与 "
                f"CPE 主体（ticker={cpe_ticker!r}, name={cpe_name!r}）"
                "暂无法确认一致（无明确冲突）"
            ),
            impact="主体一致性不确定会降低交叉结论可信度，需要人工复核",
            suggested_fix="建议所有产物同时携带标准化 ticker 与 name 字段（如 financial_facts.ticker / company, verdict.subject.ticker / name）",
        )
    )
    return issues


def _check_verdict_contract(fq_verdict: Dict[str, Any], case_dir: Path) -> List[Issue]:
    """
    P2: 校验 verdict.json 是否包含契约要求的 score_metadata 和 grade_thresholds，
    以及版本号与契约版本的对齐检查。
    """
    issues: List[Issue] = []
    loc = str(case_dir / "financial_quality" / "verdict.json")

    schema_version = _get_version(fq_verdict, ("schema_version", "_version"))
    if not schema_version:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description="verdict.json 缺少 schema_version（兼容字段：_version）",
                impact="无法进行输出契约版本治理",
                suggested_fix="在产物中写入 schema_version（并保留 _version 兼容老流程）",
            )
        )

    if "score_metadata" not in fq_verdict:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description="verdict.json 缺少 score_metadata 字段（fqe-output-contract.json v0.3 要求）",
                impact="下游无法读取各维度评分公式与口径说明",
                suggested_fix="升级到最新 fqe_mvp.py（v0.3+）重新生成",
            )
        )

    verdict_block = fq_verdict.get("verdict") or {}
    if "grade_thresholds" not in verdict_block:
        issues.append(
            Issue(
                severity="Warning",
                location=loc,
                description="verdict.verdict 缺少 grade_thresholds 字段（fqe-output-contract.json v0.3 要求）",
                impact="下游无法自验证 grade 与 overall 的映射关系",
                suggested_fix="升级到最新 fqe_mvp.py（v0.3+）重新生成",
            )
        )

    return issues


def _run_version_governance_checks(
    fq_verdict: Dict[str, Any], cpe_verdict_obj: Dict[str, Any], case_dir: Path
) -> Tuple[List[Issue], Dict[str, Any]]:
    issues: List[Issue] = []
    checks: List[Dict[str, Any]] = []

    minimum_supported: Dict[str, Optional[str]] = {
        "fqe_schema_version": None,
        "cpe_schema_version": None,
        "fqe_rules_version": None,
    }
    detected_versions: Dict[str, Optional[str]] = {
        "fqe_schema_version": _get_version(fq_verdict, ("schema_version", "_version")),
        "fqe_rules_version": _get_version(fq_verdict, ("rules_version",)),
        "cpe_schema_version": _get_version(cpe_verdict_obj, ("schema_version", "_version")),
    }

    # 读取治理基线：两个 output contract + FQE rules
    if FQE_CONTRACT_PATH.exists():
        fqe_contract = _read_json(FQE_CONTRACT_PATH)
        minimum_supported["fqe_schema_version"] = _get_version(
            fqe_contract, ("schema_version", "_version")
        )
        if not detected_versions["fqe_rules_version"]:
            detected_versions["fqe_rules_version"] = _get_version(
                fq_verdict, ("rules_version", "rule_version")
            )
    else:
        issues.append(
            Issue(
                severity="Info",
                location=str(FQE_CONTRACT_PATH),
                description="未找到 fqe-output-contract.json，跳过 FQE schema 基线检查",
                impact="无法确认 FQE 输出 schema 最低支持版本",
                suggested_fix="恢复 financial-quality-engine/references/fqe-output-contract.json",
            )
        )
    if CPE_CONTRACT_PATH.exists():
        cpe_contract = _read_json(CPE_CONTRACT_PATH)
        minimum_supported["cpe_schema_version"] = _get_version(
            cpe_contract, ("schema_version", "_version")
        )
    else:
        issues.append(
            Issue(
                severity="Info",
                location=str(CPE_CONTRACT_PATH),
                description="未找到 cpe-output-contract.json，跳过 CPE schema 基线检查",
                impact="无法确认 CPE 输出 schema 最低支持版本",
                suggested_fix="恢复 competitive-positioning-engine/references/cpe-output-contract.json",
            )
        )
    if FQE_RULES_PATH.exists():
        rules_obj = _read_json(FQE_RULES_PATH)
        minimum_supported["fqe_rules_version"] = _get_version(
            rules_obj, ("rules_version", "version")
        )
    else:
        issues.append(
            Issue(
                severity="Info",
                location=str(FQE_RULES_PATH),
                description="未找到 fqe_mvp_rules.json，跳过 rules_version 基线检查",
                impact="无法确认 FQE 规则最低支持版本",
                suggested_fix="恢复 financial-quality-engine/rules/fqe_mvp_rules.json",
            )
        )

    def append_check(component: str, detected: Optional[str], minimum: Optional[str]) -> None:
        if not detected:
            checks.append(
                {
                    "component": component,
                    "status": "missing",
                    "severity": "Info",
                    "detected": None,
                    "minimum_supported": minimum,
                    "message": "未检测到版本字段，跳过比较",
                }
            )
            return
        if not minimum:
            checks.append(
                {
                    "component": component,
                    "status": "unknown_minimum",
                    "severity": "Info",
                    "detected": detected,
                    "minimum_supported": None,
                    "message": "缺少最低支持版本定义，建议补齐契约文件",
                }
            )
            return
        comp = _compare_versions(detected, minimum)
        if comp is None:
            checks.append(
                {
                    "component": component,
                    "status": "invalid",
                    "severity": "Warning",
                    "detected": detected,
                    "minimum_supported": minimum,
                    "message": "版本号不是 semver（x.y.z）格式",
                }
            )
            return
        if comp < 0:
            detected_sem = _parse_semver(detected)
            minimum_sem = _parse_semver(minimum)
            severity = (
                "Critical"
                if detected_sem and minimum_sem and detected_sem[0] < minimum_sem[0]
                else "Warning"
            )
            checks.append(
                {
                    "component": component,
                    "status": "below_minimum",
                    "severity": severity,
                    "detected": detected,
                    "minimum_supported": minimum,
                    "message": "输出版本低于最低支持版本",
                }
            )
            return
        if comp > 0:
            checks.append(
                {
                    "component": component,
                    "status": "newer_than_known",
                    "severity": "Info",
                    "detected": detected,
                    "minimum_supported": minimum,
                    "message": "发现未知新版本，建议升级 QA 规则",
                }
            )
            return
        checks.append(
            {
                "component": component,
                "status": "ok",
                "severity": "Info",
                "detected": detected,
                "minimum_supported": minimum,
                "message": "版本匹配",
            }
        )

    append_check(
        "fqe_schema_version",
        detected_versions["fqe_schema_version"],
        minimum_supported["fqe_schema_version"],
    )
    append_check(
        "cpe_schema_version",
        detected_versions["cpe_schema_version"],
        minimum_supported["cpe_schema_version"],
    )
    append_check(
        "fqe_rules_version",
        detected_versions["fqe_rules_version"],
        minimum_supported["fqe_rules_version"],
    )

    for check in checks:
        if check["status"] in ("below_minimum", "invalid", "newer_than_known"):
            issues.append(
                Issue(
                    severity=check["severity"],
                    location=str(case_dir),
                    description=(
                        f"{check['component']}: detected={check['detected']!r}, "
                        f"minimum_supported={check['minimum_supported']!r}, status={check['status']}"
                    ),
                    impact=check["message"],
                    suggested_fix=(
                        "低版本请升级引擎重跑；新版本请升级 QA 契约与规则；"
                        "格式错误请改为 semver（x.y.z）"
                    ),
                )
            )

    return issues, {
        "minimum_supported": minimum_supported,
        "detected_versions": detected_versions,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Phase 2: EVR FundamentalVerdict × FQE × CPE cross-engine consistency checks
# ---------------------------------------------------------------------------


def _normalize_symbol_for_compare(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    if "." in text:
        text = text.split(".", 1)[0]
    return text


def _extract_evr_gate_action(evr_verdict: Dict[str, Any]) -> str:
    for key in ("augmented_gate", "quant_only_gate"):
        gate = evr_verdict.get(key)
        if isinstance(gate, dict) and isinstance(gate.get("action"), str):
            return gate["action"].strip().upper()
    raw = evr_verdict.get("gate") or evr_verdict.get("final_gate")
    return str(raw).strip().upper() if isinstance(raw, str) else ""


def _check_evr_cross_consistency(
    evr_verdict: Dict[str, Any],
    financial_facts: Dict[str, Any],
    fq_verdict: Dict[str, Any],
    cpe_verdict: Dict[str, Any],
    case_dir: Path,
) -> List[Issue]:
    """Cross-check deterministic EVR FundamentalVerdict against FQE and CPE outputs."""
    issues: List[Issue] = []
    evr_sym = _normalize_symbol_for_compare(
        evr_verdict.get("symbol") or evr_verdict.get("instrument_id")
    )

    # 1. Subject ticker consistency between EVR verdict and FQE/CPE
    fq_sym = _normalize_symbol_for_compare(
        financial_facts.get("ticker") or financial_facts.get("company")
    )
    if evr_sym and fq_sym and fq_sym.isalnum() and evr_sym != fq_sym:
        issues.append(
            Issue(
                severity="Critical",
                location=str(case_dir / "raw" / "evr" / "verdict.json"),
                description=f"EVR 主体代码（{evr_sym}）与 FQE 主体代码（{fq_sym}）不一致",
                impact="定量排雷/估值底座与盈利质量产物不属于同一标的，跨引擎结论无效",
                suggested_fix="核对 case 中 raw/evr/verdict.json 与 normalized/financial_facts.json 的 ticker",
            )
        )

    cpe_sub = cpe_verdict.get("subject") if isinstance(cpe_verdict, dict) else None
    cpe_sym = _normalize_symbol_for_compare(
        cpe_sub.get("ticker") if isinstance(cpe_sub, dict) else ""
    )
    if evr_sym and cpe_sym and evr_sym != cpe_sym:
        issues.append(
            Issue(
                severity="Critical",
                location=str(case_dir / "raw" / "evr" / "verdict.json"),
                description=f"EVR 主体代码（{evr_sym}）与 CPE 主体代码（{cpe_sym}）不一致",
                impact="定量底座与竞争格局结论不属于同一标的",
                suggested_fix="核对 raw/evr/verdict.json 与 competitive_positioning/verdict.json 的 subject.ticker",
            )
        )

    gate_action = _extract_evr_gate_action(evr_verdict)
    fq_grade = (
        str((fq_verdict.get("verdict") or {}).get("grade") or "").strip().upper()
        if isinstance(fq_verdict, dict)
        else ""
    )

    # 2. Quant Gate VETO/REDUCE vs. FQE Grade A tension
    if gate_action in {"VETO", "REJECT", "BLOCK"} and fq_grade == "A":
        issues.append(
            Issue(
                severity="Warning",
                location=str(case_dir / "integrated"),
                description=(
                    f"EVR 量化门禁为 {gate_action}，但 FQE 盈利质量评级为 A，存在明显张力"
                ),
                impact="可能存在治理/流动性/审计/隐性债务等报表外红旗未纳入 FQE 评分",
                suggested_fix="核对 raw/evr/verdict.json 中的 veto_reasons 并在 FQE governance 或 uncertainties 中显式披露",
            )
        )
    elif gate_action == "REDUCE" and fq_grade == "A":
        issues.append(
            Issue(
                severity="Info",
                location=str(case_dir / "integrated"),
                description="EVR 量化门禁为 REDUCE，而 FQE 盈利质量评级为 A，建议复核触发的风险条目",
                impact="主观研究需确认风险项是否已被估值折价充分消化",
                suggested_fix="查阅 raw/evr/verdict.json 的 triggered_rules 并在研究备忘录中记录应对逻辑",
            )
        )

    # 3. Quant Gate VETO vs. CPE premium view conflict
    pd_view = (
        cpe_verdict.get("premium_discount_view")
        if isinstance(cpe_verdict, dict)
        else None
    )
    pd_dir = (
        str(pd_view.get("direction") or "").strip().lower()
        if isinstance(pd_view, dict)
        else ""
    )
    if gate_action in {"VETO", "REJECT", "BLOCK"} and pd_dir == "premium":
        issues.append(
            Issue(
                severity="Warning",
                location=str(case_dir / "competitive_positioning" / "verdict.json"),
                description=(
                    f"EVR 量化门禁为 {gate_action}，但 CPE 溢折价观点为 premium（建议给予溢价）"
                ),
                impact="严重风控否决项与主观估值溢价逻辑直接冲突",
                suggested_fix="复核 EVR VETO 原因；若为误报需通过 qualitative_facts 走正式申诉，否则下调 CPE 溢折价观点",
            )
        )

    # 4. Expectations implied growth vs. narrowing moat advisory
    moat_trend = (
        str((cpe_verdict.get("moat_assessment") or {}).get("moat_trend") or "")
        .strip()
        .lower()
        if isinstance(cpe_verdict, dict)
        else ""
    )
    expectations = evr_verdict.get("expectations") if isinstance(evr_verdict, dict) else None
    implied_growth = None
    if isinstance(expectations, dict):
        for key in ("implied_5y_fcf_cagr", "implied_revenue_cagr", "implied_growth_rate", "implied_cagr", "reverse_dcf_implied_growth"):
            val = _safe_float(expectations.get(key))
            if val is not None:
                implied_growth = val
                break
    if moat_trend == "narrowing" and implied_growth is not None and implied_growth >= 0.15:
        issues.append(
            Issue(
                severity="Info",
                location=str(case_dir / "integrated"),
                description=(
                    f"CPE 判定护城河趋势为 narrowing，但 EVR 隐含增长预期高达 {implied_growth:.1%}"
                ),
                impact="市场定价可能过于乐观，主观买入需格外谨慎核验安全边际",
                suggested_fix="在估值假设中下调永续/中期增长预期并做敏感性压力测试",
            )
        )

    return issues




def _check_v3_hard_gates(
    case_path: Path,
    constraint_coverage: Dict[str, Any],
) -> List[Issue]:
    """Run v3.1 hard-veto and output-sanitization gates on optional v3 artifacts."""
    from equity_valuation_risk.deep_research.red_team import adjudicate_red_team
    from equity_valuation_risk.deep_research.variant_perception import (
        evaluate_catalyst_clock,
    )

    issues: List[Issue] = []
    case = ResearchCase(case_path)

    # Read optional rating decision (e.g. integrated/verdict.json)
    rating_doc: Dict[str, Any] = {}
    verdict_path = case.integrated_dir / "verdict.json"
    if verdict_path.exists():
        try:
            loaded = _read_json(verdict_path)
            if isinstance(loaded, dict):
                rating_doc = loaded
        except (ValueError, TypeError, OSError):
            rating_doc = {}
    rating = str(rating_doc.get("rating") or rating_doc.get("recommendation") or "").strip().upper()

    # 1. DR_V3_VALUATION_RATING_INVERSION
    val_summary_path = case.raw_valuation_dir / "summary.json"
    if rating in _BULL_IC_RATINGS and val_summary_path.exists():
        try:
            val_sum = _read_json(val_summary_path)
            upside = _safe_float(val_sum.get("upside_pct"))
            if upside is None:
                upside = _safe_float(val_sum.get("upside"))
            passed = upside is None or upside > 0.0
            _record_constraint(constraint_coverage, "DR_V3_VALUATION_RATING_INVERSION", passed)
            if not passed:
                issues.append(
                    Issue(
                        severity="Critical",
                        location=str(verdict_path),
                        description=f"DR_V3_VALUATION_RATING_INVERSION: 评级为 BUY 但估值上行空间为 {upside:.2%} <= 0%",
                        impact="出现估值方向与投资评级倒挂（如 ICE -69.2% 仍给 BUY）",
                        suggested_fix="核查估值模型路由与安全边际，若估值无上行空间则降级为 HOLD/WATCH",
                    )
                )
        except (ValueError, TypeError, OSError):
            pass

    # 2. DR_V3_RED_TEAM_UNREBUTTED
    if rating in _BULL_IC_RATINGS and case.red_team_memo_path.exists():
        try:
            rt_memo = _read_json(case.red_team_memo_path)
            if isinstance(rt_memo, dict) and "challenges" in rt_memo and "pre_mortem_scenarios" not in rt_memo:
                rt_res = evaluate_red_team_gate(rt_memo, proposed_rating=rating)
                can_buy = bool(rt_res.get("gate_passed", False))
            else:
                adj = adjudicate_red_team(rt_memo)
                can_buy = bool(
                    adj.get("buy_allowed")
                    if "buy_allowed" in adj
                    else adj.get("gate_passed", False)
                )
            _record_constraint(constraint_coverage, "DR_V3_RED_TEAM_UNREBUTTED", can_buy)
            if not can_buy:
                issues.append(
                    Issue(
                        severity="Critical",
                        location=str(case.red_team_memo_path),
                        description="DR_V3_RED_TEAM_UNREBUTTED: 红队做空备忘录存在未被 Tier 1 证据击穿的致命质疑，禁止授予 BUY",
                        impact="多头结论未经对抗式预验尸检验，存在重大价值陷阱或叙事盲区风险",
                        suggested_fix="补充 Tier 1 权威证据逐条回应红队质疑，或按裁决降级为 WATCH/AVOID",
                    )
                )
        except (ValueError, TypeError, OSError):
            pass

    # 3. DR_V3_NO_CATALYST_VALUE_TRAP
    if rating in _BULL_IC_RATINGS and case.variant_perception_path.exists():
        try:
            vp_doc = _read_json(case.variant_perception_path)
            clock = evaluate_catalyst_clock(vp_doc)
            has_cat = bool(
                clock.get("buy_allowed_by_catalyst")
                if "buy_allowed_by_catalyst" in clock
                else clock.get("has_actionable_catalyst_18m", False)
            )
            _record_constraint(constraint_coverage, "DR_V3_NO_CATALYST_VALUE_TRAP", has_cat)
            if not has_cat:
                issues.append(
                    Issue(
                        severity="Critical",
                        location=str(case.variant_perception_path),
                        description="DR_V3_NO_CATALYST_VALUE_TRAP: 缺少 6-18 个月内可观测催化剂，禁止授予 BUY",
                        impact="无明确催化时钟的纯低估值标的易沦为长期趴窝的价值陷阱",
                        suggested_fix="补充明确的 6-18 个月催化剂与可观测验证指标，或降级为 WATCH",
                    )
                )
        except (ValueError, TypeError, OSError):
            pass

    # 4. DR_V3_CLIFF_OVERRIDE_REQUIRED
    if rating in _BULL_IC_RATINGS and case.cyclical_norm_path.exists():
        try:
            cyc_doc = _read_json(case.cyclical_norm_path)
            cliff = cyc_doc.get("forward_cliff") or {}
            cliff_detected = bool(cliff.get("cliff_detected", False))
            override_ok = bool(rating_doc.get("cliff_override_applied", False))
            passed = (not cliff_detected) or override_ok
            _record_constraint(constraint_coverage, "DR_V3_CLIFF_OVERRIDE_REQUIRED", passed)
            if not passed:
                issues.append(
                    Issue(
                        severity="Critical",
                        location=str(case.cyclical_norm_path),
                        description="DR_V3_CLIFF_OVERRIDE_REQUIRED: 检测到前瞻性断崖风险（专利悬崖/指引骤降），未执行显式覆盖前禁止授予 BUY",
                        impact="历史财报外推模型可能高估前瞻盈利能力",
                        suggested_fix="在估值模型中显式覆盖前瞻预测并记录 cliff_override_applied=true，或降级",
                    )
                )
        except (ValueError, TypeError, OSError):
            pass

    # 5. DR_V3_MODEL_LABEL_MISMATCH & 6. DR_V3_FORMAT_PRECISION_AND_PCT
    if case.ic_memo_path.exists():
        try:
            memo_text = case.ic_memo_path.read_text(encoding="utf-8")
            if case.valuation_route_path.exists():
                route_doc = _read_json(case.valuation_route_path)
                primary_model = str(route_doc.get("primary_model") or "").upper()
                has_pb_roe_label = "(P/B-ROE)" in memo_text
                label_ok = not (has_pb_roe_label and primary_model and primary_model != "PB_ROE")
                _record_constraint(constraint_coverage, "DR_V3_MODEL_LABEL_MISMATCH", label_ok)
                if not label_ok:
                    issues.append(
                        Issue(
                            severity="Warning",
                            location=str(case.ic_memo_path),
                            description=f"DR_V3_MODEL_LABEL_MISMATCH: 主估值路由为 {primary_model}，但报告中出现错误的 (P/B-ROE) 标签",
                            impact="报告模板标签与实际估值引擎不一致，误导投委审阅",
                            suggested_fix="使用 valuation_route.primary_model 动态渲染估值模型标签",
                        )
                    )

            unrounded = re.findall(r"\b\d+\.\d{6,}\b", memo_text)
            fmt_ok = len(unrounded) == 0
            _record_constraint(constraint_coverage, "DR_V3_FORMAT_PRECISION_AND_PCT", fmt_ok)
            if not fmt_ok:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=str(case.ic_memo_path),
                        description=f"DR_V3_FORMAT_PRECISION_AND_PCT: 报告中发现未四舍五入的长小数浮点串（示例：{unrounded[:3]}）",
                        impact="报告存在原始浮点精度泄漏，影响专业可读性",
                        suggested_fix="统一使用 2 位小数或百分比格式化输出数值",
                    )
                )
        except (ValueError, TypeError, OSError):
            pass

    return issues


_BULL_IC_RATINGS = frozenset({"BUY", "STRONG BUY", "STRONG_BUY", "ACCUMULATE", "OUTPERFORM", "OVERWEIGHT"})


def _resolve_first_existing(case_path: Path, explicit: Optional[str | Path], candidates: Tuple[str, ...]) -> Optional[Path]:
    if explicit is not None:
        p = Path(explicit)
        return p if p.exists() else None
    for rel in candidates:
        cand = case_path / rel
        if cand.exists():
            return cand
    return None


def _check_valuation_and_thesis_consistency(
    case_path: Path,
    *,
    valuation_result: Optional[Dict[str, Any]],
    valuation_loc: str,
    subjective_thesis: Optional[Dict[str, Any]],
    thesis_loc: str,
    red_team_memo: Optional[Dict[str, Any]],
    red_team_loc: str,
    quarterly_drift: Optional[Dict[str, Any]],
    drift_loc: str,
) -> List[Issue]:
    """Cross-check v10.4 valuation QC, IC recommendation, source authority, quarterly drift, and Red-Team gate."""
    issues: List[Issue] = []

    # 1. Propagate valuation engine errors & warnings into DeepResearch QA (eliminate false '0 Warning' passes)
    if isinstance(valuation_result, dict) and valuation_result:
        val_issues = valuation_result.get("issues") or {}
        if isinstance(val_issues, dict):
            for err in val_issues.get("errors") or []:
                issues.append(
                    Issue(
                        severity="Critical",
                        location=valuation_loc,
                        description=f"估值引擎致命错误（VALUATION_ERROR）：{err}",
                        impact="底层估值模型未通过质量门禁，报告不得宣称 QA Pass",
                        suggested_fix="修复估值输入或模型路由后重新运行估值引擎并复核目标价",
                    )
                )
            for warn in val_issues.get("warnings") or []:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=valuation_loc,
                        description=f"估值引擎质量警告（VALUATION_WARNING）：{warn}",
                        impact="估值结果存在方法分歧、历史分位偏离或高涨幅风险，需在投研总报告中显式披露",
                        suggested_fix="核验估值假设、可比样本与历史锚点，避免将 PASS_WITH_ISSUES 包装为无警告通过",
                    )
                )

    # 2. Subjective thesis vs. valuation direction & historical anchor & source authority
    ic_rec = ""
    conviction = ""
    if isinstance(subjective_thesis, dict) and subjective_thesis:
        ic_rec = str(subjective_thesis.get("ic_recommendation") or "").strip().upper()
        conviction = str(subjective_thesis.get("conviction") or "").strip().lower()
        is_bull = ic_rec in _BULL_IC_RATINGS

        if isinstance(valuation_result, dict) and valuation_result:
            mo = valuation_result.get("market_outputs") or {}
            upside = _safe_float(mo.get("upside")) if isinstance(mo, dict) else None
            tp = _safe_float(mo.get("target_price")) if isinstance(mo, dict) else None

            # 2a. IC rating vs. valuation upside inversion (e.g. ICE -69.2% yet High-Conviction BUY)
            model_override = subjective_thesis.get("model_override")
            has_valid_override = (
                isinstance(model_override, dict)
                and bool(str(model_override.get("reason") or "").strip())
                and _safe_float(model_override.get("override_target_price")) is not None
            )
            if is_bull and upside is not None and upside < 0.0 and not has_valid_override:
                issues.append(
                    Issue(
                        severity="Critical",
                        location=thesis_loc,
                        description=(
                            f"IC_VALUATION_INVERSION: 主观评级为 {ic_rec}，但估值模型隐含空间为 {upside * 100:+.1f}%（负空间），"
                            "且未提供结构化 model_override 覆写说明与替代目标价"
                        ),
                        impact="评级方向与模型目标价严重倒挂，导致报告自相矛盾",
                        suggested_fix="修正底层模型路由（如交易所/金融基础设施禁用 P/B-ROE），或提供经审批的结构化 model_override",
                    )
                )

            # 2b. High-conviction BUY with target price materially exceeding historical P50/P90
            hist_anchor = valuation_result.get("historical_anchor") or {}
            comp_range = hist_anchor.get("composite_price_range") if isinstance(hist_anchor, dict) else None
            hist_p50 = _safe_float(comp_range.get("mid_p50")) if isinstance(comp_range, dict) else None
            hist_p90 = first_finite(comp_range.get("high_p90"), comp_range.get("p90")) if isinstance(comp_range, dict) else None
            if is_bull and conviction == "high" and tp is not None:
                overshoot_reasons: List[str] = []
                if hist_p50 is not None and hist_p50 > 0 and tp > 1.8 * hist_p50:
                    overshoot_reasons.append(f"目标价 {tp:.2f} 超过历史 P50 ({hist_p50:.2f}) 的 {tp / hist_p50:.2f}x (>1.8x)")
                if hist_p90 is not None and hist_p90 > 0 and tp > 1.25 * hist_p90:
                    overshoot_reasons.append(f"目标价 {tp:.2f} 超过历史 P90 ({hist_p90:.2f}) 的 {tp / hist_p90:.2f}x (>1.25x)")
                if overshoot_reasons:
                    issues.append(
                        Issue(
                            severity="Warning",
                            location=thesis_loc,
                            description=(
                                f"HIGH_CONVICTION_HIST_OVERSHOOT: 高信念 {ic_rec} 标的触发历史估值上限预警（"
                                + "；".join(overshoot_reasons)
                                + "）"
                            ),
                            impact="目标价显著突破历史估值区间却维持高信念买入，存在参数系统性高估风险",
                            suggested_fix="检查保守情景目标价（WACC +100bp）并下调信念等级或降级至 WATCH/HOLD",
                        )
                    )

        # 2c. Source authority audit on key_sources
        source_urls = extract_urls_from_sources(subjective_thesis.get("key_sources"))
        if source_urls:
            src_audit = audit_case_sources(source_urls, action_rating=ic_rec)
            if src_audit.tier_3_count > 0:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=thesis_loc,
                        description=(
                            f"LOW_AUTHORITY_SOURCES: 检测到 {src_audit.tier_3_count} 条低权威聚合站/博客/门户转载来源："
                            + ", ".join(src_audit.tier_3_urls[:5])
                        ),
                        impact="低权威二次聚合来源不可直接作为核心财务或估值结论背书",
                        suggested_fix="替换为交易所原文（SEC/HKEXnews/巨潮资讯/上交所/深交所）或公司官方 IR 公告链接",
                    )
                )
            if src_audit.generic_portal_urls:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=thesis_loc,
                        description=(
                            f"GENERIC_PORTAL_SOURCE: 检测到 {len(src_audit.generic_portal_urls)} 条泛化官网首页/公告检索页链接（不计入具体一手公告证据）："
                            + ", ".join(src_audit.generic_portal_urls[:5])
                        ),
                        impact="仅引用交易所检索页或官网首页无法定位具体财报/公告原文，不具备可审计性",
                        suggested_fix="替换为具体财报 PDF、SEC EDGAR 文件或单条公告直链（含具体文档路径或公告编号）",
                    )
                )
            if not src_audit.meets_primary_threshold:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=thesis_loc,
                        description=(
                            f"INSUFFICIENT_PRIMARY_SOURCES: 评级 {ic_rec or 'N/A'} 仅包含 {src_audit.tier_1_specific_count} 条 "
                            f"具体 Tier-1 官方一手原文链接（要求 >= {src_audit.min_tier_1_required} 条）"
                        ),
                        impact="一手官方证据不足，难以支撑可执行的买入/增持决策",
                        suggested_fix="补充至少 2 条交易所/监管机构或公司官方 IR 具体公告直链作为核心证据",
                    )
                )

        # 2d. Stale prose check in core_thesis_summary (old target price or contradictory rating)
        summary_prose = str(subjective_thesis.get("core_thesis_summary") or "")
        if summary_prose and isinstance(valuation_result, dict) and valuation_result:
            mo_prose = valuation_result.get("market_outputs") or {}
            tp_prose = _safe_float(mo_prose.get("target_price")) if isinstance(mo_prose, dict) else None
            if tp_prose is not None and tp_prose > 0:
                for m_tp in re.finditer(r"(?<!保守)目标价[约]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)(?![倍%xX])", summary_prose):
                    mentioned_tp = _safe_float(m_tp.group(1).replace(",", ""))
                    if mentioned_tp is not None and abs(mentioned_tp - tp_prose) / tp_prose > 0.03:
                        issues.append(
                            Issue(
                                severity="Warning",
                                location=thesis_loc,
                                description=(
                                    f"THESIS_PROSE_STALE_TARGET: core_thesis_summary 正文提及目标价 {mentioned_tp:.2f}，"
                                    f"与最新估值结果 {tp_prose:.2f} 偏差超过 3%"
                                ),
                                impact="正文文字与估值表目标价前后矛盾",
                                suggested_fix="同步更新 core_thesis_summary 与 ic_memo.md 中的目标价与隐含空间",
                            )
                        )
                        break
            if ic_rec in {"WATCH", "HOLD", "SELL", "AVOID", "REDUCE", "UNDERPERFORM"} and any(k in summary_prose for k in ("高信念BUY", "高信念 BUY", "给予BUY", "给予 BUY")):
                issues.append(
                    Issue(
                        severity="Warning",
                        location=thesis_loc,
                        description=f"THESIS_PROSE_RATING_CONFLICT: 结构化评级已为 {ic_rec}，但 core_thesis_summary 正文仍保留旧 BUY 表述",
                        impact="评级字段与核心论点正文自相矛盾",
                        suggested_fix="同步修订 core_thesis_summary 正文以匹配当前降级后的评级",
                    )
                )

        # 2e. Reverse DCF alignment check from valuation result
        if isinstance(valuation_result, dict) and valuation_result:
            mo_al = valuation_result.get("market_outputs") or {}
            if isinstance(mo_al, dict) and mo_al.get("valuation_aligned") is False:
                issues.append(
                    Issue(
                        severity="Warning",
                        location=valuation_loc,
                        description=(
                            f"VALUATION_RDCF_MISALIGNED: {mo_al.get('valuation_aligned_reason') or '混合目标价方向与 Reverse DCF 隐含增速不一致'}"
                        ),
                        impact="混合目标价看涨但 Reverse DCF 隐含增速显著高于基准假设，存在可比倍数拉高风险",
                        suggested_fix="复核 DCF 与 Comps 权重及可比样本估值溢价",
                    )
                )

    # 3. Quarterly deterioration & Red-Team adversarial gate
    q_alerts: List[Dict[str, Any]] = []
    if isinstance(quarterly_drift, dict):
        if quarterly_drift.get("coverage_status") == "NO_QUARTERLY_DATA" and ic_rec in _BULL_IC_RATINGS:
            issues.append(
                Issue(
                    severity="Info",
                    location=drift_loc,
                    description="NO_QUARTERLY_DATA_COVERAGE: 财报台账缺少单季数据，单季恶化漂移检测未覆盖，需人工核查最新季报。",
                    impact="无法自动捕获近期单季利润率下滑或业绩放缓",
                    suggested_fix="补充最近 4–8 个单季财报数据或人工核验最新 10-Q/中报/季报",
                )
            )
        raw_alerts = quarterly_drift.get("alerts")
        if isinstance(raw_alerts, list):
            q_alerts = [a for a in raw_alerts if isinstance(a, dict)]
        for alert in q_alerts:
            sev = "Warning" if str(alert.get("severity") or "").lower() in {"high", "critical"} else "Info"
            issues.append(
                Issue(
                    severity=sev,
                    location=drift_loc,
                    description=f"QUARTERLY_DRIFT ({alert.get('code', 'ALERT')}): {alert.get('message', '')}",
                    impact="单季基本面边际恶化或深度回撤可能被累计 YTD 数据掩盖",
                    suggested_fix="在 IC Memo 与红队反方报告中逐条正面回应单季恶化与回撤成因",
                )
            )

    is_v1_premortem_only = (
        isinstance(red_team_memo, dict)
        and "pre_mortem_scenarios" in red_team_memo
        and "challenges" not in red_team_memo
    )
    if (red_team_memo is not None and not is_v1_premortem_only) or (
        red_team_memo is None
        and ic_rec in _BULL_IC_RATINGS
        and any(str(a.get("severity") or "").lower() in {"high", "critical"} for a in q_alerts)
    ):
        rt_gate = evaluate_red_team_gate(
            red_team_memo,
            proposed_rating=ic_rec,
            quarterly_alerts=q_alerts,
        )
        if not rt_gate["gate_passed"]:
            issues.append(
                Issue(
                    severity="Critical",
                    location=red_team_loc if red_team_memo is not None else thesis_loc,
                    description=(
                        f"RED_TEAM_GATE_FAILED: {ic_rec} 评级未通过独立红队挑战门禁"
                        f"（建议封顶至 {rt_gate['effective_rating_cap']}）："
                        + "；".join(rt_gate["blocking_reasons"])
                    ),
                    impact="存在未闭环的高危反方挑战或单季恶化盲区，不得维持 BUY 评级",
                    suggested_fix="补齐独立红队四大维度核查并用 Tier-1 官方一手证据回应所有高危挑战，否则降级至 HOLD/WATCH",
                )
            )

    return issues


def run_qa(
    case_dir: str | Path,
    *,
    out_path: Optional[str | Path] = None,
    skip_cpe: bool = False,
    evr_verdict_path: Optional[str | Path] = None,
    evr_verdict: Optional[Dict[str, Any]] = None,
    valuation_result_path: Optional[str | Path] = None,
    subjective_thesis_path: Optional[str | Path] = None,
    red_team_memo_path: Optional[str | Path] = None,
    quarterly_drift_path: Optional[str | Path] = None,
    write_report: bool = True,
) -> Dict[str, Any]:
    """Audit a research case directory and return the structured QA report dict."""
    case_path = Path(case_dir)
    if not case_path.exists():
        raise FileNotFoundError(f"case dir not found: {case_path}")

    eff_out = (
        Path(out_path)
        if out_path is not None
        else case_path / "integrated" / "qa_report.json"
    )

    all_issues: List[Issue] = []
    constraint_coverage = _new_constraint_coverage()
    fq_verdict: Dict[str, Any] = {}
    financial_facts: Dict[str, Any] = {}
    cpe_verdict_obj: Dict[str, Any] = {}
    claims_obj: Dict[str, Any] = {}

    try:
        # --- FQE checks ---
        fq_file_issues, paths = _check_required_files(case_path)
        all_issues.extend(fq_file_issues)

        if not fq_file_issues:
            financial_facts = _read_json(paths["normalized_financial_facts"])
            evidence_ids, evidence_issues = _read_evidence_ids(paths["normalized_evidence"])
            all_issues.extend(evidence_issues)
            adjustments = _read_json(paths["fq_adjustments"])
            red_flags_obj = _read_json(paths["fq_red_flags"])
            fq_verdict = _read_json(paths["fq_verdict"])

            all_issues.extend(_check_period_count(financial_facts, case_path))
            all_issues.extend(_check_bridge(adjustments, fq_verdict, case_path))
            all_issues.extend(_check_scores(fq_verdict, case_path))
            all_issues.extend(_check_verdict_contract(fq_verdict, case_path))
            all_issues.extend(
                _check_red_flag_evidence_refs(red_flags_obj, evidence_ids, case_path)
            )

        # --- CPE checks ---
        if not skip_cpe:
            cpe_file_issues, cpe_paths = _check_cpe_files(case_path)
            all_issues.extend(cpe_file_issues)

            cpe_dir = case_path / "competitive_positioning"
            claims_path = cpe_paths.get("claims")
            if cpe_dir.exists() and claims_path is not None and claims_path.exists():
                claims_obj = _read_json(claims_path)
                all_issues.extend(
                    _check_cpe_claims(claims_obj, case_path, constraint_coverage)
                )

            peers_path = cpe_paths.get("peer_clusters")
            if cpe_dir.exists() and peers_path is not None and peers_path.exists():
                peer_clusters_obj = _read_json(peers_path)
                all_issues.extend(_check_cpe_peer_clusters(peer_clusters_obj, case_path))

            verdict_path = cpe_paths.get("cpe_verdict")
            if cpe_dir.exists() and verdict_path is not None and verdict_path.exists():
                cpe_verdict_obj = _read_json(verdict_path)
                all_issues.extend(
                    _check_cpe_verdict(
                        cpe_verdict_obj, claims_obj, case_path, constraint_coverage
                    )
                )

            # FQE × CPE 交叉一致性（仅当两者都存在时）
            if fq_verdict and cpe_verdict_obj:
                subject_issues = _check_subject_consistency(
                    financial_facts, cpe_verdict_obj, case_path
                )
                all_issues.extend(subject_issues)
                if not any(i.severity == "Critical" for i in subject_issues):
                    all_issues.extend(
                        _check_cpe_fqe_consistency(fq_verdict, cpe_verdict_obj, case_path)
                    )

        # --- EVR FundamentalVerdict cross-engine checks ---
        resolved_evr_verdict = evr_verdict
        if resolved_evr_verdict is None:
            candidate_path = (
                Path(evr_verdict_path)
                if evr_verdict_path is not None
                else ResearchCase(case_path).evr_verdict_path
            )
            if candidate_path.exists():
                resolved_evr_verdict = _read_json(candidate_path)
        if isinstance(resolved_evr_verdict, dict) and resolved_evr_verdict:
            all_issues.extend(
                _check_evr_cross_consistency(
                    resolved_evr_verdict,
                    financial_facts,
                    fq_verdict,
                    cpe_verdict_obj,
                    case_path,
                )
            )

        # --- Valuation v10.4 + Subjective Thesis + Source Authority + Quarterly Drift + Red-Team checks ---
        val_file = _resolve_first_existing(
            case_path,
            valuation_result_path,
            ("valuation_v10_4_result.json", "valuation/valuation_summary.json", "valuation_summary.json"),
        )
        thesis_file = _resolve_first_existing(
            case_path,
            subjective_thesis_path,
            ("subjective_thesis.json", "integrated/subjective_thesis.json"),
        )
        rt_file = _resolve_first_existing(
            case_path,
            red_team_memo_path,
            ("red_team/memo.json", "integrated/red_team_memo.json"),
        )
        drift_file = _resolve_first_existing(
            case_path,
            quarterly_drift_path,
            ("normalized/quarterly_drift.json", "quarterly_drift.json"),
        )
        if any(p is not None for p in (val_file, thesis_file, rt_file, drift_file)):
            all_issues.extend(
                _check_valuation_and_thesis_consistency(
                    case_path,
                    valuation_result=_read_json(val_file) if val_file is not None else None,
                    valuation_loc=str(val_file or (case_path / "valuation_v10_4_result.json")),
                    subjective_thesis=_read_json(thesis_file) if thesis_file is not None else None,
                    thesis_loc=str(thesis_file or (case_path / "subjective_thesis.json")),
                    red_team_memo=_read_json(rt_file) if rt_file is not None else None,
                    red_team_loc=str(rt_file or (case_path / "red_team" / "memo.json")),
                    quarterly_drift=_read_json(drift_file) if drift_file is not None else None,
                    drift_loc=str(drift_file or (case_path / "normalized" / "quarterly_drift.json")),
                )
            )
    except Exception as exc:
        all_issues.append(
            Issue(
                severity="Critical",
                location=str(case_path),
                description=f"QA 运行异常：{type(exc).__name__}: {exc}",
                impact="部分检查未完成，结果可能不完整",
                suggested_fix="检查输入文件和脚本日志，修复异常后重新运行 QA",
            )
        )

    all_issues.extend(_check_v3_hard_gates(case_path, constraint_coverage))

    version_issues, version_check = _run_version_governance_checks(
        fq_verdict, cpe_verdict_obj, case_path
    )
    all_issues.extend(version_issues)

    # v10.6 Forensics & Risk Monitor Cross-Engine Gate Checks
    rc = ResearchCase(case_path)
    forensics_gate_obj: Optional[Dict[str, Any]] = None
    if rc.forensics_gate_path.exists():
        try:
            forensics_gate_obj = _read_json(rc.forensics_gate_path)
        except Exception:
            forensics_gate_obj = None

    risk_assessment_obj: Optional[Dict[str, Any]] = None
    if rc.risk_assessment_path.exists():
        try:
            risk_assessment_obj = _read_json(rc.risk_assessment_path)
        except Exception:
            risk_assessment_obj = None

    fq_grade_global = (
        str((fq_verdict or {}).get("verdict", {}).get("grade") or "").strip().upper()
        if isinstance(fq_verdict, dict)
        else ""
    )
    if isinstance(forensics_gate_obj, dict) and forensics_gate_obj:
        fg_action = str(forensics_gate_obj.get("gate_action") or "").strip().upper()
        if (fg_action == "VETO" or forensics_gate_obj.get("is_blacklisted")) and fq_grade_global in ("A", "B"):
            all_issues.append(
                Issue(
                    severity="Warning",
                    location=str(rc.forensics_gate_path),
                    description=(
                        f"跨引擎分歧：Forensics 排雷门禁为 {fg_action} "
                        f"(score={forensics_gate_obj.get('fragility_score')}, combos={forensics_gate_obj.get('combo_triggers')})，"
                        f"但 FQE 财务质量等级为 {fq_grade_global}。"
                    ),
                    impact="存在组合拳财务异动或高脆弱性风险未被 FQE 静态指标拦截",
                    suggested_fix="核查 Forensics 触发的组合拳与高风险驱动项，并在 IC 备忘录中充分披露或降级",
                )
            )

    # v10.5/v10.6 Hard Logical Conflict Veto Gate (Valuation x FQE x CPE x Forensics x RiskMonitor x IC Recommendation)
    st_path = case_path / "subjective_thesis.json"
    if st_path.exists():
        try:
            st_obj = json.loads(st_path.read_text(encoding="utf-8"))
            ic_rec = str(st_obj.get("ic_recommendation") or "").strip().upper()
            if ic_rec in _BULL_IC_RATINGS:
                from equity_valuation_risk.common.numerics import finite_float as _ff_veto

                val_up_pct = None
                val_p = case_path / "valuation_v10_4_result.json"
                snap_p = case_path / "batch_v10_4_snapshot.json"
                try:
                    if val_p.exists():
                        v_obj = json.loads(val_p.read_text(encoding="utf-8"))
                        u = _ff_veto((v_obj.get("market_outputs") or {}).get("upside")) if isinstance(v_obj, dict) else None
                        if u is not None:
                            val_up_pct = u * 100.0
                    elif snap_p.exists():
                        s_obj = json.loads(snap_p.read_text(encoding="utf-8"))
                        u_pct = _ff_veto(s_obj.get("upside_pct")) if isinstance(s_obj, dict) else None
                        if u_pct is not None:
                            val_up_pct = u_pct
                except Exception:
                    val_up_pct = None
                if val_up_pct is not None and val_up_pct < 0.0:
                    all_issues.append(
                        Issue(
                            severity="Critical",
                            location=str(st_path),
                            description=f"逻辑倒挂：量化估值空间为 {val_up_pct:+.1f}%（负安全边际），但 综合研究评级仍给 BUY。",
                            impact="存在严重模型错配或主观忽略估值约束风险",
                            suggested_fix="修复估值模型路由或下调 综合研究评级至 HOLD/WATCH",
                        )
                    )
                fqe_grade = str((fq_verdict or {}).get("verdict", {}).get("grade") or "").strip().upper() if isinstance(fq_verdict, dict) else ""
                if fqe_grade in ("C", "D"):
                    all_issues.append(
                        Issue(
                            severity="Critical",
                            location=str(st_path),
                            description=f"逻辑倒挂：FQE 财务质量等级为 {fqe_grade}，但 综合研究评级仍给 BUY。",
                            impact="高信念买入池混入财务红旗或低质量标的",
                            suggested_fix="核实 FQE 红旗并下调 综合研究评级至 ACCUMULATE/WATCH/AVOID",
                        )
                    )
                moat_s = str(st_obj.get("moat_strength") or "").strip().lower()
                moat_t = str(st_obj.get("moat_trend") or "").strip().lower()
                if moat_s == "none" or (moat_s == "narrow" and moat_t == "narrowing"):
                    all_issues.append(
                        Issue(
                            severity="Critical",
                            location=str(st_path),
                            description=f"逻辑倒挂：护城河评估为 {moat_s}/{moat_t}，但 综合研究评级仍给 BUY。",
                            impact="缺少宽/稳健护城河保护，长期复利逻辑不成立",
                            suggested_fix="下调 综合研究评级至 HOLD/WATCH/AVOID",
                        )
                    )
                if isinstance(forensics_gate_obj, dict) and (
                    str(forensics_gate_obj.get("gate_action") or "").strip().upper() == "VETO"
                    or forensics_gate_obj.get("is_blacklisted")
                ):
                    all_issues.append(
                        Issue(
                            severity="Critical",
                            location=str(rc.forensics_gate_path),
                            description=(
                                f"逻辑倒挂：Forensics 排雷门禁为 VETO "
                                f"(score={forensics_gate_obj.get('fragility_score')}, "
                                f"reasons={forensics_gate_obj.get('veto_reasons')})，但 综合研究评级仍给 BUY。"
                            ),
                            impact="核心买入池混入 Forensics 黑名单或高脆弱性排雷否决标的",
                            suggested_fix="将 综合研究评级下调至 WATCH/AVOID 或补充充分反证后重新评估",
                        )
                    )
                if isinstance(risk_assessment_obj, dict):
                    rm_action = str(risk_assessment_obj.get("gate_action") or "").strip().upper()
                    rm_rules = risk_assessment_obj.get("triggered_rule_ids") or []
                    if rm_action == "VETO":
                        all_issues.append(
                            Issue(
                                severity="Critical",
                                location=str(rc.risk_assessment_path),
                                description=(
                                    f"逻辑倒挂：Risk Monitor 触发 critical 级风控警报 "
                                    f"(rules={rm_rules})，但 综合研究评级仍给 BUY。"
                                ),
                                impact="存在退市/高质押平仓/重大商誉或股东风险等硬性风控否决项",
                                suggested_fix="核实触发的 Risk Monitor 规则并下调 综合研究评级至 WATCH/AVOID",
                            )
                        )
                    elif rm_action == "WATCH":
                        all_issues.append(
                            Issue(
                                severity="Warning",
                                location=str(rc.risk_assessment_path),
                                description=(
                                    f"高风控提示：Risk Monitor 触发 high 级警报 (rules={rm_rules})，BUY 仓位需加严约束。"
                                ),
                                impact="短期存在事件驱动或交易结构波动风险",
                                suggested_fix="在 IC 备忘录中补充风控缓解措施与仓位上限约束",
                            )
                        )
        except Exception:
            pass

    if isinstance(risk_assessment_obj, dict):
        rm_action_any = str(risk_assessment_obj.get("gate_action") or "").strip().upper()
        rm_eval = safe_int(risk_assessment_obj.get("evaluated_rules_count"), 0)
        rm_deg = safe_int(risk_assessment_obj.get("degraded_count"), 0)
        rm_deg_ratio = (rm_deg / rm_eval) if rm_eval > 0 else 0.0
        if rm_action_any == "DEGRADED" or (rm_eval > 0 and rm_deg_ratio >= 0.50):
            all_issues.append(
                Issue(
                    severity="Warning",
                    location=str(rc.risk_assessment_path),
                    description=(
                        f"风控覆盖不足（DEGRADED）：Risk Monitor 有 {rm_deg}/{rm_eval} 条规则"
                        f"（{rm_deg_ratio:.1%}）处于降级状态，当前未触发警报不代表零风险。"
                    ),
                    impact="超过半数风控规则缺少有效输入特征，可能遗漏股权质押、大股东减持或交易结构风险",
                    suggested_fix="补充缺失的交易/治理/公告特征源，并在 IC 决策前人工核验未覆盖风控项",
                )
            )

    has_critical = any(i.severity == "Critical" for i in all_issues)
    has_warning = any(i.severity == "Warning" for i in all_issues)
    if has_critical:
        qa_verdict = "Fail"
    elif has_warning:
        qa_verdict = "Pass with Issues"
    else:
        qa_verdict = "Pass"

    severity_counts = {"Critical": 0, "Warning": 0, "Info": 0}
    for item in all_issues:
        severity_counts[item.severity] = severity_counts.get(item.severity, 0) + 1

    evaluated = constraint_coverage.get("evaluated", 0)
    passed = constraint_coverage.get("passed", 0)
    report: Dict[str, Any] = {
        "case": str(case_path),
        "qa_verdict": qa_verdict,
        "issue_count": len(all_issues),
        "severity_counts": severity_counts,
        "version_check": version_check,
        "constraint_coverage": {
            "evaluated": evaluated,
            "passed": passed,
            "coverage_rate": round(passed / evaluated, 4) if evaluated > 0 else 1.0,
            "by_rule": constraint_coverage.get("by_rule", {}),
        },
        "issues": [i.to_dict() for i in all_issues],
    }

    if write_report:
        eff_out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(eff_out, report)
        record_module_status(
            case_path,
            "qa",
            status="completed" if qa_verdict != "Fail" else "failed",
            artifacts={"qa_report": str(eff_out)},
            summary={
                "qa_verdict": qa_verdict,
                "severity_counts": severity_counts,
            },
        )

    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="evr research qa",
        description="Deep Research QA: audit a research case directory outputs.",
    )
    ap.add_argument("--case", required=True, help="Case directory path.")
    ap.add_argument(
        "--out",
        default=None,
        help="Output JSON path for QA report. Default: <case>/integrated/qa_report.json",
    )
    ap.add_argument(
        "--skip-cpe",
        action="store_true",
        help="Skip CPE checks even if competitive_positioning/ exists.",
    )
    ap.add_argument(
        "--evr-verdict",
        default=None,
        help="Optional path to EVR FundamentalVerdict JSON for cross-engine checks.",
    )
    args = ap.parse_args(list(argv) if argv is not None else None)

    report = run_qa(
        args.case,
        out_path=args.out,
        skip_cpe=args.skip_cpe,
        evr_verdict_path=args.evr_verdict,
        write_report=True,
    )
    print(strict_json_dumps(report))
    return 0 if report["qa_verdict"] in ("Pass", "Pass with Issues") else 2
