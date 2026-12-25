"""Rich GitHub Actions Step Summary & ``evr-state`` daily archive index renderer.

Generates scannable, day-by-day Chinese Markdown reports for GitHub Actions UI
(``$GITHUB_STEP_SUMMARY``) and maintains ``evr-state/daily/YYYY-MM-DD.md`` plus
``evr-state/README.md`` so users can review every day's full results in one place.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from equity_valuation_risk.common.numerics import atomic_write_text, finite_float, safe_int

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_MAX_SUMMARY_BYTES = 900_000

_TRACK_LABELS_ZH: dict[str, str] = {
    "A_DEEP_VALUE_DIVIDEND": "深度价值红利",
    "G_HIGH_OCF_YIELD": "高现金流奶牛",
    "E_STRICT_NET_CASH_FLOOR": "净现金烟蒂底",
    "I_NEGATIVE_WC_MOAT": "负营运资本",
    "J_NET_CASH_FORTRESS_COMPOUNDER": "堡垒复利白马",
    "C2_CLEAN_GARP_GROWTH": "景气GARP成长",
    "F_HIGH_RD_TECH_MOAT": "高研发护城河",
    "K_CYCLE_TURNAROUND": "周期/困境反转",
}

_TRACK_ORDER: tuple[str, ...] = tuple(_TRACK_LABELS_ZH.keys())

_INTEREST_BEARING_KEYS: tuple[str, ...] = (
    "short_term_debt",
    "noncurrent_liab_1y",
    "long_term_debt",
    "bonds_payable",
    "lease_liabilities",
)


def _today_shanghai() -> str:
    return datetime.now(_SHANGHAI_TZ).strftime("%Y-%m-%d")


def _load_json_dict(path: str | Path | None) -> dict[str, Any]:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}


def _load_text(path: str | Path | None) -> str:
    if not path:
        return ""
    p = Path(path)
    if not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _blob_link(repo_url: str, state_branch: str, rel_path: str, label: str) -> str:
    clean_rel = rel_path.lstrip("/")
    if not repo_url.strip():
        return f"`{label}`"
    base = repo_url.rstrip("/")
    return f"[{label}]({base}/blob/{state_branch}/{clean_rel})"


def _fmt_num(val: Any, decimals: int = 1, suffix: str = "") -> str:
    num = finite_float(val)
    if num is None:
        return "-"
    return f"{num:.{decimals}f}{suffix}"


def _fmt_yi(val: Any, decimals: int = 2) -> str:
    num = finite_float(val)
    if num is None:
        return "-"
    return f"{num / 1e8:,.{decimals}f}"


def _esc_cell(val: Any, max_len: int = 60) -> str:
    txt = str(val if val is not None else "-").replace("\n", " ").replace("|", "\\|").strip()
    if not txt:
        return "-"
    return txt if len(txt) <= max_len else txt[: max_len - 1] + "…"


def _norm_sym(sym: Any) -> str:
    return str(sym or "").strip().upper()


def _track_zh(track_id: str) -> str:
    return _TRACK_LABELS_ZH.get(track_id, track_id)


def _v3_badge(row: dict[str, Any]) -> str:
    v3_dual = row.get("v3_dual_guardrail_pass")
    cyc = row.get("cyclical_guardrail_pass")
    stab = row.get("v3_stability_pass")
    if v3_dual is True:
        return "通过"
    if v3_dual is False:
        reasons: list[str] = []
        if stab is False:
            reasons.append("2年稳")
        if cyc is False:
            reasons.append("强周期")
        return "拦截(" + "/".join(reasons or ["V3"]) + ")"
    if cyc is False:
        return "拦截(强周期)"
    return "-"


def _truncate_utf8(text: str, max_bytes: int = _MAX_SUMMARY_BYTES) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "\n\n> ...(内容超过 GitHub Step Summary 容量上限，完整版请查看 `evr-state` 分支与 Artifacts)\n"
    budget = max(1000, max_bytes - len(suffix.encode("utf-8")))
    return encoded[:budget].decode("utf-8", errors="ignore").rstrip() + suffix


def _render_candidate_table_rows(
    rows: Sequence[dict[str, Any]],
    *,
    show_score_key: str | None = None,
) -> list[str]:
    if show_score_key:
        header = (
            "| # | 代码 | 名称 | 行业 | 市值(亿) | 现价 | 分数 | PE | PB | 股息% | ROIC% | "
            "营收YoY% | 扣非YoY% | OCF/NI | V3护栏 | 位置 |"
        )
        sep = "|---:|:---|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|:---|"
    else:
        header = (
            "| # | 代码 | 名称 | 行业 | 市值(亿) | 现价 | 簇/轨 | 命中风格 | PE | PB | "
            "股息% | ROIC% | 营收YoY% | 扣非YoY% | OCF/NI | V3护栏 | 位置 |"
        )
        sep = "|---:|:---|:---|:---|---:|---:|:---:|:---|---:|---:|---:|---:|---:|---:|---:|:---|:---|"
    lines = [header, sep]
    for idx, r in enumerate(rows, start=1):
        tk = _esc_cell(r.get("ticker"))
        nm = _esc_cell(r.get("name"), 14)
        ind = _esc_cell(r.get("industry"), 12)
        mv = _fmt_num(r.get("mv_yi"), 0)
        px = _fmt_num(r.get("price"), 2)
        pe = _fmt_num(r.get("pe_ttm"), 1)
        pb = _fmt_num(r.get("pb"), 2)
        dv = _fmt_num(r.get("dv_ttm_pct"), 1)
        roic = _fmt_num(r.get("roic_pct"), 1)
        rev_y = _fmt_num(r.get("rev_yoy_pct"), 1)
        dedt_y = _fmt_num(r.get("dedt_yoy_pct"), 1)
        ocf_ni = _fmt_num(r.get("ocf_to_ni"), 2)
        v3 = _v3_badge(r)
        pos = _esc_cell(r.get("price_position"), 10)
        if show_score_key:
            t_scores = r.get("track_scores") or {}
            sc = _fmt_num(t_scores.get(show_score_key) if isinstance(t_scores, dict) else None, 1)
            lines.append(
                f"| {idx} | `{tk}` | {nm} | {ind} | {mv} | {px} | **{sc}** | {pe} | {pb} | "
                f"{dv} | {roic} | {rev_y} | {dedt_y} | {ocf_ni} | {v3} | {pos} |"
            )
        else:
            n_cl = safe_int(r.get("n_clusters"), safe_int(r.get("n_tracks"), 0))
            n_tr = safe_int(r.get("n_tracks"), 0)
            tracks_txt = "、".join(_track_zh(str(t)) for t in (r.get("tracks_hit") or [])[:4])
            if len(r.get("tracks_hit") or []) > 4:
                tracks_txt += "…"
            lines.append(
                f"| {idx} | `{tk}` | {nm} | {ind} | {mv} | {px} | {n_cl}/{n_tr} | "
                f"{_esc_cell(tracks_txt, 36)} | {pe} | {pb} | {dv} | {roic} | {rev_y} | "
                f"{dedt_y} | {ocf_ni} | {v3} | {pos} |"
            )
    return lines


def render_weekly_gha_summary(
    snapshot_json_path: str | Path,
    report_md_path: str | Path | None = None,
    *,
    repo_url: str = "",
    state_branch: str = "evr-state",
    max_per_track: int = 10,
    max_resonance: int = 20,
) -> str:
    """Render comprehensive daily-readable Markdown summary for ``weekly-screen.yml``."""
    snap = _load_json_dict(snapshot_json_path)
    as_of = str(snap.get("as_of") or _today_shanghai())[:10]
    summary = snap.get("summary") or {}
    all_matched: list[dict[str, Any]] = [
        r for r in (snap.get("all_matched") or []) if isinstance(r, dict)
    ]
    total_eval = safe_int(
        summary.get("evaluated_candidates")
        if summary.get("evaluated_candidates") is not None
        else (
            summary.get("total_evaluated")
            if summary.get("total_evaluated") is not None
            else summary.get("total_input_candidates")
        ),
        0,
    )
    total_matched = safe_int(
        summary.get("unique_matched_count")
        if summary.get("unique_matched_count") is not None
        else summary.get("total_matched"),
        len(all_matched),
    )
    strong_res = (
        safe_int(summary.get("strong_resonance_count"), 0)
        if summary.get("strong_resonance_count") is not None
        else sum(1 for r in all_matched if safe_int(r.get("n_tracks"), 0) >= 3)
    )
    v3_blocked = [
        r
        for r in all_matched
        if r.get("v3_dual_guardrail_pass") is False or r.get("cyclical_guardrail_pass") is False
    ]
    v3_passed = len(all_matched) - len(v3_blocked)
    high_cautions: list[dict[str, Any]] = [
        r for r in (snap.get("high_price_cautions") or []) if isinstance(r, dict)
    ]
    gate_counts = Counter(str(r.get("evr_gate") or "UNKNOWN").upper() for r in all_matched)
    matched_gate_str = " ｜ ".join(f"`{k}`: {v}" for k, v in sorted(gate_counts.items())) or "-"
    raw_market_gates = summary.get("evr_gate_counts")
    if isinstance(raw_market_gates, dict) and raw_market_gates:
        market_gate_str = " ｜ ".join(
            f"`{str(k).upper()}`: {safe_int(v, 0)}" for k, v in sorted(raw_market_gates.items())
        )
        gate_line = f"- **门禁分布**：全市场门禁：{market_gate_str} ｜ 命中池门禁：{matched_gate_str}"
    else:
        gate_line = f"- **门禁分布**：{matched_gate_str}"

    links = " ｜ ".join(
        [
            _blob_link(repo_url, state_branch, f"daily/{as_of}.md", f"当日归档 daily/{as_of}.md"),
            _blob_link(repo_url, state_branch, f"weekly/reports/weekly_research_pack_{as_of}.md", "完整研报 .md"),
            _blob_link(repo_url, state_branch, f"weekly/reports/weekly_matched_{as_of}.csv", "全量命中表 .csv"),
            _blob_link(repo_url, state_branch, f"weekly/snapshot_{as_of}.json", "快照 .json"),
            _blob_link(repo_url, state_branch, "README.md", "按天归档总目录"),
        ]
    )

    lines: list[str] = [
        f"# 📊 EVR 周度 8 轨主观基本面初筛全景看板（{as_of}）",
        "",
        f"- **持久化直达**：{links}",
        (
            f"- **核心统计**：评估 `{total_eval}` 支 → 命中 **{total_matched}** 支 ｜ "
            f"3轨+强共振 **{strong_res}** 支 ｜ V3双重护栏通过 **{v3_passed}** / 拦截 **{len(v3_blocked)}**"
        ),
        gate_line,
        "",
    ]

    report_md = _load_text(report_md_path)
    if report_md:
        lines.extend([report_md, "", "---", ""])

    # Top orthogonal resonance table (always shown, even on baseline runs!)
    resonance_sorted = sorted(
        all_matched,
        key=lambda r: (
            -safe_int(r.get("n_clusters"), safe_int(r.get("n_tracks"), 0)),
            -safe_int(r.get("n_tracks"), 0),
            -(finite_float(r.get("cluster_score")) or 0.0),
            -(finite_float(r.get("avg_score")) or 0.0),
        ),
    )
    lines.extend(
        [
            f"## 🔎 全市场多轨正交共振 Top {min(max_resonance, len(resonance_sorted))}（共 {len(all_matched)} 支命中）",
            "",
            "> 即使在首次基准运行下也完整展示当前全市场最强基本面共振候选，便于按天复核与挑选进入 `evr research deep`。",
            "",
        ]
    )
    if resonance_sorted:
        lines.extend(_render_candidate_table_rows(resonance_sorted[:max_resonance]))
    else:
        lines.append("- 本次暂无命中标的。")
    lines.append("")

    # Per-track collapsible Top N tables
    lines.extend(["## 🗂️ 8 大风格轨道分轨 Top 10 详情", ""])
    for t_id in _TRACK_ORDER:
        t_rows = [
            r
            for r in all_matched
            if t_id in (r.get("tracks_hit") or [])
        ]
        t_rows.sort(
            key=lambda r: -(
                (finite_float((r.get("track_scores") or {}).get(t_id)) or 0.0)
                if isinstance(r.get("track_scores"), dict)
                else 0.0
            )
        )
        t_label = _track_zh(t_id)
        if not t_rows:
            lines.append(f"<details><summary><b>{t_label}</b>（`{t_id}`，0 支）</summary>\n\n- 暂无命中。\n</details>")
            lines.append("")
            continue
        top_n = t_rows[:max_per_track]
        tbl = "\n".join(_render_candidate_table_rows(top_n, show_score_key=t_id))
        lines.append(
            f"<details><summary><b>{t_label}</b>（`{t_id}`，共 {len(t_rows)} 支，展开查看 Top {len(top_n)}）</summary>\n\n{tbl}\n</details>"
        )
        lines.append("")

    # V3 dual guardrail blocked list
    if v3_blocked:
        b_lines = [
            "| 代码 | 名称 | 行业 | PE | PB | V3护栏说明 | 命中的轨道 |",
            "|:---|:---|:---|---:|---:|:---|:---|",
        ]
        for r in v3_blocked[:20]:
            note = (
                r.get("v3_dual_guardrail_note")
                or r.get("cyclical_guardrail_note")
                or r.get("v3_stability_note")
                or "未通过V3护栏"
            )
            tracks_txt = "、".join(_track_zh(str(t)) for t in (r.get("tracks_hit") or [])[:3])
            b_lines.append(
                f"| `{_esc_cell(r.get('ticker'))}` | {_esc_cell(r.get('name'), 14)} | "
                f"{_esc_cell(r.get('industry'), 12)} | {_fmt_num(r.get('pe_ttm'), 1)} | "
                f"{_fmt_num(r.get('pb'), 2)} | {_esc_cell(note, 48)} | {_esc_cell(tracks_txt, 30)} |"
            )
        lines.append(
            f"<details><summary><b>🛡️ V3 双重护栏拦截清单</b>（共 {len(v3_blocked)} 支，展示前 {min(20, len(v3_blocked))} 支）</summary>\n\n"
            + "\n".join(b_lines)
            + "\n</details>"
        )
        lines.append("")

    # High-price caution list
    if high_cautions:
        hc_lines = [
            "| 代码 | 名称 | 行业 | 现价 | 52W分位 | 5Y PE分位 | 5Y PB分位 | 位置说明 |",
            "|:---|:---|:---|---:|---:|---:|---:|:---|",
        ]
        for r in high_cautions[:20]:
            p52 = finite_float(r.get("pos_52w"))
            pe5 = finite_float(r.get("pe_pct_5y"))
            pb5 = finite_float(r.get("pb_pct_5y"))
            hc_lines.append(
                f"| `{_esc_cell(r.get('ticker'))}` | {_esc_cell(r.get('name'), 14)} | "
                f"{_esc_cell(r.get('industry'), 12)} | {_fmt_num(r.get('price'), 2)} | "
                f"{f'{p52 * 100:.0f}%' if p52 is not None else '-'} | "
                f"{f'{pe5 * 100:.0f}%' if pe5 is not None else '-'} | "
                f"{f'{pb5 * 100:.0f}%' if pb5 is not None else '-'} | "
                f"{_esc_cell(r.get('price_position_detail'), 44)} |"
            )
        lines.append(
            f"<details><summary><b>⚠️ 高位警惕清单</b>（共 {len(high_cautions)} 支，展示前 {min(20, len(high_cautions))} 支）</summary>\n\n"
            + "\n".join(hc_lines)
            + "\n</details>"
        )
        lines.append("")

    # Industry distribution Top 15
    ind_counts = Counter(str(r.get("industry") or "未分类").strip() or "未分类" for r in all_matched)
    if ind_counts:
        top_inds = ind_counts.most_common(15)
        ind_tbl = [
            "| 行业 | 命中数 | 占命中池比例 |",
            "|:---|---:|---:|",
        ]
        denom = max(1, len(all_matched))
        for ind, cnt in top_inds:
            ind_tbl.append(f"| {_esc_cell(ind, 20)} | {cnt} | {cnt / denom * 100:.1f}% |")
        lines.append(
            "<details><summary><b>🏭 行业命中分布 Top 15</b></summary>\n\n"
            + "\n".join(ind_tbl)
            + "\n</details>"
        )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _load_same_day_store_events(
    event_store_db: str | Path | None,
    as_of: str,
) -> list[dict[str, Any]]:
    """Read all disclosures ingested or published on ``as_of`` from ResearchEventStore SQLite."""
    if not event_store_db:
        return []
    p = Path(event_store_db)
    if not p.is_file():
        return []
    day = str(as_of or "")[:10]
    if not day:
        return []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(p))
        conn.execute("PRAGMA busy_timeout = 5000")
        rows = conn.execute(
            "SELECT event_key, status, payload_json FROM events "
            "WHERE ingested_at = ? OR published_at = ? "
            "ORDER BY ingested_at DESC, event_key ASC",
            (day, day),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()

    dedup: dict[tuple[str, str, str, str], tuple[tuple[int, int, int, int], dict[str, Any]]] = {}
    for ek, status, payload_json in rows:
        try:
            payload = json.loads(payload_json) if payload_json else {}
        except (ValueError, TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        item = dict(payload)
        item.setdefault("event_key", str(ek))
        st_str = str(status or "")
        item["_store_status"] = st_str

        sym = _norm_sym(item.get("symbol"))
        logical_key = (
            (
                sym,
                str(item.get("event_type") or ""),
                str(item.get("report_period") or ""),
                str(item.get("ann_date") or ""),
            )
            if sym
            else (str(ek), "", "", "")
        )
        raw_pc = item.get("price_context")
        pc: dict[str, Any] = raw_pc if isinstance(raw_pc, dict) else {}
        raw_m = item.get("metrics")
        m: dict[str, Any] = raw_m if isinstance(raw_m, dict) else {}
        rank = (
            1 if finite_float(pc.get("price")) is not None else 0,
            1 if finite_float(pc.get("mv_yi")) is not None else 0,
            len(m),
            2 if st_str == "official_done" else (1 if st_str == "preliminary_done" else 0),
        )
        prev = dedup.get(logical_key)
        if prev is None or rank > prev[0]:
            dedup[logical_key] = (rank, item)
    return [entry[1] for entry in dedup.values()]


def _render_earnings_events_table(
    events: Sequence[dict[str, Any]],
    snap_by_sym: dict[str, dict[str, Any]],
) -> list[str]:
    lines = [
        "| 层级 | 代码 | 名称 | 类型 | 报告期 | 行业 | 市值(亿) | 现价 | PE/PB | 门禁 | 核心业绩指标 | 摘要 |",
        "|:---|:---|:---|:---|:---|:---|---:|---:|:---|:---|:---|:---|",
    ]
    for ev in events:
        sym = _norm_sym(ev.get("symbol"))
        s_row = snap_by_sym.get(sym, {})
        raw_pc = ev.get("price_context")
        pc: dict[str, Any] = raw_pc if isinstance(raw_pc, dict) else {}
        raw_m = ev.get("metrics")
        m: dict[str, Any] = raw_m if isinstance(raw_m, dict) else {}

        ind = _esc_cell(s_row.get("industry"), 10)
        mv = _fmt_num(pc.get("mv_yi") if pc.get("mv_yi") is not None else s_row.get("mv_yi"), 0)
        px = _fmt_num(pc.get("price") if pc.get("price") is not None else s_row.get("price"), 2)
        pe_v = pc.get("pe_ttm") if pc.get("pe_ttm") is not None else s_row.get("pe_ttm")
        pb_v = pc.get("pb") if pc.get("pb") is not None else s_row.get("pb")
        pe_pb = f"{_fmt_num(pe_v, 1)} / {_fmt_num(pb_v, 2)}"
        gate = _esc_cell(s_row.get("evr_gate") or "未在池中", 10)

        metric_bits: list[str] = []
        if m.get("forecast_type"):
            metric_bits.append(str(m["forecast_type"]))
        np_yoy = finite_float(m.get("net_profit_yoy_pct"))
        if np_yoy is not None:
            metric_bits.append(f"归母YoY {np_yoy:+.1f}%")
        rev_yoy = finite_float(m.get("revenue_yoy_pct"))
        if rev_yoy is not None:
            metric_bits.append(f"营收YoY {rev_yoy:+.1f}%")
        dedt_yoy = finite_float(m.get("dedt_yoy_pct"))
        if dedt_yoy is not None:
            metric_bits.append(f"扣非YoY {dedt_yoy:+.1f}%")
        roe_v = finite_float(m.get("roe_pct"))
        if roe_v is not None:
            metric_bits.append(f"ROE {roe_v:.1f}%")
        gap_v = finite_float(m.get("expectation_gap_score"))
        if gap_v is not None:
            metric_bits.append(f"预期差 {gap_v:.1f}")
        metrics_str = "；".join(metric_bits) or "-"

        lines.append(
            f"| {_esc_cell(ev.get('tier'), 12)} | `{sym}` | {_esc_cell(ev.get('name'), 12)} | "
            f"{_esc_cell(ev.get('event_type'), 14)} | {_esc_cell(ev.get('report_period'), 10)} | "
            f"{ind} | {mv} | {px} | {pe_pb} | {gate} | {_esc_cell(metrics_str, 46)} | "
            f"{_esc_cell(ev.get('headline'), 44)} |"
        )
    return lines


def render_earnings_gha_summary(
    flash_json_path: str | Path,
    flash_md_path: str | Path | None = None,
    *,
    snapshot_json_path: str | Path | None = None,
    earnings_reports_dir: str | Path | None = None,
    event_store_db: str | Path | None = None,
    repo_url: str = "",
    state_branch: str = "evr-state",
) -> str:
    """Render enriched daily-readable Markdown summary for ``earnings-watch.yml``."""
    flash = _load_json_dict(flash_json_path)
    as_of = str(flash.get("as_of") or _today_shanghai())[:10]
    stage = str(flash.get("stage") or "fast")
    new_events: list[dict[str, Any]] = [
        e for e in (flash.get("new_events") or []) if isinstance(e, dict)
    ]
    skipped = safe_int(flash.get("skipped_duplicates"), 0)
    official_summaries: list[dict[str, Any]] = [
        o for o in (flash.get("official_summaries") or []) if isinstance(o, dict)
    ]
    official_cnt = safe_int(flash.get("official_summaries_count"), len(official_summaries))
    waiting_list: list[str] = [str(w) for w in (flash.get("waiting_data") or []) if str(w).strip()]
    waiting_cnt = safe_int(flash.get("waiting_data_count"), len(waiting_list))

    same_day_events = _load_same_day_store_events(event_store_db, as_of)
    new_keys = {str(e.get("event_key") or "") for e in new_events if e.get("event_key")}
    has_prior_same_day = bool(same_day_events) and any(
        str(e.get("event_key") or "") not in new_keys for e in same_day_events
    )

    snap = _load_json_dict(snapshot_json_path)
    snap_by_sym: dict[str, dict[str, Any]] = {
        _norm_sym(r.get("ticker")): r
        for r in (snap.get("all_matched") or [])
        if isinstance(r, dict) and r.get("ticker")
    }
    snap_as_of = str(snap.get("as_of") or "")[:10]

    links = " ｜ ".join(
        [
            _blob_link(repo_url, state_branch, f"daily/{as_of}.md", f"当日归档 daily/{as_of}.md"),
            _blob_link(repo_url, state_branch, f"earnings/reports/earnings_flash_{as_of}.md", "今日快评 .md"),
            _blob_link(repo_url, state_branch, f"earnings/reports/earnings_flash_{as_of}.json", "今日数据 .json"),
            _blob_link(repo_url, state_branch, "weekly/latest_snapshot.json", "周度观察池"),
            _blob_link(repo_url, state_branch, "README.md", "按天归档总目录"),
        ]
    )

    same_day_note = f"（当日累计 **{len(same_day_events)}** 条）" if same_day_events else ""
    lines: list[str] = [
        f"# 📰 EVR 财报时间窗监控看板（{as_of} · `{stage}`）",
        "",
        f"- **持久化直达**：{links}",
        (
            f"- **执行概况**：本窗口新增 **{len(new_events)}** 条{same_day_note} ｜ 已去重跳过 `{skipped}` ｜ "
            f"正式重算 `{official_cnt}` ｜ 等待三表 `{waiting_cnt}` ｜ "
            f"关联周度池 `{snap_as_of or '未加载'}`（{len(snap_by_sym)} 支）"
        ),
        "",
    ]

    # Enriched current-window disclosures table
    lines.extend(["## 1. 今日新增披露明细（本窗口）", ""])
    if new_events:
        lines.extend(_render_earnings_events_table(new_events, snap_by_sym))
    else:
        lines.append("- 本窗口无新增披露。")
    lines.append("")

    # Retain earlier same-day disclosures captured in previous windows (avoid wiping summary on quiet reruns)
    if has_prior_same_day:
        lines.extend([f"## 1b. 今日累计已捕获全部披露（共 {len(same_day_events)} 条，含此前窗口）", ""])
        lines.extend(_render_earnings_events_table(same_day_events, snap_by_sym))
        lines.append("")

    # Official 3-statement recomputation results
    if official_summaries:
        lines.extend(["## 1c. 正式三表重算结果（Official）", ""])
        lines.extend(
            [
                "| 代码 | 报告期 | 门禁结果 | FQE 评级 | 一页摘要链接 |",
                "|:---|:---|:---:|:---:|:---|",
            ]
        )
        for item in official_summaries:
            o_sym = _norm_sym(item.get("symbol"))
            o_rp = _esc_cell(item.get("report_period"), 12)
            o_gate = _esc_cell(item.get("gate_action") or "-", 12)
            o_fqe = _esc_cell(item.get("fqe_grade") or "-", 10)
            sp = str(item.get("summary_path") or "")
            s_fname = Path(sp).name if sp else ""
            o_link = (
                _blob_link(repo_url, state_branch, f"earnings/reports/official/{s_fname}", s_fname)
                if s_fname
                else "-"
            )
            lines.append(f"| `{o_sym}` | `{o_rp}` | `{o_gate}` | `{o_fqe}` | {o_link} |")
        lines.append("")

    if waiting_list:
        lines.extend([f"### 等待三表就绪（{len(waiting_list)} 支）", ""])
        for w in waiting_list[:30]:
            lines.append(f"- `{_esc_cell(w, 40)}`")
        if len(waiting_list) > 30:
            lines.append(f"- ...（另有 {len(waiting_list) - 30} 支）")
        lines.append("")

    # Full flash Markdown report
    flash_md = _load_text(flash_md_path)
    if flash_md:
        lines.extend([flash_md, "", "---", ""])

    # Last 7 days rolling archive table
    if earnings_reports_dir:
        rep_dir = Path(earnings_reports_dir)
        if rep_dir.is_dir():
            hist_files = sorted(rep_dir.glob("earnings_flash_*.json"), reverse=True)[:7]
            if hist_files:
                lines.extend(["## 2. 近 7 日财报事件按天回看", ""])
                lines.extend(
                    [
                        "| 日期 | 阶段 | 新增数 | 代表标的与指标 | 报告链接 |",
                        "|:---|:---|---:|:---|:---|",
                    ]
                )
                for hf in hist_files:
                    hd = _load_json_dict(hf)
                    h_date = str(hd.get("as_of") or hf.stem.replace("earnings_flash_", ""))[:10]
                    h_stage = str(hd.get("stage") or "-")
                    h_evs = [e for e in (hd.get("new_events") or []) if isinstance(e, dict)]
                    preview_bits = [
                        f"`{e.get('symbol')}` {e.get('name', '')}" for e in h_evs[:5]
                    ]
                    if len(h_evs) > 5:
                        preview_bits.append(f"等 {len(h_evs)} 支")
                    preview = "、".join(preview_bits) if preview_bits else "无新增"
                    link = _blob_link(repo_url, state_branch, f"earnings/reports/earnings_flash_{h_date}.md", f"{h_date}.md")
                    lines.append(f"| `{h_date}` | `{h_stage}` | {len(h_evs)} | {_esc_cell(preview, 68)} | {link} |")
                lines.append("")

    # Collapsible top 15 from weekly pool so quiet days are still rich to browse
    if snap_by_sym:
        top_pool = sorted(
            snap_by_sym.values(),
            key=lambda r: (
                -safe_int(r.get("n_clusters"), safe_int(r.get("n_tracks"), 0)),
                -safe_int(r.get("n_tracks"), 0),
                -(finite_float(r.get("cluster_score")) or 0.0),
            ),
        )[:15]
        tbl = "\n".join(_render_candidate_table_rows(top_pool))
        lines.append(
            f"<details><summary><b>📌 最新周度观察池强共振 Top {len(top_pool)} 速览</b>（基准日 {snap_as_of or '-'}）</summary>\n\n{tbl}\n</details>"
        )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_deep_research_gha_summary(
    case_dir: str | Path,
    *,
    repo_url: str = "",
    state_branch: str = "evr-state",
) -> str:
    """Render comprehensive Markdown summary for ``deep-research.yml``."""
    cdir = Path(case_dir)
    ledger = _load_json_dict(cdir / "ledger.json")
    sym = _norm_sym(ledger.get("symbol") or cdir.name)
    name = str(ledger.get("name") or sym)
    as_of = str(ledger.get("as_of") or _today_shanghai())[:10]
    raw_mkt = ledger.get("market_data")
    mkt: dict[str, Any] = raw_mkt if isinstance(raw_mkt, dict) else {}
    industry = str(mkt.get("sw_l3_industry") or ledger.get("industry") or "-")
    price = _fmt_num(mkt.get("price"), 2)
    mcap_yi = _fmt_yi(mkt.get("market_cap"), 1)
    pe_ttm = _fmt_num(mkt.get("pe_ttm"), 1)
    pb = _fmt_num(mkt.get("pb"), 2)

    evr_verdict = _load_json_dict(cdir / "raw" / "evr" / "verdict.json")
    fqe_verdict = _load_json_dict(cdir / "financial_quality" / "verdict.json")
    forensics_gate = _load_json_dict(cdir / "forensics" / "forensics_gate.json")
    scorecard = _load_json_dict(cdir / "forensics" / "fragility_scorecard.json")
    monitor_90d = _load_json_dict(cdir / "forensics" / "90d_monitor_plan.json")
    risk_assess = _load_json_dict(cdir / "risk_monitor" / "risk_assessment.json")
    qa_report = _load_json_dict(cdir / "integrated" / "qa_report.json")

    evr_gate = str(
        ((evr_verdict.get("augmented_gate") or evr_verdict.get("quant_only_gate") or {})).get("action")
        if isinstance(evr_verdict.get("augmented_gate") or evr_verdict.get("quant_only_gate"), dict)
        else "-"
    )
    fqe_grade = str(fqe_verdict.get("grade") or "-")
    ff_gate = str(forensics_gate.get("gate_action") or "-")
    rm_status = str(risk_assess.get("gate_action") or risk_assess.get("status") or "-")
    qa_verdict = str(qa_report.get("qa_verdict") or "-")

    rel_base = f"cases/{sym}"
    links = " ｜ ".join(
        [
            _blob_link(repo_url, state_branch, f"daily/{as_of}.md", f"当日归档 daily/{as_of}.md"),
            _blob_link(repo_url, state_branch, f"{rel_base}/integrated/one_page_summary.md", "一页摘要"),
            _blob_link(repo_url, state_branch, f"{rel_base}/integrated/ic_memo.md", "IC底稿"),
            _blob_link(repo_url, state_branch, f"{rel_base}/integrated/manual_checklist.md", "核查清单"),
            _blob_link(repo_url, state_branch, f"{rel_base}/ledger.json", "原始账本 JSON"),
            _blob_link(repo_url, state_branch, "README.md", "按天归档总目录"),
        ]
    )

    lines: list[str] = [
        f"# 🔬 EVR 单股深度研究档案：{name}（`{sym}` · {as_of}）",
        "",
        f"- **持久化直达**：{links}",
        (
            f"- **行情估值**：行业 `{industry}` ｜ 现价 `{price}` ｜ 市值 `{mcap_yi}` 亿 ｜ "
            f"PE `{pe_ttm}` ｜ PB `{pb}`"
        ),
        (
            f"- **五维体检**：EVR门禁 `{evr_gate}` ｜ Forensics `{ff_gate}` ｜ "
            f"FQE `{fqe_grade}` ｜ Risk Monitor `{rm_status}` ｜ QA `{qa_verdict}`"
        ),
        "",
    ]

    one_page = _load_text(cdir / "integrated" / "one_page_summary.md")
    if one_page:
        lines.extend([one_page, "", "---", ""])

    # Financial statement history table (latest 6 periods)
    periods = [p for p in (ledger.get("periods") or []) if isinstance(p, dict)]
    if periods:
        periods_sorted = sorted(
            periods,
            key=lambda p: str(p.get("report_period") or p.get("period_end") or ""),
            reverse=True,
        )[:6]
        lines.extend(
            [
                "## 近 6 期核心财务报表与现金流（单位：亿元）",
                "",
                "| 报告期 | 披露日 | 营收 | 营业利润 | 归母净利 | 扣非净利 | OCF | CapEx | 货币资金 | 有息负债 | 归母净资产 | OCF/NI |",
                "|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for p in periods_sorted:
            rp = _esc_cell(p.get("report_period") or p.get("period_end"), 10)
            pub = _esc_cell(p.get("published_date"), 10)
            ni = finite_float(p.get("net_profit_parent"))
            ocf = finite_float(p.get("ocf"))
            ocf_ni = f"{ocf / ni:.2f}" if (ocf is not None and ni is not None and ni > 0) else "-"
            debt_sum = sum(finite_float(p.get(k)) or 0.0 for k in _INTEREST_BEARING_KEYS)
            lines.append(
                f"| `{rp}` | `{pub}` | {_fmt_yi(p.get('revenue'))} | {_fmt_yi(p.get('operating_profit'))} | "
                f"{_fmt_yi(p.get('net_profit_parent'))} | {_fmt_yi(p.get('deducted_net_profit'))} | "
                f"{_fmt_yi(p.get('ocf'))} | {_fmt_yi(p.get('capex'))} | {_fmt_yi(p.get('monetary_funds'))} | "
                f"{_fmt_yi(debt_sum)} | {_fmt_yi(p.get('parent_equity'))} | {ocf_ni} |"
            )
        lines.append("")

    ic_memo = _load_text(cdir / "integrated" / "ic_memo.md")
    if ic_memo:
        lines.extend([ic_memo, "", "---", ""])

    checklist = _load_text(cdir / "integrated" / "manual_checklist.md")
    if checklist:
        lines.extend([checklist, ""])

    if scorecard or monitor_90d:
        det_lines: list[str] = []
        if scorecard:
            dims = scorecard.get("dimension_scores") or scorecard.get("dimensions") or {}
            if isinstance(dims, dict) and dims:
                det_lines.append("### Forensics 脆弱性分项评分")
                det_lines.append("| 维度 | 得分 |")
                det_lines.append("|:---|---:|")
                for k, v in dims.items():
                    det_lines.append(f"| `{k}` | {_esc_cell(v, 24)} |")
                det_lines.append("")
        if monitor_90d:
            items = monitor_90d.get("items") or monitor_90d.get("checkpoints") or []
            if isinstance(items, list) and items:
                det_lines.append("### 90 天跟踪检查点")
                for it in items[:10]:
                    if isinstance(it, dict):
                        det_lines.append(
                            f"- `{it.get('metric') or it.get('id') or 'check'}`："
                            f"{_esc_cell(it.get('description') or it.get('trigger') or it, 120)}"
                        )
                    else:
                        det_lines.append(f"- {_esc_cell(it, 120)}")
        if det_lines:
            lines.append(
                "<details><summary><b>🛡️ 财务取证分项与 90 天监控计划</b></summary>\n\n"
                + "\n".join(det_lines)
                + "\n</details>"
            )
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _upsert_marked_section(existing: str, key: str, title: str, body: str) -> str:
    safe_key = re.sub(r"[^a-zA-Z0-9_-]+", "_", key).strip("_") or "section"
    start_tag = f"<!-- SECTION:{safe_key}:START -->"
    end_tag = f"<!-- SECTION:{safe_key}:END -->"
    block = f"{start_tag}\n{body.rstrip()}\n{end_tag}"
    pattern = re.compile(
        re.escape(start_tag) + r".*?" + re.escape(end_tag),
        flags=re.DOTALL,
    )
    if pattern.search(existing):
        return pattern.sub(block, existing).rstrip() + "\n"
    base = existing.rstrip()
    if not base:
        base = f"# {title}\n"
    return f"{base}\n\n{block}\n"


def update_evr_state_daily_index(
    state_dir: str | Path,
    *,
    daily_date: str = "",
    daily_section_key: str = "",
    daily_markdown: str = "",
    repo_url: str = "",
    state_branch: str = "evr-state",
    max_days: int = 60,
) -> Path:
    """Update ``daily/YYYY-MM-DD.md`` (idempotently per section) and rebuild ``README.md`` index."""
    root = Path(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    daily_dir = root / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)

    eff_date = (daily_date or _today_shanghai())[:10]
    daily_path = daily_dir / f"{eff_date}.md"
    if daily_section_key and daily_markdown.strip():
        existing = _load_text(daily_path)
        if not existing:
            existing = f"# EVR 每日投研报告汇总（{eff_date}）\n"
        updated = _upsert_marked_section(existing, daily_section_key, f"EVR 每日投研报告汇总（{eff_date}）", daily_markdown)
        atomic_write_text(daily_path, updated, encoding="utf-8")

    # Collect all known dates across daily/, weekly/reports/, earnings/reports/
    dates: set[str] = set()
    date_re = re.compile(r"(\d{4}-\d{2}-\d{2})")
    for p in daily_dir.glob("*.md"):
        m = date_re.search(p.stem)
        if m:
            dates.add(m.group(1))
    weekly_rep_dir = root / "weekly" / "reports"
    if weekly_rep_dir.is_dir():
        for p in weekly_rep_dir.glob("weekly_research_pack_*.md"):
            m = date_re.search(p.stem)
            if m:
                dates.add(m.group(1))
    earn_rep_dir = root / "earnings" / "reports"
    if earn_rep_dir.is_dir():
        for p in earn_rep_dir.glob("earnings_flash_*.md"):
            m = date_re.search(p.stem)
            if m:
                dates.add(m.group(1))

    readme_lines: list[str] = [
        f"# EVR 持久化投研状态与按天报告归档（`{state_branch}`）",
        "",
        "本分支由 GitHub Actions 自动维护（请勿合并回 `main`）。打开下方任意日期即可回看当天全部周报、财报快评与单股深研内容。",
        "",
        "## 📅 按天浏览归档（最近 60 天）",
        "",
        "| 日期 | 当日汇总 | 周度 8 轨初筛 | 财报时间窗快评 |",
        "|:---|:---|:---|:---|",
    ]
    for d in sorted(dates, reverse=True)[:max_days]:
        d_col = (
            _blob_link(repo_url, state_branch, f"daily/{d}.md", f"daily/{d}.md")
            if (daily_dir / f"{d}.md").is_file()
            else "-"
        )
        w_col = (
            _blob_link(repo_url, state_branch, f"weekly/reports/weekly_research_pack_{d}.md", "周报")
            + " / "
            + _blob_link(repo_url, state_branch, f"weekly/reports/weekly_matched_{d}.csv", "CSV")
            if (weekly_rep_dir / f"weekly_research_pack_{d}.md").is_file()
            else "-"
        )
        e_col = (
            _blob_link(repo_url, state_branch, f"earnings/reports/earnings_flash_{d}.md", "财报快评")
            if (earn_rep_dir / f"earnings_flash_{d}.md").is_file()
            else "-"
        )
        readme_lines.append(f"| `{d}` | {d_col} | {w_col} | {e_col} |")
    if not dates:
        readme_lines.append("| - | 暂无记录 | - | - |")

    cases_dir = root / "cases"
    if cases_dir.is_dir():
        case_dirs = sorted(p for p in cases_dir.iterdir() if p.is_dir())
        if case_dirs:
            readme_lines.extend(
                [
                    "",
                    "## 🔬 已建档单股深度研究",
                    "",
                    "| 代码 | 名称 | 基准日 | 档案直达 |",
                    "|:---|:---|:---|:---|",
                ]
            )
            for cd in case_dirs:
                ld = _load_json_dict(cd / "ledger.json")
                c_sym = _norm_sym(ld.get("symbol") or cd.name)
                c_name = _esc_cell(ld.get("name") or c_sym, 16)
                c_asof = str(ld.get("as_of") or "-")[:10]
                c_links = " / ".join(
                    [
                        _blob_link(repo_url, state_branch, f"cases/{cd.name}/integrated/one_page_summary.md", "一页摘要"),
                        _blob_link(repo_url, state_branch, f"cases/{cd.name}/integrated/ic_memo.md", "IC底稿"),
                        _blob_link(repo_url, state_branch, f"cases/{cd.name}/integrated/manual_checklist.md", "核查清单"),
                    ]
                )
                readme_lines.append(f"| `{c_sym}` | {c_name} | `{c_asof}` | {c_links} |")

    readme_lines.extend(
        [
            "",
            "## 目录说明",
            "",
            "- `daily/`：按天合并汇总（同一天的周报、财报监控与单股深研都在同一页）。",
            "- `weekly/`：周度 8 轨快照（`latest_snapshot.json`、`snapshot_YYYY-MM-DD.json`）及 `reports/`。",
            "- `earnings/`：SQLite 财报事件去重台账与 `reports/`。",
            "- `cases/`：单股深度研究档案。",
            "",
        ]
    )
    readme_path = root / "README.md"
    atomic_write_text(readme_path, "\n".join(readme_lines), encoding="utf-8")
    return daily_path


def _write_summary(out_summary: str | Path | None, markdown: str) -> None:
    if not out_summary:
        return
    dest = Path(out_summary)
    dest.parent.mkdir(parents=True, exist_ok=True)
    truncated = _truncate_utf8(markdown)
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(truncated)
        if not truncated.endswith("\n"):
            fh.write("\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m equity_valuation_risk.presentation.gha_summary",
        description="Render detailed GitHub Actions summaries and update evr-state daily index.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_weekly = sub.add_parser("weekly", help="Render weekly 8-track summary.")
    p_weekly.add_argument("--snapshot-json", required=True)
    p_weekly.add_argument("--report-md", default=None)
    p_weekly.add_argument("--state-dir", default=None)
    p_weekly.add_argument("--out-summary", default=None)
    p_weekly.add_argument("--repo-url", default="")
    p_weekly.add_argument("--state-branch", default="evr-state")

    p_earn = sub.add_parser("earnings", help="Render earnings watcher summary.")
    p_earn.add_argument("--flash-json", required=True)
    p_earn.add_argument("--flash-md", default=None)
    p_earn.add_argument("--snapshot-json", default=None)
    p_earn.add_argument("--earnings-reports-dir", default=None)
    p_earn.add_argument("--event-store-db", default=None)
    p_earn.add_argument("--state-dir", default=None)
    p_earn.add_argument("--out-summary", default=None)
    p_earn.add_argument("--repo-url", default="")
    p_earn.add_argument("--state-branch", default="evr-state")

    p_deep = sub.add_parser("deep", help="Render single-stock deep research summary.")
    p_deep.add_argument("--case-dir", required=True)
    p_deep.add_argument("--state-dir", default=None)
    p_deep.add_argument("--out-summary", default=None)
    p_deep.add_argument("--repo-url", default="")
    p_deep.add_argument("--state-branch", default="evr-state")

    ns = parser.parse_args(list(argv) if argv is not None else None)
    if ns.cmd == "weekly":
        snap = _load_json_dict(ns.snapshot_json)
        eff_date = str(snap.get("as_of") or _today_shanghai())[:10]
        md = render_weekly_gha_summary(
            ns.snapshot_json,
            ns.report_md,
            repo_url=ns.repo_url,
            state_branch=ns.state_branch,
        )
        section_key = "weekly"
    elif ns.cmd == "earnings":
        flash = _load_json_dict(ns.flash_json)
        eff_date = str(flash.get("as_of") or _today_shanghai())[:10]
        stage = str(flash.get("stage") or "fast")
        md = render_earnings_gha_summary(
            ns.flash_json,
            ns.flash_md,
            snapshot_json_path=ns.snapshot_json,
            earnings_reports_dir=ns.earnings_reports_dir,
            event_store_db=ns.event_store_db,
            repo_url=ns.repo_url,
            state_branch=ns.state_branch,
        )
        section_key = f"earnings_{stage}"
    else:
        cdir = Path(ns.case_dir)
        ld = _load_json_dict(cdir / "ledger.json")
        sym = _norm_sym(ld.get("symbol") or cdir.name)
        eff_date = str(ld.get("as_of") or _today_shanghai())[:10]
        md = render_deep_research_gha_summary(
            cdir,
            repo_url=ns.repo_url,
            state_branch=ns.state_branch,
        )
        section_key = f"deep_{sym}"

    _write_summary(ns.out_summary, md)
    if ns.state_dir:
        daily_path = update_evr_state_daily_index(
            ns.state_dir,
            daily_date=eff_date,
            daily_section_key=section_key,
            daily_markdown=md,
            repo_url=ns.repo_url,
            state_branch=ns.state_branch,
        )
        print(f"[gha_summary] Updated daily index: {daily_path} ({len(md)} chars)")
    else:
        print(f"[gha_summary] Rendered {ns.cmd} summary ({len(md)} chars)")
    return 0


__all__ = [
    "main",
    "render_deep_research_gha_summary",
    "render_earnings_gha_summary",
    "render_weekly_gha_summary",
    "update_evr_state_daily_index",
]


if __name__ == "__main__":
    raise SystemExit(main())
