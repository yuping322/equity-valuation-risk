"""Deterministic fundamental IC portfolio decision ranker and action-tier classifier.

Pure subjective-fundamental decision synthesizer (zero quantitative/technical/flow signals).
Combines audited outputs across ``valuation``, ``fqe``, ``quarterly_drift``, ``red_team``,
and ``qa`` to separate genuinely actionable core opportunities from value traps or
unverified high-upside outliers.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_BEARISH_OR_HOLD_RATINGS = frozenset({"HOLD", "SELL", "AVOID", "REDUCE", "UNDERPERFORM"})
_BULLISH_RATINGS = frozenset({"BUY", "STRONG BUY", "STRONG_BUY", "ACCUMULATE", "OUTPERFORM", "OVERWEIGHT"})
_FAILING_QA_VERDICTS = frozenset({"FAIL", "FAILED", "BLOCKED", "VETO", "REJECT", "REJECTED"})


@dataclass(frozen=True)
class ICRankedCandidate:
    """Decision-ready fundamental summary for a single researched company."""

    symbol: str
    name: str
    market: str
    currency: str
    current_price: float | None
    target_price: float | None
    conservative_target_price: float | None
    upside: float | None
    conservative_upside: float | None
    fqe_grade: str
    fqe_score: float | None
    rdcf_implied_cagr: float | None
    rdcf_base_growth: float | None
    valuation_aligned: bool
    qa_verdict: str
    critical_count: int
    warning_count: int
    has_sq_deterioration: bool
    has_hist_overshoot: bool
    has_method_divergence: bool
    decision_tier: str  # "TIER_A_CORE_BUY" | "TIER_B_ACCUMULATE" | "TIER_C_WATCH" | "TIER_D_HOLD_AVOID"
    composite_score: float
    entry_price_cap: float | None
    disqualifiers: tuple[str, ...] = ()
    strengths: tuple[str, ...] = ()
    kill_switches: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "market": self.market,
            "currency": self.currency,
            "current_price": self.current_price,
            "target_price": self.target_price,
            "conservative_target_price": self.conservative_target_price,
            "upside": self.upside,
            "conservative_upside": self.conservative_upside,
            "fqe_grade": self.fqe_grade,
            "fqe_score": self.fqe_score,
            "rdcf_implied_cagr": self.rdcf_implied_cagr,
            "rdcf_base_growth": self.rdcf_base_growth,
            "valuation_aligned": self.valuation_aligned,
            "qa_verdict": self.qa_verdict,
            "critical_count": self.critical_count,
            "warning_count": self.warning_count,
            "has_sq_deterioration": self.has_sq_deterioration,
            "has_hist_overshoot": self.has_hist_overshoot,
            "has_method_divergence": self.has_method_divergence,
            "decision_tier": self.decision_tier,
            "composite_score": self.composite_score,
            "entry_price_cap": self.entry_price_cap,
            "disqualifiers": list(self.disqualifiers),
            "strengths": list(self.strengths),
            "kill_switches": list(self.kill_switches),
        }


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return int(num)


def _read_json_optional(path: Path) -> dict[str, Any]:
    if not path.exists() or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def evaluate_case_for_ic(case_dir: str | Path) -> ICRankedCandidate:
    """Evaluate a single audited research case directory into a decision-ready IC candidate."""
    root = Path(case_dir)
    val = _read_json_optional(root / "valuation_v10_4_result.json")
    if not val:
        val = _read_json_optional(root / "valuation_summary.json")
    thesis = _read_json_optional(root / "subjective_thesis.json")
    fqe = _read_json_optional(root / "financial_quality" / "verdict.json")
    qa = _read_json_optional(root / "integrated" / "qa_report.json")
    drift = _read_json_optional(root / "normalized" / "quarterly_drift.json")
    rt_memo = _read_json_optional(root / "red_team" / "memo.json")
    evr_verdict = _read_json_optional(root / "raw" / "evr" / "verdict.json")
    ledger = _read_json_optional(root / "ledger.json")
    fg_gate = _read_json_optional(root / "forensics" / "forensics_gate.json")
    rm_assess = _read_json_optional(root / "risk_monitor" / "risk_assessment.json")

    raw_meta = val.get("meta")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    raw_mo = val.get("market_outputs")
    mo: dict[str, Any] = raw_mo if isinstance(raw_mo, dict) else {}
    raw_rdcf = val.get("reverse_dcf")
    rdcf: dict[str, Any] = raw_rdcf if isinstance(raw_rdcf, dict) else {}
    raw_val_issues = val.get("issues")
    val_issues: dict[str, Any] = raw_val_issues if isinstance(raw_val_issues, dict) else {}
    raw_warns = val_issues.get("warnings")
    val_warns = [str(w) for w in raw_warns] if isinstance(raw_warns, list) else []

    raw_evr_exp = evr_verdict.get("expectations")
    evr_exp: dict[str, Any] = raw_evr_exp if isinstance(raw_evr_exp, dict) else {}
    raw_evr_band = evr_exp.get("clean_epv_band")
    evr_band: dict[str, Any] = raw_evr_band if isinstance(raw_evr_band, dict) else {}
    raw_ledger_md = ledger.get("market_data")
    ledger_md: dict[str, Any] = raw_ledger_md if isinstance(raw_ledger_md, dict) else {}

    from equity_valuation_risk.common.numerics import strip_exchange_suffix
    symbol = strip_exchange_suffix(
        thesis.get("symbol") or meta.get("symbol") or evr_verdict.get("symbol") or ledger.get("symbol") or root.name
    )
    name = str(thesis.get("name") or meta.get("company") or evr_verdict.get("name") or ledger.get("name") or symbol)
    market = str(meta.get("listing_market") or thesis.get("market") or ledger.get("market") or "CN").upper()
    if market == "A":
        market = "CN"
    raw_market = val.get("market")
    market_dict: dict[str, Any] = raw_market if isinstance(raw_market, dict) else {}
    currency = str(val.get("currency") or meta.get("currency") or market_dict.get("trading_currency") or "CNY")

    cur_px = _safe_float(mo.get("current_price"))
    if cur_px is None:
        cur_px = _safe_float(ledger_md.get("price"))
    tp = _safe_float(mo.get("target_price"))
    if tp is None:
        tp = _safe_float(evr_exp.get("clean_epv_per_share"))
    cons_tp = _safe_float(mo.get("conservative_target_price"))
    if cons_tp is None:
        cons_tp = _safe_float(evr_band.get("wacc_high"))
    upside = _safe_float(mo.get("upside"))
    if upside is None and tp is not None and cur_px is not None and cur_px > 0:
        upside = round(tp / cur_px - 1.0, 4)
    cons_upside = _safe_float(mo.get("conservative_upside"))
    if cons_upside is None and cons_tp is not None and cur_px is not None and cur_px > 0:
        cons_upside = round(cons_tp / cur_px - 1.0, 4)
    # For financials (P/B-ROE), conservative_target_price is None; use 0.85x target_price as stress proxy
    eff_cons_tp = (
        cons_tp
        if cons_tp is not None
        else (round(tp * 0.85, 2) if (tp is not None and tp > 0) else None)
    )
    eff_cons_upside = (
        cons_upside
        if cons_upside is not None
        else (
            round(eff_cons_tp / cur_px - 1.0, 4)
            if (eff_cons_tp is not None and cur_px is not None and cur_px > 0)
            else None
        )
    )

    raw_fqe_verdict = fqe.get("verdict")
    fqe_verdict_dict: dict[str, Any] = raw_fqe_verdict if isinstance(raw_fqe_verdict, dict) else {}
    raw_fqe_scores = fqe.get("scores")
    fqe_scores_dict: dict[str, Any] = raw_fqe_scores if isinstance(raw_fqe_scores, dict) else {}
    fqe_grade = str(fqe_verdict_dict.get("grade") or fqe.get("grade") or "N/A").strip().upper()
    fqe_score = _safe_float(fqe_scores_dict.get("overall"))
    if fqe_score is None:
        fqe_score = _safe_float(fqe.get("overall_score"))
    if fqe_score is not None:
        if fqe_score > 1.0:
            fqe_score = fqe_score / 100.0
        fqe_score = max(0.0, min(1.0, fqe_score))

    rdcf_cagr = _safe_float(rdcf.get("implied_revenue_cagr"))
    if rdcf_cagr is None:
        rdcf_cagr = _safe_float(evr_exp.get("implied_5y_fcf_cagr"))
    rdcf_base = _safe_float(rdcf.get("base_avg_revenue_growth"))
    if rdcf_base is None and rdcf_cagr is not None and evr_exp:
        rdcf_base = 0.0
    raw_val_aligned = mo.get("valuation_aligned", True)
    if isinstance(raw_val_aligned, str):
        val_aligned = raw_val_aligned.strip().lower() not in {"false", "0", "no", "off", ""}
    elif raw_val_aligned is None:
        val_aligned = True
    else:
        val_aligned = bool(raw_val_aligned)

    qa_verdict = str(qa.get("qa_verdict") or "Unknown")
    qa_verdict_failed = qa_verdict.strip().upper() in _FAILING_QA_VERDICTS
    raw_sev = qa.get("severity_counts")
    sev_counts: dict[str, Any] = raw_sev if isinstance(raw_sev, dict) else {}
    crit_cnt = max(0, _safe_int(sev_counts.get("Critical"), 0))
    warn_cnt = max(0, _safe_int(sev_counts.get("Warning"), 0))

    has_sq_det = bool(drift.get("has_high_severity_alert", False))
    has_hist_ov = any(
        "TARGET_VS_HIST_ANCHOR_DIVERGENCE" in w or "高出历史 P90" in w for w in val_warns
    )
    has_mdiv = any("METHOD_DIVERGENCE" in w for w in val_warns)

    unresolved_rt = False
    raw_challenges = rt_memo.get("challenges")
    if isinstance(raw_challenges, list):
        for ch in raw_challenges:
            if (
                isinstance(ch, dict)
                and str(ch.get("severity") or "").lower() in {"high", "critical"}
                and not ch.get("resolved")
            ):
                unresolved_rt = True
    elif isinstance(rt_memo, dict) and "pre_mortem_scenarios" in rt_memo:
        from equity_valuation_risk.deep_research.red_team import adjudicate_red_team

        adj = adjudicate_red_team(rt_memo)
        if not bool(adj.get("buy_allowed", False)):
            unresolved_rt = True

    disqualifiers: list[str] = []
    strengths: list[str] = []
    kill_switches: list[str] = []

    if crit_cnt > 0:
        disqualifiers.append(f"QA 存在 {crit_cnt} 项 Critical 阻断")
    elif qa_verdict_failed:
        disqualifiers.append(f"QA 终审未通过（qa_verdict={qa_verdict}）")
    if unresolved_rt:
        disqualifiers.append("存在未闭环的高危/致命红队挑战（如政策/税率断崖）")
    if has_sq_det:
        disqualifiers.append("单季基本面显著恶化（净利增速较 YTD 放缓 >15pct 或利润率创 3 年新低）")
    if not val_aligned:
        disqualifiers.append("混合目标价方向与 Reverse DCF 隐含增速背离")
    if has_hist_ov:
        disqualifiers.append("目标价显著突破历史 P50 (1.8x) 或 P90 上限")
    if has_mdiv:
        disqualifiers.append("DCF 与可比估值方法分歧超过 2.0x")
    if fqe_grade in {"C", "D", "F"}:
        disqualifiers.append(f"FQE 盈利质量评级偏低（{fqe_grade} 级）")
    if eff_cons_upside is not None and eff_cons_upside < 0.05:
        disqualifiers.append(
            f"保守压力情景（WACC +100bp）安全边际不足（{eff_cons_upside * 100:+.1f}%）"
        )

    # Strengths
    if eff_cons_upside is not None and eff_cons_upside >= 0.20:
        strengths.append(f"保守情景仍具显著安全边际（{eff_cons_upside * 100:+.1f}%）")
    if fqe_grade in {"A", "B"} and fqe_score is not None and fqe_score >= 0.70:
        strengths.append(f"盈利质量扎实（FQE {fqe_grade} 级 / {fqe_score:.2f}）")
    if rdcf_cagr is not None and rdcf_base is not None and rdcf_cagr < rdcf_base - 0.05:
        strengths.append(
            f"市场预期充分悲观（Reverse DCF 隐含 {rdcf_cagr * 100:+.1f}% vs 基准 {rdcf_base * 100:+.1f}%）"
        )
    if tp is not None and cur_px is not None and not has_mdiv and not has_hist_ov and val_aligned:
        strengths.append("多维估值锚一致（无方法分歧、无历史分位越界）")

    # Kill switches
    raw_risks = thesis.get("key_risks")
    if isinstance(raw_risks, list):
        for risk in raw_risks[:2]:
            if isinstance(risk, str) and risk.strip():
                kill_switches.append(risk.strip()[:120])

    # Composite fundamental decision score (0-100, transparent additive weights)
    # 1. Conservative Margin of Safety (0-35 pts, capped at +60% conservative upside)
    mos_pts = 0.0
    if eff_cons_upside is not None:
        mos_pts = max(0.0, min(35.0, (eff_cons_upside / 0.60) * 35.0))
    # 2. Earnings Quality FQE (0-30 pts; distinguish explicit 0.0 from missing None)
    eff_fqe = fqe_score if fqe_score is not None else 0.5
    fqe_pts = max(0.0, min(30.0, eff_fqe * 30.0))
    # 3. Expectations Asymmetry / Reverse DCF pessimism (0-15 pts)
    rdcf_pts = 7.5
    if rdcf_cagr is not None and rdcf_base is not None:
        gap = rdcf_base - rdcf_cagr
        rdcf_pts = max(0.0, min(15.0, 7.5 + (gap / 0.15) * 7.5))
    # 4. Valuation & Risk Hygiene (20 pts minus penalties)
    hygiene_pts = 20.0
    if has_mdiv:
        hygiene_pts -= 6.0
    if has_hist_ov:
        hygiene_pts -= 6.0
    if not val_aligned:
        hygiene_pts -= 8.0
    if has_sq_det:
        hygiene_pts -= 10.0
    if unresolved_rt:
        hygiene_pts -= 10.0
    if crit_cnt > 0 or qa_verdict_failed:
        hygiene_pts -= 15.0
    hygiene_pts = max(0.0, hygiene_pts)

    score = round(mos_pts + fqe_pts + rdcf_pts + hygiene_pts, 1)

    # Upstream EVR / Forensics / Risk Monitor hard gates (when present in deep research case)
    raw_qog = evr_verdict.get("quant_only_gate")
    qog_action = str((raw_qog if isinstance(raw_qog, dict) else {}).get("action") or "").strip().upper()
    fg_action = str(fg_gate.get("gate_action") or fg_gate.get("action") or "").strip().upper()
    rm_action = str(rm_assess.get("gate_action") or "").strip().upper()
    rm_trig_cnt = max(0, _safe_int(rm_assess.get("triggered_count"), 0))
    evr_regime = str(evr_exp.get("regime_label") or "").strip().upper()

    gate_veto = qog_action in {"VETO", "REDUCE"} or fg_action in {"VETO", "REDUCE"} or rm_action in {"VETO", "REDUCE"}
    gate_watch = (
        qog_action == "WATCH"
        or fg_action == "WATCH"
        or rm_action == "WATCH"
        or rm_trig_cnt > 0
    )
    if qog_action in {"VETO", "REDUCE", "WATCH"}:
        disqualifiers.append(f"EVR 核心门禁未通过（quant_only_gate={qog_action}）")
    if fg_action in {"VETO", "REDUCE", "WATCH"}:
        disqualifiers.append(f"排雷排毒门禁预警（forensics_gate={fg_action}）")
    if rm_action in {"VETO", "REDUCE", "WATCH"} or rm_trig_cnt > 0:
        disqualifiers.append(f"风险监控触发告警（risk_monitor={rm_action or 'ALERT'}, triggered={rm_trig_cnt}）")

    # Action tier assignment (hard gates strictly enforced)
    ic_rec = str(thesis.get("ic_recommendation") or "").strip().upper()
    if not ic_rec and evr_verdict:
        if gate_veto:
            ic_rec = "AVOID"
        elif gate_watch:
            ic_rec = "WATCH"
        elif qog_action == "PASS" and fg_action in {"PASS", ""}:
            if (
                eff_cons_upside is not None
                and eff_cons_upside >= 0.10
                and evr_regime not in {"VALUE_TRAP", "EXPECTATION_CROWDED", "GROWTH_PRICED_IN", "UNSUPPORTED"}
            ):
                ic_rec = "BUY"
            else:
                ic_rec = "WATCH"

    hard_blocked = (
        crit_cnt > 0
        or qa_verdict_failed
        or unresolved_rt
        or has_sq_det
        or not val_aligned
        or fqe_grade in {"C", "D", "F"}
        or gate_veto
        or gate_watch
    )
    if (
        ic_rec in _BEARISH_OR_HOLD_RATINGS
        or crit_cnt > 0
        or qa_verdict_failed
        or fqe_grade in {"D", "F"}
        or gate_veto
    ):
        tier = "TIER_D_HOLD_AVOID"
    elif (
        not hard_blocked
        and not has_hist_ov
        and not has_mdiv
        and eff_cons_upside is not None
        and eff_cons_upside >= 0.15
        and score >= 72.0
        and ic_rec in _BULLISH_RATINGS
    ):
        tier = "TIER_A_CORE_BUY"
    elif (
        not hard_blocked
        and not has_hist_ov
        and not has_mdiv
        and eff_cons_upside is not None
        and eff_cons_upside >= 0.10
        and score >= 60.0
        and ic_rec in _BULLISH_RATINGS
    ):
        tier = "TIER_B_ACCUMULATE"
    elif (
        ic_rec == "WATCH"
        or gate_watch
        or has_sq_det
        or unresolved_rt
        or has_hist_ov
        or (fqe_grade == "C" and ic_rec in _BULLISH_RATINGS and val_aligned)
    ):
        tier = "TIER_C_WATCH"
    else:
        tier = "TIER_D_HOLD_AVOID"

    entry_cap = round(eff_cons_tp * 0.85, 2) if (eff_cons_tp is not None and eff_cons_tp > 0) else None

    return ICRankedCandidate(
        symbol=symbol,
        name=name,
        market=market,
        currency=currency,
        current_price=cur_px,
        target_price=tp,
        conservative_target_price=eff_cons_tp,
        upside=upside,
        conservative_upside=eff_cons_upside,
        fqe_grade=fqe_grade,
        fqe_score=round(fqe_score, 4) if fqe_score is not None else None,
        rdcf_implied_cagr=round(rdcf_cagr, 4) if rdcf_cagr is not None else None,
        rdcf_base_growth=round(rdcf_base, 4) if rdcf_base is not None else None,
        valuation_aligned=val_aligned,
        qa_verdict=qa_verdict,
        critical_count=crit_cnt,
        warning_count=warn_cnt,
        has_sq_deterioration=has_sq_det,
        has_hist_overshoot=has_hist_ov,
        has_method_divergence=has_mdiv,
        decision_tier=tier,
        composite_score=score,
        entry_price_cap=entry_cap,
        disqualifiers=tuple(disqualifiers),
        strengths=tuple(strengths),
        kill_switches=tuple(kill_switches),
    )


def rank_ic_portfolio(case_dirs: Sequence[str | Path]) -> dict[str, Any]:
    """Rank a batch of audited research cases into actionable buy-side decision tiers."""
    candidates = []
    failed_cases: list[dict[str, str]] = []
    for d in case_dirs:
        try:
            candidates.append(evaluate_case_for_ic(d))
        except Exception as exc:
            failed_cases.append({"case_dir": str(d), "error": f"{type(exc).__name__}: {exc}"})
    tier_order = {
        "TIER_A_CORE_BUY": 0,
        "TIER_B_ACCUMULATE": 1,
        "TIER_C_WATCH": 2,
        "TIER_D_HOLD_AVOID": 3,
    }
    candidates.sort(key=lambda c: (tier_order.get(c.decision_tier, 9), -c.composite_score, c.symbol))

    tier_counts: dict[str, int] = {}
    for c in candidates:
        tier_counts[c.decision_tier] = tier_counts.get(c.decision_tier, 0) + 1

    out: dict[str, Any] = {
        "total_cases": len(candidates),
        "tier_counts": tier_counts,
        "ranked_candidates": [c.to_dict() for c in candidates],
    }
    if failed_cases:
        out["failed_cases"] = failed_cases
    return out
