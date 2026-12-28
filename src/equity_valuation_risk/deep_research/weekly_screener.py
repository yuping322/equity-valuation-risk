"""Weekly 8-track subjective fundamental screener & research pack generator (`evr screen weekly`).

Produces a concise, highly readable Chinese subjective Markdown research brief
(not just bare numbers):
- Section 0: Core watchlist & holdings health check (price, valuation zone, tracks, thesis)
- Section 1: New entrants this week with rich narrative research cards (max ~15 picks)
- Section 2: Cyclical bottom / distressed turnaround spotlight (Track K)
- Section 3: High-price / high-valuation caution list (good fundamentals, avoid chasing)
- Section 4: Deteriorations & dropouts vs prior week
- Section 5: Weekly review checklist / observation log
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import parse_iso_date, shanghai_today_iso
import json
import math
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from equity_valuation_risk.deep_research.portfolio_overlay import infer_macro_buckets
from equity_valuation_risk.deep_research.seven_track_screener import (
    ALL_EIGHT_TRACKS,
    TRACK_A_DEEP_VALUE,
    TRACK_C2_GARP_GROWTH,
    TRACK_E_NET_CASH_FLOOR,
    TRACK_F_HIGH_RD_MOAT,
    TRACK_G_CASH_COW,
    TRACK_I_WC_KING,
    TRACK_J_FORTRESS_COMPOUNDER,
    TRACK_K_CYCLE_TURNAROUND,
    SevenTrackCandidateInput,
    SevenTrackConfig,
    classify_price_position,
    format_seven_track_csv,
    screen_seven_tracks,
)
from equity_valuation_risk.common.numerics import atomic_write_text, safe_float, safe_int

TRACK_LABELS_ZH: dict[str, str] = {
    TRACK_A_DEEP_VALUE: "深度价值红利",
    TRACK_G_CASH_COW: "高现金流奶牛",
    TRACK_E_NET_CASH_FLOOR: "净现金烟蒂底",
    TRACK_I_WC_KING: "产业链负营运资本",
    TRACK_J_FORTRESS_COMPOUNDER: "堡垒复利白马",
    TRACK_C2_GARP_GROWTH: "景气GARP成长",
    TRACK_F_HIGH_RD_MOAT: "高研发科技护城河",
    TRACK_K_CYCLE_TURNAROUND: "周期底部/困境反转",
}


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _norm_sym(raw: str) -> str:
    s = str(raw or "").strip().upper()
    if not s:
        return ""
    if "." in s:
        return s
    if s.isdigit():
        c = s.zfill(6)
        if c.startswith(("4", "8", "92")):
            return f"{c}.BJ"
        if c.startswith(("6", "90")):
            return f"{c}.SH"
        return f"{c}.SZ"
    return s


def _sanitize_json(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return round(obj, 6) if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return str(obj)


def _load_watchlist(watchlist: Sequence[str] | str | Path | None) -> list[str]:
    if not watchlist:
        return []
    if isinstance(watchlist, (str, Path)):
        p = Path(watchlist)
        if p.exists() and p.is_file():
            txt = p.read_text(encoding="utf-8").strip()
            if not txt:
                return []
            if txt.startswith(("{", "[")):
                obj = json.loads(txt)
                items = obj.get("symbols") or obj.get("watchlist") or [] if isinstance(obj, dict) else obj
                return [_norm_sym(str(x)) for x in items if str(x).strip()]
            return [
                _norm_sym(line.strip())
                for line in txt.replace(",", "\n").splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
        return [_norm_sym(x.strip()) for x in str(watchlist).split(",") if x.strip()]
    return [_norm_sym(str(x)) for x in watchlist if str(x).strip()]


def _load_previous_weekly_snapshot(snapshot_dir: Path, as_of: str) -> tuple[str | None, dict[str, Any]]:
    candidates = sorted(snapshot_dir.glob("snapshot_*.json"))
    prev_files = [p for p in candidates if p.stem < f"snapshot_{as_of}"]
    for fp in reversed(prev_files):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(data, dict) and (data.get("summary") or {}).get("evaluated_candidates") != 0:
                return str(data.get("as_of") or fp.stem.replace("snapshot_", "")), data
        except (OSError, ValueError, json.JSONDecodeError):
            continue
    return None, {}


def _entry_reason(row: dict[str, Any], as_of: str) -> str:
    ann = str(row.get("ann_date") or "").strip()[:10]
    if ann:
        _as_of_d, _ann_d = parse_iso_date(as_of), parse_iso_date(ann)
        if _as_of_d is not None and _ann_d is not None:
            age = (_as_of_d - _ann_d).days
            if 0 <= age <= 14:
                return f"新财报披露（{ann}）跨过基本面门槛"
    if row.get("price_position") == "低位区":
        return "股价/估值回落至低位区，安全边际显现"
    return "盈利/估值结构改善，新近满足轨道标准"


def _fmt_metric_line(row: dict[str, Any]) -> str:
    bits: list[str] = []
    if _finite_float(row.get("mv_yi")) is not None:
        bits.append(f"市值 {float(row['mv_yi']):,.0f} 亿")
    if _finite_float(row.get("pe_ttm")) is not None:
        bits.append(f"PE {float(row['pe_ttm']):.1f}x")
    if _finite_float(row.get("pb")) is not None:
        bits.append(f"PB {float(row['pb']):.2f}x")
    if _finite_float(row.get("dv_ttm_pct")) is not None and float(row["dv_ttm_pct"]) > 0:
        bits.append(f"股息 {float(row['dv_ttm_pct']):.1f}%")
    if _finite_float(row.get("roic_pct")) is not None:
        bits.append(f"ROIC {float(row['roic_pct']):.1f}%")
    if _finite_float(row.get("rev_yoy_pct")) is not None:
        bits.append(f"营收 {float(row['rev_yoy_pct']):+.1f}%")
    if _finite_float(row.get("dedt_yoy_pct")) is not None:
        bits.append(f"扣非 {float(row['dedt_yoy_pct']):+.1f}%")
    if _finite_float(row.get("gross_margin_pct")) is not None:
        bits.append(f"毛利率 {float(row['gross_margin_pct']):.1f}%")
    if _finite_float(row.get("ocf_to_ni")) is not None:
        bits.append(f"OCF/NI {float(row['ocf_to_ni']):.2f}")
    if _finite_float(row.get("net_cash_to_mv_pct")) is not None:
        bits.append(f"净现金/市值 {float(row['net_cash_to_mv_pct']):.0f}%")
    if _finite_float(row.get("rd_ratio_pct")) is not None and float(row["rd_ratio_pct"]) >= 8.0:
        bits.append(f"研发率 {float(row['rd_ratio_pct']):.1f}%")
    return " ｜ ".join(bits) if bits else "关键财务字段待补"


def _risk_and_questions(row: dict[str, Any]) -> tuple[str, list[str]]:
    tracks = set(row.get("tracks_hit") or [])
    risks: list[str] = []
    questions: list[str] = []

    if TRACK_K_CYCLE_TURNAROUND in tracks:
        risks.append("周期/反转阶段盈利波动大，需防假拐点")
        questions.append("行业供需与产品价格是否真的出清，毛利率改善能否持续 2 季以上？")
        questions.append("资产负债表与在手现金是否足以熬过再一次行业探底？")
    if TRACK_A_DEEP_VALUE in tracks or TRACK_E_NET_CASH_FLOOR in tracks:
        risks.append("低估值标的需警惕价值陷阱与资本配置低效")
        questions.append("高股息/净现金背后是否具备持续分红意愿与自由现金流覆盖（而非借债分红）？")
    if TRACK_C2_GARP_GROWTH in tracks or TRACK_F_HIGH_RD_MOAT in tracks:
        risks.append("成长与高研发标的需关注商业化兑现节奏及估值收缩风险")
        questions.append("高增长来源是行业β还是自身份额提升，研发投入转化为收入的效率如何？")
    if row.get("price_position") == "高位警惕":
        risks.append(f"当前价格/估值偏高（{row.get('price_position_detail') or '高位警惕'}）")
    if not risks:
        risks.append("需人工复核商业模式壁垒与管理层资本配置记录")
    if len(questions) < 2:
        questions.append("近 2 季合同负债、应收增速与存货周转是否印证利润表景气度？")
    if len(questions) < 2:
        questions.append("如果当前核心逻辑证伪，最先恶化的 1 个高频经营指标是什么？")
    return "；".join(risks), questions[:2]


def _render_candidate_card(row: dict[str, Any], *, rank_idx: int) -> list[str]:
    track_names = " + ".join(TRACK_LABELS_ZH.get(t, t) for t in (row.get("tracks_hit") or []))
    buckets = ", ".join(row.get("macro_buckets") or []) or "通用消费/制造"
    px_s = f"{float(row['price']):.2f}" if _finite_float(row.get("price")) is not None else "N/A"
    risk_txt, qs = _risk_and_questions(row)
    lines = [
        f"### {rank_idx}. {row.get('name')}（`{row.get('ticker')}`）｜ {row.get('industry') or '未分类'} ｜ 命中 {row.get('n_tracks')} 轨",
        f"- **命中风格**：{track_names}（均分 `{row.get('avg_score')}`）｜ **宏观暴露**：`{buckets}`",
        f"- **为何本周值得看**：{row.get('entry_reason') or '符合多维基本面初筛标准'}",
        f"- **价格与估值位置**：现价 `{px_s}` ｜ **{row.get('price_position')}**"
        + (f"（{row.get('price_position_detail')}）" if row.get("price_position_detail") else ""),
        f"- **核心基本面画像**：{_fmt_metric_line(row)}",
        f"- **主要风险提示**：{risk_txt}",
        "- **主观研究切入问题**：",
    ]
    for q in qs:
        lines.append(f"  - {q}")
    lines.append(f"- **一键深研命令**：`evr research deep {row.get('ticker')}`")
    lines.append("")
    return lines


def render_weekly_research_pack_markdown(
    *,
    as_of: str,
    prev_as_of: str | None,
    screener_result: dict[str, Any],
    watchlist_summary: Sequence[dict[str, Any]],
    featured_new: Sequence[dict[str, Any]],
    turnaround_picks: Sequence[dict[str, Any]],
    high_price_cautions: Sequence[dict[str, Any]],
    dropped_out: Sequence[dict[str, Any]],
    macro_counts: dict[str, int],
    universe_macro_counts: dict[str, int] | None = None,
    featured_macro_sample_size: int | None = None,
    is_baseline: bool = False,
    warnings: Sequence[str] = (),
) -> str:
    """Render the weekly Chinese subjective research pack Markdown report."""
    sm = screener_result.get("summary") or {}
    track_counts = sm.get("track_hit_counts") or {}

    require_evr_pass = bool(sm.get("require_evr_pass", True))
    gate_counts = sm.get("evr_gate_counts") or {}
    not_eval_n = safe_int(gate_counts.get("NOT_EVALUATED"), 0)
    baseline_note = "首次基准快照（不计算周度新增/跌出）" if is_baseline else f"`{prev_as_of}` → `{as_of}`"

    lines: list[str] = [
        f"# EVR 周度主观基本面研究清单（{as_of}）",
        "",
        f"- **对比基准**：{baseline_note}",
        f"- **覆盖范围**：评估 {sm.get('evaluated_candidates', 0)} 支 A 股 → 命中 **{sm.get('unique_matched_count', 0)}** 支（3轨+强共振 **{sm.get('strong_resonance_count', 0)}** 支）",
        f"- **本周精选研判**：新入轨精选 **{len(featured_new)}** 支 ｜ 周期/反转观察 **{len(turnaround_picks)}** 支 ｜ 高位警惕 **{len(high_price_cautions)}** 支 ｜ 跌出预警 **{len(dropped_out)}** 支",
        "- **口径说明**：轨道共振分属于启发式初筛指标，**不代表预期收益率或统计验证后的 Alpha**；请结合单股深度研究与财务取证使用。",
        "",
        "## 总览：8 轨道命中分布与宏观集中度",
        "| 风格轨道 | 命中数 | 说明 |",
        "| :--- | ---: | :--- |",
    ]
    for t in ALL_EIGHT_TRACKS:
        if t in track_counts:
            lines.append(f"| {TRACK_LABELS_ZH.get(t, t)} (`{t}`) | {track_counts[t]} | 纯基本面/估值筛选 |")
    lines.append("")

    display_macro = universe_macro_counts if universe_macro_counts else macro_counts
    if universe_macro_counts:
        macro_label = f"全量命中宏观风险分布（样本 {sm.get('unique_matched_count', 0)} 支）"
        macro_sample_n = safe_int(sm.get("unique_matched_count"), 0)
    else:
        macro_sample_n = (
            featured_macro_sample_size
            if featured_macro_sample_size is not None
            else len(featured_new) + len(turnaround_picks)
        )
        macro_label = f"精选候选宏观风险分布（样本 {macro_sample_n} 支）"
    if display_macro:
        top_macros = sorted(display_macro.items(), key=lambda kv: -kv[1])[:5]
        macro_str = " ｜ ".join(f"`{k}`: {v}" for k, v in top_macros)
        lines.append(f"- **{macro_label}**：{macro_str}")
        total_m = sum(display_macro.values())
        if total_m >= 8 and top_macros[0][1] / total_m > 0.45:
            lines.append(
                f"- **拥挤度提示**：宏观桶集中偏向 `{top_macros[0][0]}`"
                f"（占比 {top_macros[0][1] / total_m * 100:.0f}%，样本数={macro_sample_n}），主观配置注意分散宏观暴露。"
            )
        lines.append("")

    if not require_evr_pass or not_eval_n > 0:
        lines.append(
            f"> ⚠️ **门禁提示**：当前包含 **{not_eval_n}** 支未完成 EVR 财务取证/风险门禁评估的标的"
            f"（`require_evr_pass={require_evr_pass}`），本报告仅供初筛观察，**不可直接作为实盘买入依据**。"
        )
        lines.append("")

    if warnings:
        lines.append("> ⚠️ **数据源提示**：" + "；".join(warnings))
        lines.append("")

    # Section 0: Core Watchlist
    lines.append(f"## 0. 核心自选与持仓池体检（{len(watchlist_summary)}）")
    if watchlist_summary:
        lines.append("| 标的 | 现价 | 价格/估值位置 | 命中风格 | PE / PB | 状态备注 |")
        lines.append("| :--- | ---: | :--- | :--- | :--- | :--- |")
        for w in watchlist_summary:
            px_s = f"{float(w['price']):.2f}" if _finite_float(w.get("price")) is not None else "-"
            pe_s = f"{float(w['pe_ttm']):.1f}" if _finite_float(w.get("pe_ttm")) is not None else "-"
            pb_s = f"{float(w['pb']):.2f}" if _finite_float(w.get("pb")) is not None else "-"
            tnames = "、".join(TRACK_LABELS_ZH.get(t, t) for t in (w.get("tracks_hit") or [])) or "未命中轨道"
            lines.append(
                f"| {w.get('name')} (`{w.get('ticker')}`) | {px_s} | **{w.get('price_position')}** | "
                f"{tnames} | {pe_s} / {pb_s} | {w.get('note') or '正常跟踪'} |"
            )
    else:
        lines.append("- 当前为**全市场观察模式**（未配置核心自选池），下方直接聚焦全 A 股 8 轨道筛选结果；后续看中标的再按需加入 `config/core_watchlist.json`。")
    lines.append("")

    # Section 1: Featured New Entrants (Narrative Research Cards)
    lines.append(f"## 1. 本周重点新入轨标的 · 主观研判卡片（{len(featured_new)}）")
    lines.append("> 优先筛选**低位区 / 合理区**、多轨共振或单轨高分的新入池标的，方便你直接挑 1–3 支进入深度研究。")
    lines.append("")
    if is_baseline:
        lines.append("- 本次为首次基准快照（无上一周快照可对比），不标记「本周新增」，仅保存全量池基准供下周对比。")
        lines.append("")
    elif featured_new:
        for idx, row in enumerate(featured_new, start=1):
            lines.extend(_render_candidate_card(row, rank_idx=idx))
    else:
        lines.append("- 本周无新增处于低位/合理区的入轨标的。")
        lines.append("")

    # Section 2: Track K Cyclical Bottom / Turnaround Spotlight
    lines.append(f"## 2. 周期底部 / 困境反转专项观察（Track K，共 {len(turnaround_picks)}）")
    if turnaround_picks:
        lines.append("> 筛查条件：低 PB（历史低分位）+ 现金流/净现金生存底线 + 毛利率或单季扣非出现改善拐点。")
        lines.append("")
        for idx, row in enumerate(turnaround_picks, start=1):
            lines.extend(_render_candidate_card(row, rank_idx=idx))
    else:
        lines.append("- 本期无满足安全底线与拐点条件的周期/困境反转标的。")
        lines.append("")

    # Section 3: High Price Cautions
    lines.append(f"## 3. 高位警惕提示（基本面达标但现价偏高，共 {len(high_price_cautions)}）")
    if high_price_cautions:
        lines.append("> 这些公司基本面合格，但当前价格/估值处于高位区间，建议先放入观察池等回撤，不追高。")
        lines.append("")
        lines.append("| 标的 | 行业 | 现价 | 高位原因 | 命中轨道 | 均分 |")
        lines.append("| :--- | :--- | ---: | :--- | :--- | ---: |")
        for r in high_price_cautions[:15]:
            px_s = f"{float(r['price']):.2f}" if _finite_float(r.get("price")) is not None else "-"
            tnames = "、".join(TRACK_LABELS_ZH.get(t, t) for t in (r.get("tracks_hit") or []))
            lines.append(
                f"| {r.get('name')} (`{r.get('ticker')}`) | {r.get('industry')} | {px_s} | "
                f"{r.get('price_position_detail')} | {tnames} | {r.get('avg_score')} |"
            )
    else:
        lines.append("- 本期无显著高位警惕标的。")
    lines.append("")

    # Section 4: Dropouts
    lines.append(f"## 4. 边际恶化 / 跌出池预警（{len(dropped_out)}）")
    if dropped_out:
        for d in dropped_out[:20]:
            prev_tr = "、".join(TRACK_LABELS_ZH.get(t, t) for t in (d.get("prev_tracks") or []))
            lines.append(f"- **{d.get('name') or d.get('ticker')}**（`{d.get('ticker')}`）：上周命中【{prev_tr}】，本周已跌出。")
    else:
        lines.append("- 本期无跌出轨道标的（或为首次快照）。")
    lines.append("")

    # Section 5: Weekly Review Checklist
    first_check = (
        "- [ ] 先看第 0 节自选池：有无跌入低位区或出现估值高位预警的持仓？"
        if watchlist_summary
        else "- [ ] 扫一遍顶部各轨道命中数与行业/宏观分布，判断本周全市场机会集中在价值、成长还是周期反转。"
    )
    lines.extend(
        [
            "## 5. 本周复核清单（建议耗时 ≤ 60 分钟）",
            first_check,
            "- [ ] 从第 1、2 节挑 **1–3 支**最懂行业的标的，运行 `evr research deep <代码>` 精读一页纸摘要与 IC Memo。",
            "- [ ] 对看好的标的建立逻辑台账：`evr thesis init --case <目录> --symbol <代码> --claim \"...\"`。",
            "- [ ] 下周复核本清单中被标注「跌出」的旧候选，记录属于真恶化还是短期噪音。",
        ]
    )
    return "\n".join(lines) + "\n"


def run_weekly_screen(
    candidates: Sequence[SevenTrackCandidateInput],
    *,
    out_dir: str | Path = "reports/weekly",
    snapshot_dir: str | Path | None = None,
    watchlist: Sequence[str] | str | Path | None = None,
    as_of: str | None = None,
    config: SevenTrackConfig | None = None,
    max_new_per_track: int = 3,
    max_total_new: int = 15,
    max_turnaround: int = 5,
    max_per_industry: int = 2,
    max_per_macro: int = 0,
    enforce_cyclical_guardrail: bool = True,
    enforce_v3_dual_guardrail: bool = True,
    warnings: Sequence[str] = (),
) -> dict[str, Any]:
    """Run weekly 8-track subjective screen, diff against prior week, and write Markdown/JSON/CSV."""
    eff_as_of = (as_of or shanghai_today_iso())[:10]
    out_path = Path(out_dir)
    snap_path = Path(snapshot_dir) if snapshot_dir else out_path
    out_path.mkdir(parents=True, exist_ok=True)
    snap_path.mkdir(parents=True, exist_ok=True)

    cfg = config or SevenTrackConfig.with_turnaround(top_n_per_track=20)
    screener_res = screen_seven_tracks(candidates, config=cfg)

    cand_by_sym = {_norm_sym(c.ticker): c for c in candidates}
    matched_rows: list[dict[str, Any]] = list(screener_res.get("all_matched") or [])
    matched_by_sym = {_norm_sym(str(r["ticker"])): r for r in matched_rows}

    # Tag macro buckets & entry reasons
    for row in matched_rows:
        row["macro_buckets"] = infer_macro_buckets(
            str(row.get("industry") or ""),
            "CN",
            company_name=str(row.get("name") or ""),
            ticker=str(row.get("ticker") or ""),
        )
        row["entry_reason"] = _entry_reason(row, eff_as_of)

    prev_as_of, prev_snap = _load_previous_weekly_snapshot(snap_path, eff_as_of)
    is_baseline = prev_as_of is None
    prev_matched_map: dict[str, dict[str, Any]] = (
        {}
        if is_baseline
        else {
            _norm_sym(str(r["ticker"])): r
            for r in (prev_snap.get("all_matched") or [])
            if isinstance(r, dict) and r.get("ticker")
        }
    )

    if is_baseline:
        new_entrants: list[dict[str, Any]] = []
        dropped_out: list[dict[str, Any]] = []
    else:
        new_entrants = [r for r in matched_rows if _norm_sym(str(r["ticker"])) not in prev_matched_map]
        dropped_out = [
            {
                "ticker": prev_r.get("ticker"),
                "name": prev_r.get("name"),
                "prev_tracks": prev_r.get("tracks_hit") or [],
            }
            for sym, prev_r in sorted(prev_matched_map.items())
            if sym not in matched_by_sym
        ]

    ind_cap = max(1, int(max_per_industry)) if max_per_industry and max_per_industry > 0 else None

    def _ind_key(row: dict[str, Any]) -> str:
        return str(row.get("industry") or "").strip() or "未分类"

    # Split high-price cautions from top new picks (avoid chasing overpriced stocks)
    high_price_cautions = [r for r in matched_rows if r.get("price_position") == "高位警惕"]
    actionable_new = [r for r in new_entrants if r.get("price_position") != "高位警惕"]
    # Pick balanced top new entrants across tracks with hard industry cap
    featured_new: list[dict[str, Any]] = []
    seen_featured: set[str] = set()
    featured_ind_counts: Counter[str] = Counter()
    featured_macro_counts: Counter[str] = Counter()

    def _can_take_featured(row: dict[str, Any]) -> bool:
        if len(featured_new) >= max_total_new or str(row["ticker"]) in seen_featured:
            return False
        if enforce_cyclical_guardrail and row.get("cyclical_guardrail_pass") is False:
            return False
        if enforce_v3_dual_guardrail and row.get("v3_dual_guardrail_pass") is False:
            return False
        if ind_cap is not None and featured_ind_counts[_ind_key(row)] >= ind_cap:
            return False
        if max_per_macro and max_per_macro > 0:
            for b in row.get("macro_buckets") or []:
                if featured_macro_counts[b] >= max_per_macro:
                    return False
        return True

    def _take_featured(row: dict[str, Any]) -> None:
        featured_new.append(row)
        seen_featured.add(str(row["ticker"]))
        featured_ind_counts[_ind_key(row)] += 1
        for b in row.get("macro_buckets") or []:
            featured_macro_counts[b] += 1

    # First prioritize orthogonal multi-cluster / multi-track resonance (n_clusters >= 2)
    for r in actionable_new:
        if len(featured_new) >= max_total_new:
            break
        n_cl = safe_int(
            r.get("n_clusters") if r.get("n_clusters") is not None else r.get("n_tracks"),
            0,
        )
        if n_cl >= 2 and _can_take_featured(r):
            _take_featured(r)
    # Then fill up to max_new_per_track per non-K track
    for tname in ALL_EIGHT_TRACKS:
        if tname == TRACK_K_CYCLE_TURNAROUND:
            continue
        t_rows = [
            r
            for r in actionable_new
            if tname in (r.get("tracks_hit") or []) and str(r["ticker"]) not in seen_featured
        ]
        t_rows.sort(key=lambda r: -safe_float((r.get("track_scores") or {}).get(tname), 0.0))
        taken_this_track = 0
        for r in t_rows:
            if taken_this_track >= max_new_per_track or len(featured_new) >= max_total_new:
                break
            if _can_take_featured(r):
                _take_featured(r)
                taken_this_track += 1

    # Turnaround spotlight (Track K, prefer new & non-high-price, with industry cap)
    k_all = [
        r
        for r in matched_rows
        if TRACK_K_CYCLE_TURNAROUND in (r.get("tracks_hit") or [])
        and r.get("price_position") != "高位警惕"
    ]
    k_all.sort(
        key=lambda r: (
            0 if (not is_baseline and _norm_sym(str(r["ticker"])) not in prev_matched_map) else 1,
            -safe_float((r.get("track_scores") or {}).get(TRACK_K_CYCLE_TURNAROUND), 0.0),
        )
    )
    turnaround_picks: list[dict[str, Any]] = []
    k_ind_counts: Counter[str] = Counter()
    for r in k_all:
        if len(turnaround_picks) >= max_turnaround:
            break
        ik = _ind_key(r)
        if ind_cap is not None and k_ind_counts[ik] >= ind_cap:
            continue
        turnaround_picks.append(r)
        k_ind_counts[ik] += 1

    # Macro bucket crowding check across full matched universe + featured/turnaround subset
    universe_macro_counter: Counter[str] = Counter()
    for r in matched_rows:
        for b in r.get("macro_buckets") or []:
            universe_macro_counter[b] += 1
    macro_counter: Counter[str] = Counter()
    for r in featured_new + turnaround_picks:
        for b in r.get("macro_buckets") or []:
            macro_counter[b] += 1
    macro_sample_size = len(featured_new) + len(turnaround_picks)

    # Core watchlist summary
    wl_syms = _load_watchlist(watchlist)
    watchlist_summary: list[dict[str, Any]] = []
    for sym in wl_syms:
        if sym in matched_by_sym:
            r = matched_by_sym[sym]
            watchlist_summary.append(
                {
                    "ticker": r["ticker"],
                    "name": r["name"],
                    "price": r.get("price"),
                    "price_position": r.get("price_position"),
                    "tracks_hit": r.get("tracks_hit") or [],
                    "pe_ttm": r.get("pe_ttm"),
                    "pb": r.get("pb"),
                    "note": "高位警惕" if r.get("price_position") == "高位警惕" else "命中轨道跟踪",
                }
            )
        elif sym in cand_by_sym:
            c = cand_by_sym[sym]
            lbl, _ = classify_price_position(c)
            watchlist_summary.append(
                {
                    "ticker": c.ticker,
                    "name": c.name,
                    "price": c.price,
                    "price_position": lbl,
                    "tracks_hit": [],
                    "pe_ttm": c.pe_ttm,
                    "pb": c.pb,
                    "note": "未命中当前8轨（可人工复核）",
                }
            )
        else:
            watchlist_summary.append(
                {
                    "ticker": sym,
                    "name": sym,
                    "price": None,
                    "price_position": "位置未知",
                    "tracks_hit": [],
                    "pe_ttm": None,
                    "pb": None,
                    "note": "本次快照未覆盖",
                }
            )

    md_text = render_weekly_research_pack_markdown(
        as_of=eff_as_of,
        prev_as_of=prev_as_of,
        screener_result=screener_res,
        watchlist_summary=watchlist_summary,
        featured_new=featured_new,
        turnaround_picks=turnaround_picks,
        high_price_cautions=high_price_cautions,
        dropped_out=dropped_out,
        macro_counts=dict(macro_counter),
        universe_macro_counts=dict(universe_macro_counter),
        featured_macro_sample_size=macro_sample_size,
        is_baseline=is_baseline,
        warnings=warnings,
    )

    payload = _sanitize_json(
        {
            "schema_version": "evr.weekly_research_pack.v1",
            "as_of": eff_as_of,
            "prev_as_of": prev_as_of,
            "is_baseline": is_baseline,
            "is_baseline_run": is_baseline,
            "max_per_industry": ind_cap,
            "summary": screener_res.get("summary") or {},
            "macro_counts": dict(macro_counter),
            "universe_macro_counts": dict(universe_macro_counter),
            "macro_counts_sample_size": macro_sample_size,
            "watchlist_summary": watchlist_summary,
            "featured_new": featured_new,
            "turnaround_picks": turnaround_picks,
            "high_price_cautions": high_price_cautions,
            "new_entrants_count": len(new_entrants),
            "dropped_out": dropped_out,
            "all_matched": matched_rows,
            "warnings": list(warnings),
        }
    )

    snap_file = snap_path / f"snapshot_{eff_as_of}.json"
    latest_file = snap_path / "latest_snapshot.json"
    md_file = out_path / f"weekly_research_pack_{eff_as_of}.md"
    csv_file = out_path / f"weekly_matched_{eff_as_of}.csv"

    json_text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    atomic_write_text(snap_file, json_text, encoding="utf-8")
    should_update_latest = True
    if latest_file.exists():
        try:
            existing_latest = json.loads(latest_file.read_text(encoding="utf-8"))
            existing_as_of = (
                str(existing_latest.get("as_of") or "")
                if isinstance(existing_latest, dict)
                else ""
            )
            if existing_as_of and eff_as_of < existing_as_of:
                should_update_latest = False
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            should_update_latest = True
    if should_update_latest:
        atomic_write_text(latest_file, json_text, encoding="utf-8")
    atomic_write_text(md_file, md_text, encoding="utf-8")
    atomic_write_text(csv_file, format_seven_track_csv(screener_res), encoding="utf-8-sig")

    payload["snapshot_file"] = str(snap_file)
    payload["markdown_file"] = str(md_file)
    payload["csv_file"] = str(csv_file)
    payload["markdown"] = md_text
    return payload


__all__ = [
    "TRACK_LABELS_ZH",
    "render_weekly_research_pack_markdown",
    "run_weekly_screen",
]
