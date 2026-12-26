"""P5 review checklist, pre-guidance vs pre-official forecast tracking, and §7.1 Chinese summary."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.numerics import safe_int
from equity_valuation_risk.core.ledger import is_pit_available
from equity_valuation_risk.research.monitoring import (
    ObservationOutcome,
    ThesisEvaluationResult,
    ThesisRecord,
)
from equity_valuation_risk.research.snapshot import ResearchSnapshot


@dataclass(frozen=True)
class LockedForecastComparison:
    """Preserves pre-guidance AND pre-official forecasts against reported actuals (§6.1, §9.2)."""

    report_period: str
    metric: str
    pre_guidance_forecast: float | None
    pre_official_forecast: float | None
    actual_value: float
    guidance_range: tuple[float, float] | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.actual_value):
            raise ValueError("actual_value must be finite")
        if self.pre_guidance_forecast is not None and not math.isfinite(self.pre_guidance_forecast):
            raise ValueError("pre_guidance_forecast must be finite")
        if self.pre_official_forecast is not None and not math.isfinite(self.pre_official_forecast):
            raise ValueError("pre_official_forecast must be finite")
        if self.guidance_range is not None:
            lo, hi = self.guidance_range
            if not (math.isfinite(lo) and math.isfinite(hi)):
                raise ValueError("guidance_range bounds must be finite")
            if lo > hi:
                raise ValueError("guidance_range lower bound must be <= upper bound")

    def to_dict(self) -> dict[str, Any]:
        pre_g_err = (
            self.actual_value - self.pre_guidance_forecast
            if self.pre_guidance_forecast is not None
            else None
        )
        pre_o_err = (
            self.actual_value - self.pre_official_forecast
            if self.pre_official_forecast is not None
            else None
        )
        return {
            "report_period": self.report_period,
            "metric": self.metric,
            "pre_guidance_forecast": self.pre_guidance_forecast,
            "pre_official_forecast": self.pre_official_forecast,
            "guidance_range": list(self.guidance_range) if self.guidance_range else None,
            "actual_value": self.actual_value,
            "pre_guidance_error": pre_g_err,
            "pre_official_error": pre_o_err,
        }


def generate_review_checklist(
    *,
    as_of: str,
    theses: Sequence[ThesisRecord] = (),
    evaluations: Sequence[ThesisEvaluationResult] = (),
    open_investigations: Sequence[dict[str, Any]] = (),
    forecast_comparisons: Sequence[LockedForecastComparison] = (),
    error_alert_threshold_pct: float = 0.15,
) -> dict[str, Any]:
    """Generate monthly/quarterly researcher review checklist (§1, §7.1, §8 P5)."""
    expired_theses: list[dict[str, Any]] = []
    for th in theses:
        exp_str = str(th.expires_at or "").strip()
        if exp_str and is_pit_available(exp_str, as_of):
            expired_theses.append(
                {
                    "thesis_id": th.thesis_id,
                    "instrument_id": th.instrument_id,
                    "claim": th.claim,
                    "owner": th.owner,
                    "expires_at": th.expires_at,
                }
            )

    flagged_indicators: list[dict[str, Any]] = []
    for ev in evaluations:
        if ev.outcome in (
            ObservationOutcome.DEVIATED_ONCE,
            ObservationOutcome.FORCED_REVIEW,
            ObservationOutcome.INSUFFICIENT_EVIDENCE,
        ):
            flagged_indicators.append(ev.to_dict())

    large_forecast_errors: list[dict[str, Any]] = []
    for fc in forecast_comparisons:
        d = fc.to_dict()
        base_fc = fc.pre_guidance_forecast if fc.pre_guidance_forecast is not None else fc.pre_official_forecast
        if base_fc is not None and abs(base_fc) > 1e-9:
            rel_err = abs(fc.actual_value - base_fc) / abs(base_fc)
            if rel_err >= error_alert_threshold_pct:
                d["relative_error_pct"] = rel_err
                large_forecast_errors.append(d)

    pending_reads = [
        dict(inv)
        for inv in open_investigations
        if str(inv.get("status", "open")).lower() not in {"closed", "resolved"}
    ]

    return {
        "as_of": as_of,
        "expired_theses": expired_theses,
        "flagged_indicators": flagged_indicators,
        "large_forecast_errors": large_forecast_errors,
        "pending_investigations": pending_reads,
        "total_action_items": (
            len(expired_theses)
            + len(flagged_indicators)
            + len(large_forecast_errors)
            + len(pending_reads)
        ),
    }


def _fmt_val(val: Any, suffix: str = "", pct: bool = False) -> str:
    if val is None or isinstance(val, bool):
        return "不可用"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if not math.isfinite(num):
        return "不可用"
    if pct:
        return f"{num * 100:.2f}%"
    return f"{num:,.2f}{suffix}"


def render_one_page_summary_zh(
    snapshot: ResearchSnapshot | dict[str, Any],
    *,
    forecast_comparisons: Sequence[LockedForecastComparison] = (),
) -> str:
    """Render §7.1 structured one-page Chinese research summary directly from a ResearchSnapshot."""
    data = snapshot.to_research_dict() if isinstance(snapshot, ResearchSnapshot) else snapshot
    verdict = data.get("verdict", {})
    lineage = verdict.get("data_lineage", {})
    norm = verdict.get("normalized", {})
    exp = verdict.get("expectations", {})
    gate = verdict.get("augmented_gate", {})
    changes = data.get("changes", {})
    modules = data.get("modules", {})
    gaps = data.get("gaps", [])
    investigations = data.get("investigations", [])

    symbol = data.get("symbol") or verdict.get("symbol") or "UNKNOWN"
    name = data.get("name") or verdict.get("name") or ""
    report_period = lineage.get("latest_report_period") or "N/A"
    decision_at = data.get("decision_at") or "N/A"
    price_as_of = verdict.get("as_of") or "N/A"
    status_label = "快评（preliminary）" if data.get("status") == "preliminary" else f"正式（{data.get('status', 'official')}）"
    missing_items = [g.get("missing_field", "") for g in gaps if g.get("missing_field")]

    lines = [
        f"# 研究一页摘要：{symbol} {name}".strip(),
        "",
        f"- **报告期**：{report_period} ｜ **信息截止**：{decision_at} ｜ **价格日期**：{price_as_of}",
        f"- **档案状态**：{status_label} ｜ **缺失/阻断项**：{', '.join(missing_items) if missing_items else '无'}",
        "",
        "## 1. 发生了什么",
    ]

    if changes.get("initial_archive"):
        lines.append("- 初次建档，尚无前序正式快照对比；已锁定本期财务与估值基准。")
    else:
        deltas = changes.get("deltas", {})
        epv_d = deltas.get("clean_epv_per_share", {})
        nopat_d = deltas.get("clean_nopat", {})
        mos_d = deltas.get("margin_of_safety_pct", {})
        lines.append(
            f"- **风险门禁**：`{changes.get('previous_gate_action', 'N/A')}` → `{changes.get('current_gate_action', gate.get('action', 'N/A'))}`"
        )
        lines.append(
            f"- **正常化 NOPAT 变化**：{_fmt_val(nopat_d.get('previous'))} → {_fmt_val(nopat_d.get('current'))}（变动 {_fmt_val(nopat_d.get('delta'))}）"
        )
        lines.append(
            f"- **每股 EPV 变化**：{_fmt_val(epv_d.get('previous'))} → {_fmt_val(epv_d.get('current'))}；安全边际变动 {_fmt_val(mos_d.get('delta'), pct=True)}"
        )
    restatement = changes.get("restatement_diff")
    if isinstance(restatement, dict) and restatement.get("affected_periods"):
        affected_bits: list[str] = []
        for ap in restatement["affected_periods"][:4]:
            if isinstance(ap, dict):
                affected_bits.append(
                    f"{ap.get('report_period', '')}"
                    f"（净利差额 {_fmt_val(ap.get('net_profit_diff'))} / 权益差额 {_fmt_val(ap.get('equity_diff'))}）"
                )
        impact_suffix = ""
        if restatement.get("clean_nopat_delta") is not None or restatement.get("clean_epv_delta") is not None:
            impact_suffix = (
                f"；NOPAT 变动 {_fmt_val(restatement.get('clean_nopat_delta'))}"
                f" / EPV 变动 {_fmt_val(restatement.get('clean_epv_delta'))}"
            )
        lines.append(
            f"- **财报更正/重述影响**：{'、'.join(affected_bits)}{impact_suffix}"
        )

    lines.extend(["", "## 2. 盈利是否可靠"])
    q_mod = modules.get("quality_and_capital_allocation", {}).get("metrics", {})
    annual_series = q_mod.get("annual_series", [])
    latest_q = annual_series[-1] if annual_series else {}
    ocf_np = latest_q.get("ocf_to_net_profit")
    veto_reasons = gate.get("veto_reasons", [])
    clean_roic_disp = (
        "不可用（净投入资本为负或趋近于零）"
        if norm.get("clean_roic") is None
        and norm.get("clean_roic_status") == "negative_or_near_zero_invested_capital"
        else _fmt_val(norm.get("clean_roic"), pct=True)
    )
    norm_win = norm.get("normalization_window") or {}
    latest_ttm_fcf = norm_win.get("latest_ttm_fcf")
    if latest_ttm_fcf is None:
        latest_ttm_fcf = latest_q.get("fcf")
    ttm_fcf_suffix = (
        f"，最新 TTM FCF = {_fmt_val(latest_ttm_fcf)}"
        if latest_ttm_fcf is not None
        else ""
    )
    lines.append(
        f"- **正常化盈利**：Clean NOPAT = {_fmt_val(norm.get('clean_nopat'))}，Clean FCF = {_fmt_val(norm.get('clean_fcf'))}{ttm_fcf_suffix}，Clean ROIC = {clean_roic_disp}"
    )
    lines.append(
        f"- **现金转换**：OCF / 归母净利 = {_fmt_val(ocf_np)}（状态：{latest_q.get('cash_conversion_status', '未计算')}）"
    )
    lines.append(
        f"- **重大风险与门禁**：`{gate.get('action', 'N/A')}`（脆弱度 {_fmt_val(gate.get('fragility_score'))}）；否决项：{', '.join(veto_reasons) if veto_reasons else '无'}"
    )

    lines.extend(["", "## 3. 价值如何变化"])
    fc_mod = modules.get("forecast", {}).get("metrics", {})
    val_range = fc_mod.get("value_range_per_share", {})
    lines.append(
        f"- **参考锚点**：资产底价 = {_fmt_val(exp.get('clean_asset_floor_per_share'))}/股，EPV = {_fmt_val(exp.get('clean_epv_per_share'))}/股，安全边际（vs EPV）= {_fmt_val(exp.get('margin_of_safety_pct'), pct=True)}"
    )
    if val_range.get("min") is not None and val_range.get("max") is not None:
        lines.append(
            f"- **情景 DCF 区间**：{_fmt_val(val_range.get('min'))} ～ {_fmt_val(val_range.get('max'))}/股"
        )
    lines.append(
        f"- **市场隐含预期**：隐含 5 年 FCF 复合增速 = {_fmt_val(exp.get('implied_5y_fcf_cagr'), pct=True)}，行业先验可行性 = {_fmt_val(exp.get('base_rate_probability'), pct=True)}，估值状态 = `{exp.get('regime_label', 'N/A')}`"
    )
    attr_mod = modules.get("valuation_attribution", {}).get("metrics", {})
    if attr_mod:
        paused_tag = "（残差超限，已暂停自动发布）" if attr_mod.get("auto_publish_paused") else ""
        lines.append(
            f"- **估值变化归因**：{_fmt_val(attr_mod.get('prior_value_per_share'))} → {_fmt_val(attr_mod.get('current_value_per_share'))}/股（总变动 {_fmt_val(attr_mod.get('total_change'))}，未解释残差 {_fmt_val(attr_mod.get('unexplained_residual'))}）{paused_tag}"
        )
    stress_mod = modules.get("stress_tests", {}).get("metrics", {})
    stress_outcomes = stress_mod.get("outcomes", [])
    if stress_outcomes:
        from equity_valuation_risk.common.numerics import finite_float as _ff_gap

        worst_gap = max((_ff_gap(o.get("cash_gap"), default=0.0) or 0.0) for o in stress_outcomes)
        lines.append(f"- **压力测试**：共 {len(stress_outcomes)} 个冲击情景，最大现金缺口 = {_fmt_val(worst_gap)}")

    lines.extend(["", "## 4. 哪些假设需要修订"])
    thesis_mod = modules.get("thesis_monitoring", {}).get("metrics", {})
    thesis_evals = thesis_mod.get("evaluations", [])
    flagged_evals = [
        e for e in thesis_evals
        if e.get("outcome") in {"deviated_once", "forced_review", "insufficient_evidence"}
    ]
    for ev in flagged_evals:
        lines.append(
            f"- **投资逻辑监控 [{ev.get('outcome')}]**：{ev.get('indicator_id', '')}（连续偏离 {ev.get('consecutive_deviations', 0)} 期）— {ev.get('notes') or ev.get('explanation', '')}"
        )
    if forecast_comparisons:
        for fc in forecast_comparisons:
            d = fc.to_dict()
            lines.append(
                f"- **{d['report_period']} {d['metric']}**：预告前预测 {_fmt_val(d['pre_guidance_forecast'])} / 正式稿前预测 {_fmt_val(d['pre_official_forecast'])} / 实际 {_fmt_val(d['actual_value'])}（预告前偏差 {_fmt_val(d['pre_guidance_error'])}）"
            )
    else:
        lines.append("- 本期暂无已锁定的披露前预测偏差记录。")

    lines.extend(["", "## 5. 接下来查什么"])
    _prio_rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    open_invs = [
        inv
        for inv in investigations
        if str(inv.get("status", "open")).lower() not in {"closed", "resolved"}
    ]
    open_invs.sort(key=lambda inv: _prio_rank.get(str(inv.get("priority", "MEDIUM")).upper(), 2))
    if open_invs:
        for inv in open_invs:
            lines.append(
                f"- [{inv.get('priority', 'MEDIUM')}] {inv.get('title') or inv.get('question', '待核查事项')}（责任人：{inv.get('owner', '研究员')}，时限：{inv.get('due_at', '未定')}）"
            )
    else:
        lines.append("- 暂无未关闭的高优先级待核查原文。")

    return "\n".join(lines) + "\n"


def _discover_case_dirs(cases_dirs: Sequence[str | Path]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()

    def _is_case(p: Path) -> bool:
        return (
            p.is_dir()
            and (
                (p / "ledger.json").is_file()
                or (p / "integrated" / "thesis_ledger.json").is_file()
                or (p / "archive" / "index.sqlite").is_file()
                or (p / "raw" / "evr" / "dossier.json").is_file()
            )
        )

    for raw in cases_dirs:
        p = Path(raw)
        if not p.exists() or not p.is_dir():
            continue
        if _is_case(p):
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                found.append(p)
            continue
        for child in sorted(p.iterdir()):
            if _is_case(child):
                rp = child.resolve()
                if rp not in seen:
                    seen.add(rp)
                    found.append(child)
    return found


def collect_review_checklist(
    cases_dirs: Sequence[str | Path],
    *,
    state_dir: str | Path | None = None,
    as_of: str | None = None,
    error_alert_threshold_pct: float = 0.15,
    persist_thesis: bool = False,
) -> dict[str, Any]:
    """Scan research cases and aggregate expired theses, deviations, forecast errors, and open reads."""
    import json

    from equity_valuation_risk.research.case_inputs import (
        build_locked_forecast_comparisons,
        load_case_assumptions,
    )
    from equity_valuation_risk.research.event_store import ResearchEventStore
    from equity_valuation_risk.research.monitoring import (
        evaluate_thesis_against_ledger,
        load_thesis_ledger,
        save_thesis_ledger,
    )

    eff_as_of = (as_of or shanghai_today_iso())[:10]
    case_paths = _discover_case_dirs(cases_dirs)

    theses: list[ThesisRecord] = []
    evaluations: list[ThesisEvaluationResult] = []
    open_investigations: list[dict[str, Any]] = []
    forecast_comparisons: list[LockedForecastComparison] = []
    cases_scanned: list[str] = []

    shared_store: ResearchEventStore | None = (
        ResearchEventStore(state_dir) if state_dir is not None else None
    )

    for cdir in case_paths:
        cases_scanned.append(str(cdir))
        ledger_dict: dict[str, Any] | None = None
        led_path = cdir / "ledger.json"
        if led_path.is_file():
            try:
                raw_led = json.loads(led_path.read_text(encoding="utf-8"))
                if isinstance(raw_led, dict):
                    ledger_dict = raw_led
            except (OSError, ValueError, TypeError):
                ledger_dict = None

        inst_id = (
            str(ledger_dict.get("instrument_id") or "")
            if isinstance(ledger_dict, dict)
            else ""
        )
        symbol_label = (
            str(ledger_dict.get("symbol") or cdir.name)
            if isinstance(ledger_dict, dict)
            else cdir.name
        )

        # 1. Thesis ledger + optional evaluation against PIT ledger
        tl_path = cdir / "integrated" / "thesis_ledger.json"
        if tl_path.is_file():
            try:
                rec = load_thesis_ledger(cdir)
                theses.append(rec)
                if ledger_dict is not None:
                    rev = evaluate_thesis_against_ledger(
                        rec,
                        ledger_dict,
                        as_of_date=eff_as_of,
                    )
                    for rdict in rev.get("indicator_results") or ():
                        if isinstance(rdict, dict):
                            evaluations.append(
                                ThesisEvaluationResult(
                                    indicator_id=f"{symbol_label}:{rdict.get('indicator_id', '')}",
                                    outcome=ObservationOutcome(str(rdict.get("outcome", "insufficient_evidence"))),
                                    consecutive_deviations=safe_int(rdict.get("consecutive_deviations"), 0),
                                    evaluated_periods=tuple(str(x) for x in (rdict.get("evaluated_periods") or ())),
                                    ignored_mismatched_periods=tuple(
                                        str(x) for x in (rdict.get("ignored_mismatched_periods") or ())
                                    ),
                                    human_status=str(rdict.get("human_status", "pending_review")),
                                    notes=str(rdict.get("notes", "")),
                                )
                            )
                    if persist_thesis and "updated_record" in rev:
                        save_thesis_ledger(cdir, rev["updated_record"])
            except (OSError, ValueError, KeyError, TypeError):
                pass

        # 2. Locked forecast comparisons from assumptions.json
        if ledger_dict is not None:
            try:
                assump = load_case_assumptions(cdir)
                if isinstance(assump, dict) and assump.get("locked_forecasts"):
                    forecast_comparisons.extend(
                        build_locked_forecast_comparisons(
                            assump["locked_forecasts"],
                            ledger_dict,
                            decision_at=eff_as_of,
                        )
                    )
            except (OSError, ValueError, KeyError, TypeError):
                pass

        # 3. Open investigations from latest official snapshot or dossier.json
        invs_found = False
        store_to_use = shared_store
        if store_to_use is None and (cdir / "archive" / "index.sqlite").is_file():
            store_to_use = ResearchEventStore(cdir / "archive")
        if store_to_use is not None and inst_id:
            try:
                row = store_to_use.get_latest_official_snapshot_row(inst_id)
                if row is not None:
                    snap_payload = store_to_use.load_snapshot_payload(row["snapshot_id"])
                    if isinstance(snap_payload, dict) and snap_payload.get("investigations"):
                        for inv in snap_payload["investigations"]:
                            if isinstance(inv, dict):
                                enriched = dict(inv)
                                enriched.setdefault("symbol", symbol_label)
                                open_investigations.append(enriched)
                        invs_found = True
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if not invs_found:
            dossier_path = cdir / "raw" / "evr" / "dossier.json"
            if dossier_path.is_file():
                try:
                    raw_dos = json.loads(dossier_path.read_text(encoding="utf-8"))
                    for trig in raw_dos.get("quantitative_triggers") or ():
                        if isinstance(trig, dict):
                            open_investigations.append(
                                {
                                    "symbol": symbol_label,
                                    "id": str(trig.get("trigger_code") or ""),
                                    "title": f"{trig.get('trigger_code', '')}: {trig.get('summary', '')}",
                                    "priority": str(trig.get("severity") or "MEDIUM").upper(),
                                    "status": "open",
                                }
                            )
                except (OSError, ValueError, TypeError):
                    pass

    checklist = generate_review_checklist(
        as_of=eff_as_of,
        theses=theses,
        evaluations=evaluations,
        open_investigations=open_investigations,
        forecast_comparisons=forecast_comparisons,
        error_alert_threshold_pct=error_alert_threshold_pct,
    )
    checklist["cases_scanned"] = cases_scanned
    return checklist


def render_review_checklist_markdown(checklist: dict[str, Any]) -> str:
    """Render a cross-case Chinese Markdown review checklist."""
    lines: list[str] = [
        f"# 定期复核清单（{checklist.get('as_of', 'N/A')}）",
        "",
        f"- **扫描档案数**：{len(checklist.get('cases_scanned') or [])} ｜ **待处理事项合计**：{checklist.get('total_action_items', 0)}",
        "",
    ]

    expired = checklist.get("expired_theses") or []
    lines.append(f"## 1. 到期投资逻辑（{len(expired)}）")
    if expired:
        for item in expired:
            lines.append(
                f"- **{item.get('instrument_id', '')}** `{item.get('thesis_id', '')}`"
                f"（到期 {item.get('expires_at', '')}，责任人 {item.get('owner', '')}）：{item.get('claim', '')}"
            )
    else:
        lines.append("- 无")

    flagged = checklist.get("flagged_indicators") or []
    lines.extend(["", f"## 2. 偏离与强制复核指标（{len(flagged)}）"])
    if flagged:
        for ev in flagged:
            lines.append(
                f"- **`{ev.get('indicator_id', '')}`** [{ev.get('outcome', '')}]："
                f"连续偏离 {ev.get('consecutive_deviations', 0)} 期 — {ev.get('notes', '')}"
            )
    else:
        lines.append("- 无")

    errors = checklist.get("large_forecast_errors") or []
    lines.extend(["", f"## 3. 超阈值预测偏差（{len(errors)}）"])
    if errors:
        for fc in errors:
            lines.append(
                f"- **{fc.get('report_period', '')} {fc.get('metric', '')}**："
                f"预告前 {_fmt_val(fc.get('pre_guidance_forecast'))} / "
                f"正式前 {_fmt_val(fc.get('pre_official_forecast'))} / "
                f"实际 {_fmt_val(fc.get('actual_value'))}（偏差 {_fmt_val(fc.get('relative_error_pct'), pct=True)}）"
            )
    else:
        lines.append("- 无")

    pending = checklist.get("pending_investigations") or []
    lines.extend(["", f"## 4. 未关闭高优先级待核查原文（{len(pending)}）"])
    if pending:
        for inv in pending:
            sym_prefix = f"**{inv['symbol']}** " if inv.get("symbol") else ""
            lines.append(
                f"- {sym_prefix}[{inv.get('priority', 'MEDIUM')}] {inv.get('title') or inv.get('question', '待核查事项')}"
            )
    else:
        lines.append("- 无")

    return "\n".join(lines) + "\n"


__all__ = [
    "LockedForecastComparison",
    "collect_review_checklist",
    "generate_review_checklist",
    "render_one_page_summary_zh",
    "render_review_checklist_markdown",
]
