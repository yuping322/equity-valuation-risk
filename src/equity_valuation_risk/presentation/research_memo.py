"""Subjective Investment Committee (IC) Memo Markdown renderer for Research Cases.

Decoupled from ``core/`` internals: consumes only plain dicts or reads standard
JSON artifacts materialized in a research case directory. Gracefully omits or
marks modules that were not run, supporting independent module execution.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from equity_valuation_risk.common.numerics import atomic_write_text
from typing import Any


def _read_optional_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _esc(val: Any) -> str:
    if val is None:
        return "N/A"
    text = str(val).replace("\r\n", " ").replace("\n", " ").replace("|", "\\|").strip()
    return text if text else "N/A"


def _fmt_num(val: Any, decimals: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        num = float(val)
        if not math.isfinite(num):
            return "N/A"
        return f"{num:,.{decimals}f}"
    except (TypeError, ValueError):
        return _esc(val)


def _fmt_pct(val: Any, decimals: int = 1) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        num = float(val)
        if not math.isfinite(num):
            return "N/A"
        return f"{num * 100:.{decimals}f}%"
    except (TypeError, ValueError):
        return _esc(val)


def _infer_subject(
    subject: dict[str, Any] | None,
    evr_verdict: dict[str, Any] | None,
    fq_verdict: dict[str, Any] | None,
    cpe_verdict: dict[str, Any] | None,
    manifest: dict[str, Any] | None,
) -> dict[str, str]:
    sub = dict(subject or {})
    if manifest and isinstance(manifest.get("subject"), dict):
        for k, v in manifest["subject"].items():
            sub.setdefault(k, v)
    cpe_sub = (cpe_verdict or {}).get("subject") if isinstance(cpe_verdict, dict) else None
    ticker = (
        sub.get("ticker")
        or (cpe_sub.get("ticker") if isinstance(cpe_sub, dict) else None)
        or (evr_verdict or {}).get("symbol")
        or (fq_verdict or {}).get("company")
        or "N/A"
    )
    name = (
        sub.get("name")
        or (cpe_sub.get("name") if isinstance(cpe_sub, dict) else None)
        or (evr_verdict or {}).get("name")
        or (fq_verdict or {}).get("company")
        or ticker
    )
    as_of = (
        sub.get("as_of_date")
        or (evr_verdict or {}).get("decision_at")
        or (evr_verdict or {}).get("as_of")
        or (fq_verdict or {}).get("as_of_date")
        or (cpe_verdict or {}).get("as_of_date")
        or "N/A"
    )
    return {
        "ticker": str(ticker),
        "name": str(name),
        "as_of_date": str(as_of),
    }


def render_research_memo(
    *,
    subject: dict[str, Any] | None = None,
    manifest: dict[str, Any] | None = None,
    evr_verdict: dict[str, Any] | None = None,
    evr_dossier: dict[str, Any] | None = None,
    forensics_gate: dict[str, Any] | None = None,
    risk_assessment: dict[str, Any] | None = None,
    fq_verdict: dict[str, Any] | None = None,
    fq_adjustments: dict[str, Any] | None = None,
    fq_red_flags: dict[str, Any] | None = None,
    cpe_market_map: dict[str, Any] | None = None,
    cpe_peer_clusters: dict[str, Any] | None = None,
    cpe_claims: dict[str, Any] | None = None,
    cpe_verdict: dict[str, Any] | None = None,
    valuation_summary: dict[str, Any] | None = None,
    qa_report: dict[str, Any] | None = None,
) -> str:
    """Render a unified subjective IC research memo in Markdown from case artifacts."""
    sub = _infer_subject(subject, evr_verdict, fq_verdict, cpe_verdict, manifest)
    lines: list[str] = []

    lines.append(f"# 基本面研究工作底稿（Model Draft）：{_esc(sub['name'])}（{_esc(sub['ticker'])}）")
    lines.append("")
    lines.append("> **使用说明**：本底稿由自动化量化模型与规则引擎生成，属于待人工尽调的初筛研究线索，不构成买方投委会（IC）正式投资评级。")
    lines.append("")
    lines.append(f"- **研究基准日**：`{_esc(sub['as_of_date'])}`")
    lines.append("")

    # --- Executive Summary Table ---
    evr_gate = "未运行"
    if isinstance(evr_verdict, dict):
        aug = (evr_verdict.get("augmented_gate") or {}).get("action")
        qnt = (evr_verdict.get("quant_only_gate") or {}).get("action")
        evr_gate = f"{aug or qnt or 'N/A'}" + (f" (quant: {qnt})" if aug and qnt and aug != qnt else "")

    fq_grade = "未运行"
    if isinstance(fq_verdict, dict):
        v_blk = fq_verdict.get("verdict") or {}
        overall = (fq_verdict.get("scores") or {}).get("overall")
        fq_grade = f"Grade {v_blk.get('grade', 'N/A')} (overall={_fmt_num(overall)})"

    cpe_summary = "未运行"
    pd_view_str = "未运行"
    if isinstance(cpe_verdict, dict):
        pos = cpe_verdict.get("position", "N/A")
        moat = cpe_verdict.get("moat_assessment") or {}
        cpe_summary = f"{pos} | 护城河: {moat.get('moat_strength', 'N/A')} ({moat.get('moat_trend', 'N/A')})"
        pd_blk = cpe_verdict.get("premium_discount_view") or {}
        pd_view_str = str(pd_blk.get("direction", "N/A"))

    qa_summary = "未运行"
    if isinstance(qa_report, dict):
        counts = qa_report.get("severity_counts") or {}
        qa_summary = (
            f"{qa_report.get('qa_verdict', 'N/A')} "
            f"(Critical={counts.get('Critical', 0)}, Warning={counts.get('Warning', 0)}, Info={counts.get('Info', 0)})"
        )

    lines.append("## 核心结论总览")
    lines.append("")
    lines.append("| 维度 | 状态 / 结论 |")
    lines.append("|---|---|")
    fg_summary = "未运行"
    if isinstance(forensics_gate, dict):
        combos = forensics_gate.get("combo_triggers") or []
        combo_txt = f" | 组合拳: {', '.join(combos)}" if combos else ""
        fg_summary = (
            f"{forensics_gate.get('gate_action', 'N/A')} "
            f"(score={_fmt_num(forensics_gate.get('fragility_score'), 1)}, "
            f"{forensics_gate.get('band', 'N/A')}, haircut={_fmt_num(forensics_gate.get('valuation_haircut_pct'), 0)}%{combo_txt})"
        )

    rm_summary = "未运行"
    if isinstance(risk_assessment, dict):
        rm_rules = risk_assessment.get("triggered_rule_ids") or []
        rm_rule_txt = f" [{', '.join(rm_rules)}]" if rm_rules else ""
        rm_summary = (
            f"{risk_assessment.get('gate_action', 'N/A')} "
            f"(max_severity={risk_assessment.get('max_severity', 'clear')}, "
            f"triggered={risk_assessment.get('triggered_count', 0)}{rm_rule_txt})"
        )

    lines.append(f"| EVR 量化门禁 | {_esc(evr_gate)} |")
    lines.append(f"| Forensics 财务排雷 | {_esc(fg_summary)} |")
    lines.append(f"| Risk Monitor 交易风控 | {_esc(rm_summary)} |")
    lines.append(f"| FQE 盈利质量 | {_esc(fq_grade)} |")
    lines.append(f"| CPE 竞争定位与护城河 | {_esc(cpe_summary)} |")
    lines.append(f"| CPE 估值溢折价观点 | {_esc(pd_view_str)} |")
    lines.append(f"| Deep Research QA | {_esc(qa_summary)} |")
    lines.append("")

    # --- Section 1: EVR Core Quantitative Base ---
    lines.append("## 一、EVR 量化底座与排雷门禁")
    lines.append("")
    if isinstance(evr_verdict, dict):
        aug_gate = evr_verdict.get("augmented_gate") or {}
        norm = evr_verdict.get("normalized") or {}
        exp = evr_verdict.get("expectations") or {}
        lines.append("| 核心指标 | 数值 |")
        lines.append("|---|---|")
        is_financial_arch = (
            str(evr_verdict.get("archetype") or "").upper() == "FINANCIAL"
            or norm.get("archetype_supported") is False
        )
        gate_label = (
            f"{_esc(aug_gate.get('action'))}（金融有限口径，待人工核验银行/险企指标）"
            if is_financial_arch and str(aug_gate.get("action") or "").upper() == "PASS"
            else _esc(aug_gate.get("action"))
        )
        lines.append(f"| 最终门禁 / 仓位上限 | {gate_label} / {_fmt_pct(aug_gate.get('max_weight_cap'))} |")
        lines.append(f"| 脆弱度分数 / 区间 | {_fmt_num(aug_gate.get('fragility_score'))} ({_esc(aug_gate.get('band'))}) |")
        if is_financial_arch:
            lines.append("| 工业盈利口径 (ROIC/NOPAT/FCF) | N/A（金融分型不适用，应采用 ROE / NIM / 不良率 / 拨备覆盖率 / CET1 核验） |")
        else:
            roic_str = (
                "N/A（净投入资本为负或趋近于零，不适用 ROIC）"
                if norm.get("clean_roic") is None
                and norm.get("clean_roic_status") == "negative_or_near_zero_invested_capital"
                else _fmt_pct(norm.get("clean_roic"))
            )
            lines.append(f"| Clean ROIC | {roic_str} |")
            lines.append(f"| Clean NOPAT / Clean FCF | {_fmt_num(norm.get('clean_nopat'))} / {_fmt_num(norm.get('clean_fcf'))} |")
            lines.append(f"| Clean 净债务 | {_fmt_num(norm.get('clean_net_debt'))} |")
        if isinstance(exp, dict) and exp:
            implied_g = None
            for _ig_key in (
                "implied_5y_fcf_cagr",
                "implied_revenue_cagr",
                "implied_growth_rate",
                "implied_cagr",
                "reverse_dcf_implied_growth",
            ):
                if exp.get(_ig_key) is not None:
                    implied_g = exp.get(_ig_key)
                    break
            if implied_g is None and isinstance(valuation_summary, dict):
                _rdcf = valuation_summary.get("reverse_dcf")
                if isinstance(_rdcf, dict) and _rdcf.get("implied_revenue_cagr") is not None:
                    implied_g = _rdcf.get("implied_revenue_cagr")
            lines.append(f"| 市场隐含增长率 (Reverse DCF) | {_fmt_pct(implied_g)} |")
            if exp.get("clean_epv_per_share") is not None:
                lines.append(f"| Clean EPV / 资产底线 (每股) | {_fmt_num(exp.get('clean_epv_per_share'))} / {_fmt_num(exp.get('clean_asset_floor_per_share'))} |")
        lines.append("")

        veto_reasons = aug_gate.get("veto_reasons") or []
        warnings = aug_gate.get("warnings") or []
        if veto_reasons:
            lines.append("**否决原因（Veto Reasons）**：")
            for item in veto_reasons:
                lines.append(f"- {_esc(item)}")
            lines.append("")
        if warnings:
            lines.append("**量化风险提示（Warnings）**：")
            for item in warnings:
                lines.append(f"- {_esc(item)}")
            lines.append("")
    else:
        lines.append("_未运行 EVR 确定性管线（可独立通过 `evr research run --ledger ...` 或 `evr evaluate` 补充）。_")
        lines.append("")

    if isinstance(evr_dossier, dict):
        triggers = evr_dossier.get("quantitative_triggers") or []
        if triggers:
            lines.append(f"**待核查异常清单（Investigation Dossier，共 {len(triggers)} 项）**：")
            for trig in triggers:
                code = trig.get("trigger_code", "N/A")
                sev = trig.get("severity", "N/A")
                prompt = trig.get("agent_task") or trig.get("description") or ""
                lines.append(f"- `[{sev}] {code}`：{_esc(prompt)}")
            lines.append("")

    if isinstance(forensics_gate, dict) or isinstance(risk_assessment, dict):
        lines.append("### 1.3 Forensics 组合排雷与 Risk Monitor 交易风控")
        lines.append("")
        if isinstance(forensics_gate, dict):
            subs = forensics_gate.get("subscores") or {}
            sub_txt = ", ".join(f"{k}={_fmt_num(v, 1)}" for k, v in subs.items()) if subs else "N/A"
            lines.append(
                f"- **Forensics 门禁**：`{_esc(forensics_gate.get('gate_action'))}` "
                f"（脆弱性评分 `{_fmt_num(forensics_gate.get('fragility_score'), 1)}`，"
                f"区间 `{_esc(forensics_gate.get('band'))}`，估值折扣 `{_fmt_num(forensics_gate.get('valuation_haircut_pct'), 0)}%`，"
                f"分项：{sub_txt}）"
            )
            if forensics_gate.get("combo_triggers"):
                lines.append(f"- **触发组合拳**：`{', '.join(str(x) for x in forensics_gate['combo_triggers'])}`")
            if forensics_gate.get("veto_reasons"):
                lines.append(f"- **Forensics 否决原因**：{'; '.join(str(x) for x in forensics_gate['veto_reasons'])}")
        if isinstance(risk_assessment, dict):
            lines.append(
                f"- **Risk Monitor 风控**：`{_esc(risk_assessment.get('gate_action'))}` "
                f"（最高级别 `{_esc(risk_assessment.get('max_severity'))}`，"
                f"已评估 `{risk_assessment.get('evaluated_rules_count', 0)}` 条规则，"
                f"触发 `{risk_assessment.get('triggered_count', 0)}` 条 / 清除 `{risk_assessment.get('clear_count', 0)}` 条）"
            )
            for alert in risk_assessment.get("triggered_alerts") or []:
                lines.append(
                    f"  - **[{_esc(alert.get('severity'))}] `{_esc(alert.get('rule_id'))}`**：{_esc(alert.get('thesis'))}"
                )
        lines.append("")

    if isinstance(valuation_summary, dict) and valuation_summary:
        mo = valuation_summary.get("market_outputs") or valuation_summary
        px = mo.get("current_price")
        tgt = mo.get("target_price")
        ccy = mo.get("currency") or ""
        up = mo.get("upside")
        if px is not None or tgt is not None:
            lines.append("### 1.4 量化估值区间与敏感性提示")
            lines.append("")
            up_num = float(up) if isinstance(up, (int, float)) and not isinstance(up, bool) and math.isfinite(float(up)) else None
            tgt_num = float(tgt) if isinstance(tgt, (int, float)) and not isinstance(tgt, bool) and math.isfinite(float(tgt)) else None
            up_str = f"{up_num*100:+.1f}%" if up_num is not None else "N/A"
            raw_bear = mo.get("bear_price")
            raw_bull = mo.get("bull_price")
            if raw_bear is not None and raw_bull is not None:
                bear_px, bull_px = raw_bear, raw_bull
            elif tgt_num is not None and tgt_num > 0:
                bear_px = raw_bear if raw_bear is not None else round(tgt_num * 0.80, 2)
                bull_px = raw_bull if raw_bull is not None else round(tgt_num * 1.20, 2)
            else:
                bear_px, bull_px = raw_bear, raw_bull
            lines.append(
                f"- **现价 / 模型基准估测**：`{_fmt_num(px, 2)}` / `{_fmt_num(tgt, 2)}` {_esc(ccy)}（隐含空间 `{up_str}`）"
            )
            if bear_px is not None and bull_px is not None:
                lines.append(
                    f"- **敏感性估值区间（Bear / Base / Bull）**：`{_fmt_num(bear_px, 2)}` ~ `{_fmt_num(tgt, 2)}` ~ `{_fmt_num(bull_px, 2)}` {_esc(ccy)}"
                )
            if up_num is not None and abs(up_num) >= 0.80:
                lines.append(
                    "- **高敏感度提示**：模型隐含空间幅度超过 ±80%，DCF/可比结果对远期增速、利润率中枢与折现率假设高度敏感，不可作为单一精确目标价使用。"
                )
            lines.append("")

    # --- Section 2: FQE Financial Quality ---
    lines.append("## 二、财务质量与盈利规范化（FQE）")
    lines.append("")
    if isinstance(fq_verdict, dict):
        ne = fq_verdict.get("normalized_earnings") or {}
        scores = fq_verdict.get("scores") or {}
        v_blk = fq_verdict.get("verdict") or {}

        lines.append("| 盈利质量维度 | 数值 / 分数 |")
        lines.append("|---|---|")
        lines.append(f"| 报告净利润 → 规范化净利润 | {_fmt_num(ne.get('reported_net_income'))} → {_fmt_num(ne.get('adjusted_net_income'))} |")
        lines.append(f"| 盈利质量 (earnings_quality) | {_fmt_num(scores.get('earnings_quality'))} |")
        lines.append(f"| 应计质量 (accrual_quality) | {_fmt_num(scores.get('accrual_quality'))} |")
        lines.append(f"| 现金流质量 (cash_quality) | {_fmt_num(scores.get('cash_quality'))} |")
        lines.append(f"| 资产负债表质量 (balance_sheet_quality) | {_fmt_num(scores.get('balance_sheet_quality'))} |")
        lines.append(f"| 公司治理质量 (governance_quality) | {_fmt_num(scores.get('governance_quality'))} |")
        lines.append(f"| 综合评分 / 评级 / 置信度 | {_fmt_num(scores.get('overall'))} / **{_esc(v_blk.get('grade'))}** / {_fmt_num(v_blk.get('confidence'))} |")
        lines.append("")

        if v_blk.get("summary"):
            lines.append(f"**FQE 综合判断**：{_esc(v_blk.get('summary'))}")
            lines.append("")

        adj_list = (fq_adjustments or {}).get("adjustments") if isinstance(fq_adjustments, dict) else ne.get("adjustments")
        if adj_list:
            lines.append("### 主观调账台账（Adjustment Ledger）")
            lines.append("")
            lines.append("| ID | 期间 | 方向 | 金额 | 理由 | 来源引用 |")
            lines.append("|---|---|---|---|---|---|")
            for a in adj_list:
                refs = ", ".join(str(r) for r in (a.get("source_refs") or [])) or "N/A"
                lines.append(
                    f"| {_esc(a.get('id'))} | {_esc(a.get('period'))} | {_esc(a.get('direction'))} "
                    f"| {_fmt_num(a.get('amount'))} | {_esc(a.get('reason'))} | {_esc(refs)} |"
                )
            lines.append("")

        flags_list = (fq_red_flags or {}).get("red_flags") if isinstance(fq_red_flags, dict) else fq_verdict.get("red_flags")
        if flags_list:
            lines.append("### 财务红旗清单（Red Flags）")
            lines.append("")
            for rf in flags_list:
                refs = ", ".join(str(r) for r in (rf.get("evidence_refs") or [])) or "N/A"
                lines.append(
                    f"- **[{_esc(rf.get('severity')).upper()}] {_esc(rf.get('title'))}** (`{_esc(rf.get('rule_id'))}`)："
                    f"{_esc(rf.get('description'))}（证据：`{_esc(refs)}`）"
                )
            lines.append("")
    else:
        lines.append("_未运行 FQE 模块（可独立通过 `evr research fqe` 补充）。_")
        lines.append("")

    # --- Section 3: CPE Competitive Positioning ---
    lines.append("## 三、竞争格局与护城河论证（CPE）")
    lines.append("")
    if any(isinstance(x, dict) for x in (cpe_market_map, cpe_peer_clusters, cpe_claims, cpe_verdict)):
        if isinstance(cpe_market_map, dict):
            mdef = cpe_market_map.get("market_definition") or {}
            conc = cpe_market_map.get("overall_concentration") or {}
            lines.append(
                f"- **市场边界**：{_esc(mdef.get('scope'))}（区域：{_esc(mdef.get('geographic_scope'))}；价值链：{_esc(mdef.get('value_chain_position'))}）"
            )
            if conc.get("cr3_pct") is not None or conc.get("cr5_pct") is not None:
                def _fmt_cr(v):
                    from equity_valuation_risk.common.numerics import finite_float as _ff
                    fv = _ff(v)
                    if fv is None:
                        return "N/A"
                    return f"{fv * 100:.1f}%" if 0 < fv <= 1.0 else f"{fv:.1f}%"
                lines.append(
                    f"- **行业集中度**：CR3={_fmt_cr(conc.get('cr3_pct'))}，CR5={_fmt_cr(conc.get('cr5_pct'))}（{_esc(conc.get('notes'))}）"
                )
            lines.append("")

        if isinstance(cpe_verdict, dict):
            moat = cpe_verdict.get("moat_assessment") or {}
            pd_blk = cpe_verdict.get("premium_discount_view") or {}
            moat_types = ", ".join(str(m) for m in (moat.get("moat_type") or [])) or "N/A"
            lines.append(
                f"- **行业地位与护城河**：`{_esc(cpe_verdict.get('position'))}` | "
                f"类型：`{_esc(moat_types)}` | 强度：`{_esc(moat.get('moat_strength'))}` | "
                f"趋势：`{_esc(moat.get('moat_trend'))}`"
            )
            if moat.get("rationale"):
                lines.append(f"- **护城河逻辑**：{_esc(moat.get('rationale'))}")
            lines.append(f"- **估值溢折价观点**：`{_esc(pd_blk.get('direction'))}`")
            for drv in pd_blk.get("key_drivers") or []:
                lines.append(f"  - 溢价/驱动：{_esc(drv)}")
            for rsk in pd_blk.get("key_risks") or []:
                lines.append(f"  - 折价/风险：{_esc(rsk)}")
            if cpe_verdict.get("summary"):
                lines.append(f"- **CPE 摘要**：{_esc(cpe_verdict.get('summary'))}")
            lines.append("")

        if isinstance(cpe_peer_clusters, dict) and cpe_peer_clusters.get("clusters"):
            lines.append("### 可比同行分组（Peer Clusters）")
            lines.append("")
            for cl in cpe_peer_clusters.get("clusters") or []:
                peer_names = ", ".join(
                    f"{p.get('name', '')}({p.get('ticker', '')})"
                    for p in (cl.get("peers") or [])
                )
                lines.append(f"- **{_esc(cl.get('label'))}**：{_esc(peer_names)}")
            lines.append("")

        if isinstance(cpe_claims, dict) and cpe_claims.get("claims"):
            lines.append("### 证据支撑的核心竞争主张（Claims）")
            lines.append("")
            lines.append("| ID | 维度 | 方向 / 严重度 | 状态 / 置信度 | 主张摘要 |")
            lines.append("|---|---|---|---|---|")
            for cl in cpe_claims.get("claims") or []:
                lines.append(
                    f"| {_esc(cl.get('id'))} | {_esc(cl.get('dimension'))} "
                    f"| {_esc(cl.get('direction'))} / {_esc(cl.get('severity'))} "
                    f"| {_esc(cl.get('status'))} / {_fmt_num(cl.get('confidence'))} "
                    f"| {_esc(cl.get('claim'))} |"
                )
            lines.append("")
    else:
        lines.append("_未运行 CPE 模块（可独立通过 `evr research cpe-init` / `cpe-seed` 补充）。_")
        lines.append("")

    # --- Section 4: QA & Open Uncertainties ---
    lines.append("## 四、研究质量审计与关键不确定性（QA）")
    lines.append("")
    if isinstance(qa_report, dict):
        cov = qa_report.get("constraint_coverage") or {}
        lines.append(
            f"- **QA 结论**：`{_esc(qa_report.get('qa_verdict'))}` "
            f"（约束通过率：{_fmt_pct(cov.get('coverage_rate'))}，"
            f"总问题数：{qa_report.get('issue_count', 0)}）"
        )
        issues = qa_report.get("issues") or []
        important = [i for i in issues if i.get("severity") in {"Critical", "Warning"}]
        if important:
            lines.append("")
            lines.append("**需重点复核的 Critical / Warning 条目**：")
            for item in important:
                lines.append(
                    f"- **[{_esc(item.get('severity'))}]** {_esc(item.get('description'))} "
                    f"→ 建议：{_esc(item.get('suggested_fix'))}"
                )
        lines.append("")
    else:
        lines.append("_尚未运行 Deep Research QA（可通过 `evr research qa --case <case_dir>` 执行）。_")
        lines.append("")

    uncertainties: list[str] = []
    for src in (fq_verdict, cpe_verdict):
        if isinstance(src, dict):
            for u in src.get("key_uncertainties") or []:
                text = str(u).strip()
                if text and text not in uncertainties:
                    uncertainties.append(text)
    if uncertainties:
        lines.append("**关键不确定性与后续跟踪项**：")
        for u in uncertainties:
            lines.append(f"- {_esc(u)}")
        lines.append("")

    # v10.7 Source Tiering Audit (distinguish primary filings vs secondary media aggregators)
    sec_kw = ("新浪", "格隆汇", "东方财富", "雪球", "同花顺", "财联社", "sina", "gelonghui", "eastmoney")
    pri_kw = ("巨潮", "cninfo", "上交所", "深交所", "hkex", "sec.gov", "edgar", "10-k", "10-q", "年报", "三季报", "中报", "官方公告")
    raw_sources: list[str] = []
    if isinstance(fq_verdict, dict) and fq_verdict.get("source"):
        raw_sources.append(str(fq_verdict.get("source")))
    if isinstance(cpe_claims, dict):
        for cl in cpe_claims.get("claims") or []:
            for ev in cl.get("evidence_refs") or []:
                raw_sources.append(str(ev))
    joined_src = " ".join(raw_sources).lower()
    has_sec_media = any(k in joined_src for k in sec_kw)
    has_pri_filing = any(k in joined_src for k in pri_kw)
    lines.append("**信源分级说明（Source Tiering）**：")
    if has_sec_media and not has_pri_filing:
        lines.append("- **二级转载信源警示**：当前证据链包含财经媒体/数据聚合页（如新浪/格隆汇/东方财富等），尚未核验到原始法定公告（巨潮资讯 / 交易所官网 / HKEXnews / SEC EDGAR），关键财务与经营数字须在人工尽调时回溯原公告。")
    elif has_pri_filing:
        lines.append("- 已引用一级原始法定披露或财报信源；其余市场与行业推断仍需人工复核。")
    else:
        lines.append("- 当前主要基于结构化财务账本与模型推导，进入正式投资决策前须回溯巨潮资讯 / 交易所 / HKEXnews / SEC EDGAR 原始公告原文核验。")
    lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_case_memo(
    case_dir: str | Path,
    *,
    out_path: str | Path | None = None,
    write_file: bool = True,
) -> str:
    """Load available JSON artifacts from a Research Case directory and render IC Memo Markdown."""
    root = Path(case_dir)
    if not root.exists():
        raise FileNotFoundError(f"case dir not found: {root}")

    memo_text = render_research_memo(
        manifest=_read_optional_json(root / "integrated" / "manifest.json"),
        evr_verdict=_read_optional_json(root / "raw" / "evr" / "verdict.json"),
        evr_dossier=_read_optional_json(root / "raw" / "evr" / "dossier.json"),
        forensics_gate=_read_optional_json(root / "forensics" / "forensics_gate.json"),
        risk_assessment=_read_optional_json(root / "risk_monitor" / "risk_assessment.json"),
        fq_verdict=_read_optional_json(root / "financial_quality" / "verdict.json"),
        fq_adjustments=_read_optional_json(root / "financial_quality" / "adjustments.json"),
        fq_red_flags=_read_optional_json(root / "financial_quality" / "red_flags.json"),
        cpe_market_map=_read_optional_json(root / "competitive_positioning" / "market_map.json"),
        cpe_peer_clusters=_read_optional_json(root / "competitive_positioning" / "peer_clusters.json"),
        cpe_claims=_read_optional_json(root / "competitive_positioning" / "claims.json"),
        cpe_verdict=_read_optional_json(root / "competitive_positioning" / "verdict.json"),
        valuation_summary=_read_optional_json(root / "valuation_v10_4_result.json"),
        qa_report=_read_optional_json(root / "integrated" / "qa_report.json"),
    )

    if write_file:
        dest = Path(out_path) if out_path is not None else root / "integrated" / "ic_memo.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(dest, memo_text)
    return memo_text
