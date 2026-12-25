"""Tests for rich GitHub Actions Step Summary & evr-state daily archive index."""

from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.deep_research.cli import _build_manual_checklist_markdown
from equity_valuation_risk.presentation.gha_summary import (
    render_deep_research_gha_summary,
    render_earnings_gha_summary,
    render_weekly_gha_summary,
    update_evr_state_daily_index,
)


def test_manual_checklist_formats_red_flag_dicts_cleanly() -> None:
    md = _build_manual_checklist_markdown(
        "600519.SH",
        "贵州茅台",
        "2026-12-25",
        {
            "modules": {
                "fqe": {
                    "red_flags": [
                        {
                            "id": "flag_ocf_support_2025FY",
                            "severity": "medium",
                            "title": "经营现金流无法支撑报告净利润",
                            "description": "2025FY OCF/NI=0.75，低于 0.80",
                            "rule_id": "fq_cash_003",
                        }
                    ]
                },
                "evr_core": {"augmented_gate_action": "PASS"},
            }
        },
        None,
    )
    assert "{'id':" not in md
    assert "[MEDIUM] 经营现金流无法支撑报告净利润" in md
    assert "fq_cash_003" in md
    assert "2025FY OCF/NI=0.75" in md


def test_render_weekly_gha_summary_includes_resonance_tracks_and_v3(tmp_path: Path) -> None:
    snap_path = tmp_path / "latest_snapshot.json"
    md_path = tmp_path / "weekly.md"
    snap_path.write_text(
        json.dumps(
            {
                "as_of": "2026-12-25",
                "summary": {"total_evaluated": 5400, "total_matched": 2},
                "high_price_cautions": [
                    {
                        "ticker": "000001.SZ",
                        "name": "高位股",
                        "industry": "化工原料",
                        "price": 20.5,
                        "pos_52w": 0.92,
                        "pe_pct_5y": 0.88,
                        "pb_pct_5y": 0.85,
                        "price_position_detail": "52周92%",
                    }
                ],
                "all_matched": [
                    {
                        "ticker": "600519.SH",
                        "name": "贵州茅台",
                        "industry": "白酒",
                        "mv_yi": 18000.0,
                        "price": 1500.0,
                        "pe_ttm": 20.0,
                        "pb": 7.5,
                        "dv_ttm_pct": 3.5,
                        "roic_pct": 34.0,
                        "rev_yoy_pct": 12.0,
                        "dedt_yoy_pct": 14.0,
                        "ocf_to_ni": 1.05,
                        "n_tracks": 3,
                        "n_clusters": 3,
                        "cluster_score": 88.0,
                        "avg_score": 82.0,
                        "tracks_hit": [
                            "A_DEEP_VALUE_DIVIDEND",
                            "G_HIGH_OCF_YIELD",
                            "J_NET_CASH_FORTRESS_COMPOUNDER",
                        ],
                        "track_scores": {
                            "A_DEEP_VALUE_DIVIDEND": 80.0,
                            "G_HIGH_OCF_YIELD": 85.0,
                            "J_NET_CASH_FORTRESS_COMPOUNDER": 81.0,
                        },
                        "evr_gate": "PASS",
                        "price_position": "合理区",
                        "v3_dual_guardrail_pass": True,
                    },
                    {
                        "ticker": "601699.SH",
                        "name": "周期股",
                        "industry": "煤炭开采",
                        "mv_yi": 380.0,
                        "price": 12.5,
                        "pe_ttm": 4.2,
                        "pb": 2.4,
                        "n_tracks": 1,
                        "n_clusters": 1,
                        "tracks_hit": ["K_CYCLE_TURNAROUND"],
                        "track_scores": {"K_CYCLE_TURNAROUND": 78.0},
                        "evr_gate": "PASS",
                        "price_position": "低位区",
                        "v3_dual_guardrail_pass": False,
                        "cyclical_guardrail_pass": False,
                        "v3_dual_guardrail_note": "强周期PB=2.40>2.0；强周期PE=4.20<6.0",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    md_path.write_text("# 原周报正文\n", encoding="utf-8")

    out = render_weekly_gha_summary(
        snap_path,
        md_path,
        repo_url="https://github.com/yuping322/equity-valuation-risk",
    )
    assert "全市场多轨正交共振 Top" in out
    assert "600519.SH" in out
    assert "8 大风格轨道分轨 Top 10 详情" in out
    assert "V3 双重护栏拦截清单" in out
    assert "强周期PB=2.40>2.0" in out
    assert "高位警惕清单" in out
    assert "行业命中分布 Top 15" in out
    assert "daily/2026-12-25.md" in out


def test_render_earnings_gha_summary_enriches_from_snapshot_and_history(tmp_path: Path) -> None:
    rep_dir = tmp_path / "earnings" / "reports"
    rep_dir.mkdir(parents=True)
    flash_json = rep_dir / "earnings_flash_2026-12-25.json"
    flash_md = rep_dir / "earnings_flash_2026-12-25.md"
    flash_json.write_text(
        json.dumps(
            {
                "as_of": "2026-12-25",
                "stage": "fast",
                "new_events_count": 1,
                "skipped_duplicates": 0,
                "new_events": [
                    {
                        "symbol": "600519.SH",
                        "name": "贵州茅台",
                        "event_type": "earnings_preannouncement",
                        "report_period": "2026-12-31",
                        "tier": "TIER1_CORE",
                        "headline": "预增15%",
                        "metrics": {"forecast_type": "预增", "net_profit_yoy_pct": 15.0, "expectation_gap_score": 66.2},
                        "price_context": {},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    flash_md.write_text("# 财报快评正文\n", encoding="utf-8")
    (rep_dir / "earnings_flash_2026-12-24.json").write_text(
        json.dumps({"as_of": "2026-12-24", "stage": "full", "new_events": []}),
        encoding="utf-8",
    )
    snap_json = tmp_path / "latest_snapshot.json"
    snap_json.write_text(
        json.dumps(
            {
                "as_of": "2026-12-24",
                "all_matched": [
                    {
                        "ticker": "600519.SH",
                        "name": "贵州茅台",
                        "industry": "白酒",
                        "mv_yi": 18000.0,
                        "price": 1510.0,
                        "pe_ttm": 20.5,
                        "pb": 7.6,
                        "evr_gate": "PASS",
                        "n_clusters": 2,
                        "n_tracks": 2,
                        "tracks_hit": ["A_DEEP_VALUE_DIVIDEND", "G_HIGH_OCF_YIELD"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    out = render_earnings_gha_summary(
        flash_json,
        flash_md,
        snapshot_json_path=snap_json,
        earnings_reports_dir=rep_dir,
        repo_url="https://github.com/yuping322/equity-valuation-risk",
    )
    assert "白酒" in out
    assert "1510.00" in out
    assert "20.5 / 7.60" in out
    assert "近 7 日财报事件按天回看" in out
    assert "2026-12-24" in out
    assert "最新周度观察池强共振 Top" in out


def test_render_deep_research_and_daily_index_idempotent(tmp_path: Path) -> None:
    case_dir = tmp_path / "cases" / "600519.SH"
    (case_dir / "integrated").mkdir(parents=True)
    (case_dir / "raw" / "evr").mkdir(parents=True)
    (case_dir / "financial_quality").mkdir(parents=True)
    (case_dir / "forensics").mkdir(parents=True)
    (case_dir / "risk_monitor").mkdir(parents=True)

    (case_dir / "ledger.json").write_text(
        json.dumps(
            {
                "symbol": "600519.SH",
                "name": "贵州茅台",
                "as_of": "2026-12-25",
                "market_data": {"sw_l3_industry": "白酒", "price": 1500.0, "market_cap": 1.8e12, "pe_ttm": 20.0, "pb": 7.5},
                "periods": [
                    {
                        "report_period": "2025-12-31",
                        "published_date": "2026-04-01",
                        "revenue": 1.7e11,
                        "operating_profit": 1.1e11,
                        "net_profit_parent": 8.2e10,
                        "deducted_net_profit": 8.1e10,
                        "ocf": 6.2e10,
                        "capex": 5e9,
                        "monetary_funds": 5.5e10,
                        "short_term_debt": 0.0,
                        "parent_equity": 2.4e11,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (case_dir / "integrated" / "one_page_summary.md").write_text("# 一页摘要\n", encoding="utf-8")
    (case_dir / "integrated" / "ic_memo.md").write_text("# IC底稿\n", encoding="utf-8")
    (case_dir / "integrated" / "manual_checklist.md").write_text("# 核查清单\n", encoding="utf-8")
    (case_dir / "raw" / "evr" / "verdict.json").write_text(json.dumps({"augmented_gate": {"action": "PASS"}}), encoding="utf-8")
    (case_dir / "financial_quality" / "verdict.json").write_text(json.dumps({"grade": "B"}), encoding="utf-8")
    (case_dir / "forensics" / "forensics_gate.json").write_text(json.dumps({"gate_action": "PASS"}), encoding="utf-8")
    (case_dir / "forensics" / "fragility_scorecard.json").write_text(json.dumps({"dimension_scores": {"FQ": 20}}), encoding="utf-8")
    (case_dir / "risk_monitor" / "risk_assessment.json").write_text(json.dumps({"gate_action": "PASS"}), encoding="utf-8")

    md = render_deep_research_gha_summary(
        case_dir,
        repo_url="https://github.com/yuping322/equity-valuation-risk",
    )
    assert "近 6 期核心财务报表与现金流" in md
    assert "1,700.00" in md
    assert "0.76" in md
    assert "IC底稿" in md
    assert "核查清单" in md
    assert "Forensics 脆弱性分项评分" in md

    # Daily index combines multiple sections idempotently
    weekly_rep = tmp_path / "weekly" / "reports"
    weekly_rep.mkdir(parents=True)
    (weekly_rep / "weekly_research_pack_2026-12-25.md").write_text("# W\n", encoding="utf-8")

    dp = update_evr_state_daily_index(
        tmp_path,
        daily_date="2026-12-25",
        daily_section_key="weekly",
        daily_markdown="## 周报A\n",
        repo_url="https://github.com/yuping322/equity-valuation-risk",
    )
    update_evr_state_daily_index(
        tmp_path,
        daily_date="2026-12-25",
        daily_section_key="deep_600519.SH",
        daily_markdown=md,
        repo_url="https://github.com/yuping322/equity-valuation-risk",
    )
    # Updating same key replaces in place instead of duplicating
    update_evr_state_daily_index(
        tmp_path,
        daily_date="2026-12-25",
        daily_section_key="weekly",
        daily_markdown="## 周报B\n",
        repo_url="https://github.com/yuping322/equity-valuation-risk",
    )
    daily_text = dp.read_text(encoding="utf-8")
    assert "周报A" not in daily_text
    assert daily_text.count("周报B") == 1
    assert "600519.SH" in daily_text

    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "按天浏览归档" in readme
    assert "daily/2026-12-25.md" in readme
    assert "已建档单股深度研究" in readme
    assert "cases/600519.SH/integrated/one_page_summary.md" in readme


def test_render_earnings_retains_same_day_sqlite_events_and_official_section(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "index.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE events (
                event_key TEXT PRIMARY KEY,
                instrument_id TEXT NOT NULL,
                source TEXT NOT NULL,
                announcement_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                report_period TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                published_at TEXT NOT NULL,
                ingested_at TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "ek_morning",
                "CN:600519.SH",
                "tushare:forecast",
                "ann_1",
                "earnings_forecast",
                "2026-12-31",
                1,
                "2026-12-25",
                "2026-12-25",
                "discovered",
                json.dumps(
                    {
                        "event_key": "ek_morning",
                        "symbol": "600519.SH",
                        "name": "贵州茅台",
                        "event_type": "earnings_preannouncement",
                        "report_period": "2026-12-31",
                        "tier": "TIER1_CORE",
                        "headline": "早间已捕获预增",
                        "metrics": {"forecast_type": "预增", "net_profit_yoy_pct": 18.0},
                        "price_context": {"price": 1500.0},
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    flash_json = tmp_path / "earnings_flash_2026-12-25.json"
    flash_json.write_text(
        json.dumps(
            {
                "as_of": "2026-12-25",
                "stage": "fast",
                "new_events_count": 0,
                "skipped_duplicates": 1,
                "new_events": [],
                "official_summaries_count": 1,
                "official_summaries": [
                    {
                        "symbol": "600519.SH",
                        "report_period": "2026-09-30",
                        "gate_action": "PASS",
                        "fqe_grade": "A",
                        "summary_path": "/tmp/official/600519_2026-09-30_summary.md",
                    }
                ],
                "waiting_data_count": 1,
                "waiting_data": ["000858.SZ (2026-09-30)"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    out = render_earnings_gha_summary(
        flash_json,
        event_store_db=db_path,
        repo_url="https://github.com/yuping322/equity-valuation-risk",
    )
    assert "今日累计已捕获全部披露（共 1 条，含此前窗口）" in out
    assert "早间已捕获预增" in out
    assert "正式三表重算结果（Official）" in out
    assert "600519_2026-09-30_summary.md" in out
    assert "等待三表就绪（1 支）" in out
    assert "000858.SZ (2026-09-30)" in out


def test_weekly_summary_reads_real_screener_keys_and_sqlite_dedups_richer_row(tmp_path: Path) -> None:
    import sqlite3

    # 1. Real weekly_screener.py summary schema
    snap_path = tmp_path / "latest_snapshot.json"
    snap_path.write_text(
        json.dumps(
            {
                "as_of": "2026-12-24",
                "summary": {
                    "total_input_candidates": 5455,
                    "evaluated_candidates": 5455,
                    "unique_matched_count": 627,
                    "strong_resonance_count": 32,
                    "evr_gate_counts": {"PASS": 2343, "WATCH": 2040, "REDUCE": 681, "VETO": 391},
                },
                "all_matched": [
                    {
                        "ticker": "600519.SH",
                        "name": "贵州茅台",
                        "industry": "白酒",
                        "evr_gate": "PASS",
                        "n_tracks": 3,
                        "tracks_hit": ["A_DEEP_VALUE_DIVIDEND", "G_HIGH_OCF_YIELD", "J_NET_CASH_FORTRESS_COMPOUNDER"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    w_md = render_weekly_gha_summary(snap_path)
    assert "评估 `5455` 支 → 命中 **627** 支" in w_md
    assert "3轨+强共振 **32** 支" in w_md
    assert "全市场门禁：" in w_md
    assert "`PASS`: 2343" in w_md
    assert "命中池门禁：" in w_md

    # 2. Same-day SQLite deduplication keeps richer record (price + mv_yi) and displays mv_yi
    db_path = tmp_path / "dedup.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE events (
                event_key TEXT PRIMARY KEY,
                instrument_id TEXT NOT NULL,
                source TEXT NOT NULL,
                announcement_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                report_period TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                published_at TEXT NOT NULL,
                ingested_at TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )
        sparse = {
            "event_key": "ek_sparse",
            "symbol": "688815.SH",
            "name": "羲禾科技",
            "event_type": "earnings_preannouncement",
            "report_period": "2026-12-31",
            "ann_date": "2026-12-25",
            "tier": "TIER3_MARKET",
            "headline": "预增",
            "metrics": {"forecast_type": "预增", "net_profit_yoy_pct": 300.0},
            "price_context": {},
        }
        rich = {
            **sparse,
            "event_key": "ek_rich",
            "price_context": {"price": 263.5, "mv_yi": 185.4, "pe_ttm": 72.5, "pb": 23.58},
        }
        conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("ek_sparse", "CN:688815.SH", "tushare:forecast", "a1", "earnings_forecast", "2026-12-31", 1, "2026-12-25", "2026-12-25", "discovered", json.dumps(sparse, ensure_ascii=False)),
        )
        conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("ek_rich", "CN:688815.SH", "tushare:forecast", "a1", "earnings_forecast", "2026-12-31", 1, "2026-12-25", "2026-12-25", "discovered", json.dumps(rich, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()

    flash_json = tmp_path / "flash.json"
    flash_json.write_text(
        json.dumps({"as_of": "2026-12-25", "stage": "fast", "new_events": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    e_md = render_earnings_gha_summary(flash_json, event_store_db=db_path)
    assert "今日累计已捕获全部披露（共 1 条，含此前窗口）" in e_md
    assert "263.50" in e_md
    assert "| 185 |" in e_md
    assert e_md.count("`688815.SH`") == 1


