"""CLI subcommands for the unified subjective deep research workbench (`evr research`)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from equity_valuation_risk.deep_research.bridge import (
    ledger_to_fqe_facts,
    run_research_workbench,
)
from equity_valuation_risk.deep_research.case import init_case
from equity_valuation_risk.deep_research.cpe import scaffold_cpe, seed_cpe_from_ledgers
from equity_valuation_risk.deep_research.fqe import run_fqe
from equity_valuation_risk.deep_research.qa import run_qa
from equity_valuation_risk.common.numerics import atomic_write_json


def _load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _print_help() -> None:
    print(
        """Usage:
  evr research <subcommand> [args...]

Unified Subjective Research Workbench Commands:
  deep             One-click deep research: fetch ledger + run full audit + one-page summary + IC memo + checklist
  init             Initialize a standardized research case workspace
  run              Unified entry point: orchestrate EVR core, FQE, CPE seed/scaffold, and QA
  fqe              Run Financial Quality Engine independently (--input facts.json or --ledger ledger.json)
  cpe-init         Scaffold Competitive Positioning Engine four-file templates
  cpe-seed         Seed quantitative peer-comparison claims from EVR ledgers
  qa               Run Deep Research QA (FQE + CPE + EVR cross-engine consistency)
  memo             Render unified subjective IC Memo Markdown from case artifacts
  fqe-deep         Run v3.1 quarterly drift + automated QoE bridge + market forensics + kill-switch
  red-team         Scaffold or adjudicate an isolated Red-Team short-seller memo
  funnel           Run v3.1 three-track alpha funnel (+ optional portfolio decorrelation overlay)
  thesis-review    Review a case's Thesis Ledger against new quarterly actual observations
  refresh-prices   Batch price_refresh across research cases locking prior snapshot WACC
  benchmark-global Run the 60-case CN/HK/US global PIT forensics benchmark and CI gates

Examples:
  evr research deep 600519.SH --case research_cases/600519
  evr research init 600519 --name 贵州茅台 --as-of 2026-04-12
  evr research run --ledger ledger.json --case research_cases/case_20260412_600519
  evr research fqe --input sample_financial_facts.json --case research_cases/case_20260412_600519
  evr research cpe-init --case research_cases/case_20260412_600519 --ticker 600519
  evr research cpe-seed --case research_cases/case_20260412_600519 --ledger subject.json --peers peer1.json peer2.json
  evr research qa --case research_cases/case_20260412_600519
  evr research memo --case research_cases/case_20260412_600519
"""
    )


def _cmd_init(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research init")
    ap.add_argument("ticker", help="Target stock ticker (e.g. 600519 or 300750.SZ).")
    ap.add_argument("--name", default="", help="Optional company name.")
    ap.add_argument("--as-of", default=None, help="As-of date (YYYY-MM-DD).")
    ap.add_argument("--base-dir", default=None, help="Base directory for research cases.")
    ap.add_argument("--case", default=None, help="Explicit case directory path.")
    ap.add_argument("--with-cpe", action="store_true", help="Also scaffold CPE four-file templates.")
    ns = ap.parse_args(args)

    case = init_case(
        ns.ticker,
        company_name=ns.name,
        as_of_date=ns.as_of,
        base_dir=ns.base_dir,
        case_dir=ns.case,
    )
    if ns.with_cpe:
        scaffold_cpe(
            case.root,
            ticker=ns.ticker,
            company_name=ns.name,
            as_of_date=ns.as_of,
        )
    print(json.dumps({"case_dir": str(case.root), "manifest": str(case.manifest_path)}, ensure_ascii=False, indent=2))
    return 0


def _cmd_run(args: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="evr research run",
        description="Unified research workbench entry point (orchestrates selected modules).",
    )
    ap.add_argument("--ticker", default=None, help="Target ticker (inferred from ledger/input if omitted).")
    ap.add_argument("--name", default="", help="Optional company name.")
    ap.add_argument("--as-of", default=None, help="As-of / PIT decision date (YYYY-MM-DD).")
    ap.add_argument("--case", default=None, help="Explicit case directory path.")
    ap.add_argument("--base-dir", default=None, help="Base directory for research cases.")
    ap.add_argument("--ledger", default=None, help="Path to EVR CanonicalFinancialLedger JSON.")
    ap.add_argument("--facts", default=None, help="Optional path to EVR qualitative_facts JSON.")
    ap.add_argument("--fqe-input", default=None, help="Optional path to FQE financial_facts JSON.")
    ap.add_argument("--fqe-rules", default=None, help="Optional path to custom FQE rules JSON.")
    ap.add_argument("--peers", nargs="*", default=None, help="Optional peer ledger JSON paths for CPE seeding.")
    ap.add_argument("--no-evr", action="store_true", help="Skip EVR 3-stage core pipeline.")
    ap.add_argument("--no-risk-monitor", action="store_true", help="Skip Risk Monitor rule evaluation.")
    ap.add_argument("--risk-features", default=None, help="Optional JSON path of extra Risk Monitor features.")
    ap.add_argument("--no-forensics", action="store_true", help="Skip Fundamental Forensics v2.0.")
    ap.add_argument("--forensics-preset", choices=["standard", "strict_smallcap"], default="standard", help="Forensics gate preset.")
    ap.add_argument("--no-fqe", action="store_true", help="Skip FQE engine.")
    ap.add_argument("--no-qa", action="store_true", help="Skip Deep Research QA.")
    ap.add_argument("--with-cpe", action="store_true", help="Scaffold CPE four-file templates.")
    ap.add_argument("--skip-cpe-qa", action="store_true", help="Skip CPE checks during QA.")
    ap.add_argument("--memo", action="store_true", help="Also render integrated/ic_memo.md.")
    ns = ap.parse_args(args)

    ledger_data = _load_json(ns.ledger) if ns.ledger else None
    facts_data = _load_json(ns.facts) if ns.facts else None
    risk_features_data = _load_json(ns.risk_features) if ns.risk_features else None
    peer_ledgers = [_load_json(p) for p in ns.peers] if ns.peers else None

    summary = run_research_workbench(
        ticker=ns.ticker,
        company_name=ns.name,
        as_of_date=ns.as_of,
        case_dir=ns.case,
        base_dir=ns.base_dir,
        ledger=ledger_data,
        qualitative_facts=facts_data,
        fqe_input_path=ns.fqe_input,
        fqe_rules_path=ns.fqe_rules,
        peer_ledgers=peer_ledgers,
        run_evr_core=not ns.no_evr,
        run_risk_monitor=not ns.no_risk_monitor,
        risk_monitor_features=risk_features_data,
        run_forensics=not ns.no_forensics,
        forensics_preset=ns.forensics_preset,
        run_fqe_engine=not ns.no_fqe,
        init_cpe_scaffold=ns.with_cpe,
        run_qa_audit=not ns.no_qa,
        skip_cpe_in_qa=ns.skip_cpe_qa,
        render_memo=ns.memo,
    )
    compact = {
        "case_dir": summary["case_dir"],
        "subject": summary["subject"],
        "executed_modules": list(summary["modules"].keys()),
        "qa_verdict": (summary["modules"].get("qa") or {}).get("qa_verdict"),
    }
    print(json.dumps(compact, ensure_ascii=False, indent=2))
    if compact["qa_verdict"] == "Fail":
        return 2
    return 0


def _cmd_fqe(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research fqe")
    ap.add_argument("--input", default=None, help="Path to FQE financial_facts JSON.")
    ap.add_argument("--ledger", default=None, help="Path to EVR CanonicalFinancialLedger JSON (auto-converted).")
    ap.add_argument("--as-of", default=None, help="Optional PIT as-of date when converting from --ledger.")
    ap.add_argument("--rules", default=None, help="Optional path to FQE rules JSON.")
    ap.add_argument("--case", default=None, help="Case directory path.")
    ap.add_argument("--outdir", default=None, help="Legacy output directory (ignored if --case is set).")
    ns = ap.parse_args(args)

    if not ns.input and not ns.ledger:
        ap.error("Either --input or --ledger must be provided.")
    if ns.ledger:
        payload = ledger_to_fqe_facts(_load_json(ns.ledger), decision_at=ns.as_of)
        res = run_fqe(payload=payload, case_dir=ns.case, outdir=ns.outdir, rules_path=ns.rules)
    else:
        res = run_fqe(input_path=ns.input, case_dir=ns.case, outdir=ns.outdir, rules_path=ns.rules)
    verdict = res["verdict"]
    print(
        json.dumps(
            {
                "company": verdict.get("company"),
                "as_of_date": verdict.get("as_of_date"),
                "grade": verdict["verdict"].get("grade"),
                "overall": verdict["scores"].get("overall"),
                "red_flags": len(verdict.get("red_flags") or []),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_cpe_init(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research cpe-init")
    ap.add_argument("--case", required=True, help="Case directory path.")
    ap.add_argument("--ticker", required=True, help="Target ticker.")
    ap.add_argument("--name", default="", help="Optional company name.")
    ap.add_argument("--as-of", default=None, help="As-of date (YYYY-MM-DD).")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite existing CPE files.")
    ns = ap.parse_args(args)

    paths = scaffold_cpe(
        ns.case,
        ticker=ns.ticker,
        company_name=ns.name,
        as_of_date=ns.as_of,
        overwrite=ns.overwrite,
    )
    print(json.dumps({k: str(v) for k, v in paths.items()}, ensure_ascii=False, indent=2))
    return 0


def _cmd_cpe_seed(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research cpe-seed")
    ap.add_argument("--case", required=True, help="Case directory path.")
    ap.add_argument("--ledger", required=True, help="Path to subject CanonicalFinancialLedger JSON.")
    ap.add_argument("--peers", nargs="+", required=True, help="Paths to peer CanonicalFinancialLedger JSON files.")
    ap.add_argument("--as-of", default=None, help="Optional as-of date.")
    ns = ap.parse_args(args)

    res = seed_cpe_from_ledgers(
        ns.case,
        _load_json(ns.ledger),
        [_load_json(p) for p in ns.peers],
        as_of_date=ns.as_of,
    )
    print(
        json.dumps(
            {
                "claims_path": res["claims_path"],
                "seeded_claim_count": len(res["seeded_claims"]),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_qa(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research qa")
    ap.add_argument("--case", required=True, help="Case directory path.")
    ap.add_argument("--out", default=None, help="Optional output path for qa_report.json.")
    ap.add_argument("--evr-verdict", default=None, help="Optional path to EVR FundamentalVerdict JSON.")
    ap.add_argument("--skip-cpe", action="store_true", help="Skip CPE checks.")
    ns = ap.parse_args(args)

    report = run_qa(
        ns.case,
        out_path=ns.out,
        skip_cpe=ns.skip_cpe,
        evr_verdict_path=ns.evr_verdict,
        write_report=True,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["qa_verdict"] in ("Pass", "Pass with Issues") else 2



def _cmd_memo(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research memo")
    ap.add_argument("--case", required=True, help="Case directory path.")
    ap.add_argument(
        "--out",
        default=None,
        help="Optional output Markdown path. Default: <case>/integrated/ic_memo.md",
    )
    ap.add_argument("--stdout", action="store_true", help="Print rendered Markdown to stdout.")
    ns = ap.parse_args(args)

    from equity_valuation_risk.deep_research.case import (
        ResearchCase,
        record_module_status,
    )
    from equity_valuation_risk.presentation.research_memo import render_case_memo

    dest = Path(ns.out) if ns.out else ResearchCase(Path(ns.case)).ic_memo_path
    memo_text = render_case_memo(ns.case, out_path=dest, write_file=True)
    record_module_status(
        ns.case,
        "memo",
        status="completed",
        artifacts={"ic_memo": str(dest)},
        summary={"char_count": len(memo_text)},
    )
    if ns.stdout:
        print(memo_text, end="")
    else:
        print(json.dumps({"ic_memo": str(dest), "char_count": len(memo_text)}, ensure_ascii=False, indent=2))
    return 0




def _cmd_fqe_deep(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research fqe-deep")
    ap.add_argument("--ledger", required=True, help="Path to CanonicalFinancialLedger JSON.")
    ap.add_argument("--as-of", default=None, help="Optional PIT decision date (YYYY-MM-DD).")
    ap.add_argument("--case", default=None, help="Optional case directory to persist outputs.")
    ns = ap.parse_args(args)

    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger
    from equity_valuation_risk.deep_research.case import ResearchCase
    from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
    from equity_valuation_risk.deep_research.market_forensics import (
        evaluate_market_and_offbs_forensics,
    )
    from equity_valuation_risk.deep_research.qoe_bridge import (
        build_automated_qoe_bridge,
    )
    from equity_valuation_risk.deep_research.quarterly_drift import (
        evaluate_quarterly_drift,
    )

    ledger = CanonicalFinancialLedger.from_dict(_load_json(ns.ledger))
    qd = evaluate_quarterly_drift(ledger, decision_at=ns.as_of)
    qoe_obj = build_automated_qoe_bridge(ledger, decision_at=ns.as_of)
    qoe = qoe_obj.to_dict() if hasattr(qoe_obj, "to_dict") else dict(qoe_obj.__dict__)
    mf = evaluate_market_and_offbs_forensics(ledger, qoe_result=qoe, decision_at=ns.as_of)
    ks = aggregate_kill_switch(quarterly_drift=qd, market_forensics=mf)

    if ns.case:
        case = ResearchCase(Path(ns.case))
        case.ensure_base_dirs()
        atomic_write_json(case.fq_quarterly_drift_path, qd)
        atomic_write_json(case.fq_qoe_bridge_path, qoe)
        atomic_write_json(case.fq_market_forensics_path, mf)
        atomic_write_json(case.kill_switch_path, ks)

    out = {
        "symbol": ledger.symbol,
        "kill_switch_action": ks.get("action"),
        "quarterly_drift_status": qd.get("status"),
        "market_forensics_action": mf.get("action"),
        "owner_earnings": qoe.get("true_owner_earnings") if "true_owner_earnings" in qoe else qoe.get("owner_earnings"),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


def _cmd_red_team(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research red-team")
    ap.add_argument("--case", required=True, help="Case directory path.")
    ap.add_argument("--ticker", default="UNKNOWN", help="Target ticker (when scaffolding).")
    ap.add_argument("--name", default="", help="Optional company name.")
    ap.add_argument("--as-of", default=None, help="As-of date (YYYY-MM-DD).")
    ap.add_argument("--adjudicate", action="store_true", help="Adjudicate existing red_team/memo.json.")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite existing scaffold.")
    ns = ap.parse_args(args)

    from equity_valuation_risk.deep_research.case import ResearchCase
    from equity_valuation_risk.deep_research.red_team import (
        adjudicate_red_team,
        scaffold_red_team_memo,
    )

    case = ResearchCase(Path(ns.case))
    if ns.adjudicate:
        if not case.red_team_memo_path.exists():
            print(f"Red-team memo not found: {case.red_team_memo_path}", file=sys.stderr)
            return 2
        res = adjudicate_red_team(_load_json(case.red_team_memo_path))
        print(json.dumps(res, ensure_ascii=False, indent=2, allow_nan=False))
        return 0 if (res.get("gate_passed") or res.get("can_award_buy")) else 2

    path = scaffold_red_team_memo(
        case.root,
        ticker=ns.ticker,
        company_name=ns.name,
        as_of_date=ns.as_of,
        overwrite=ns.overwrite,
    )
    print(json.dumps({"memo_path": str(path)}, ensure_ascii=False, indent=2))
    return 0


def _cmd_funnel(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research funnel")
    ap.add_argument("--input", required=True, help="JSON list of FunnelCandidateInput dicts.")
    ap.add_argument("--overlay", action="store_true", help="Apply portfolio decorrelation overlay.")
    ap.add_argument("--target-n", type=int, default=20, help="Target portfolio size when --overlay is set.")
    ns = ap.parse_args(args)

    from equity_valuation_risk.deep_research.multi_track_funnel import (
        FunnelCandidateInput,
        run_multi_track_funnel,
    )
    from equity_valuation_risk.deep_research.portfolio_overlay import (
        construct_decorrelated_portfolio,
    )

    raw_items = _load_json(ns.input)
    cands = [FunnelCandidateInput(**item) for item in raw_items]
    funnel_res = run_multi_track_funnel(cands)
    if ns.overlay:
        selected_pool = funnel_res.get("selected") or []
        overlay_res = construct_decorrelated_portfolio(selected_pool, target_n=ns.target_n)
        funnel_res["portfolio_overlay"] = overlay_res
    print(json.dumps(funnel_res, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


def _cmd_thesis_review(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research thesis-review")
    ap.add_argument("--case", required=True, help="Case directory containing integrated/thesis_ledger.json.")
    ap.add_argument("--actuals", required=True, help="JSON file of IndicatorObservation dicts.")
    ap.add_argument("--as-of", default="", help="Review date (YYYY-MM-DD).")
    ns = ap.parse_args(args)

    from equity_valuation_risk.research.monitoring import (
        IndicatorObservation,
        load_thesis_ledger,
        review_thesis_state,
    )

    record = load_thesis_ledger(ns.case)
    raw_obs = _load_json(ns.actuals)
    obs = [IndicatorObservation(**o) for o in raw_obs]
    review = review_thesis_state(record, obs, as_of_date=ns.as_of)
    print(json.dumps(review, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


def _cmd_benchmark_global(args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="evr research benchmark-global")
    ap.add_argument("--corpus", default=None, help="Optional path to global_blowup_corpus.json.")
    ap.add_argument("--strict", action="store_true", help="Exit non-zero if any CI gate fails.")
    ns = ap.parse_args(args)

    from benchmarks.global_evaluator import (
        assert_global_ci_thresholds,
        evaluate_global_corpus,
    )

    summary = evaluate_global_corpus(Path(ns.corpus) if ns.corpus else None)
    compact = {k: v for k, v in summary.items() if k != "per_case_results"}
    print(json.dumps(compact, ensure_ascii=False, indent=2, allow_nan=False))
    if ns.strict:
        try:
            assert_global_ci_thresholds(summary)
        except AssertionError as exc:
            print(f"CI gate failed: {exc}", file=sys.stderr)
            return 2
    return 0


def _build_manual_checklist_markdown(
    symbol: str,
    name: str,
    as_of: str,
    summary: dict[str, Any],
    snapshot: dict[str, Any] | None,
) -> str:
    """Synthesize concrete human-only subjective research questions from automated audit findings."""
    modules = summary.get("modules") or {}
    fqe_mod = modules.get("fqe") or {}
    evr_mod = modules.get("evr_core") or {}
    red_flags = list(fqe_mod.get("red_flags") or [])
    gaps = list((snapshot or {}).get("gaps") or [])

    questions: list[str] = [
        f"竞争壁垒与定价权：{name}（`{symbol}`）的核心护城河是品牌、成本、规模还是转换成本？未来 3 年最可能被哪类对手削弱？",
        "需求真实性与行业周期：过去 2 季收入变化来自行业总量周期、下游补库/去库，还是公司自身份额提升？",
        "管理层与资本配置：回看过去 5 年重大资本开支、并购和分红回购，管理层是否兑现承诺并增厚每股自由现金流？",
    ]
    if red_flags:
        formatted_rf: list[str] = []
        for rf in red_flags[:5]:
            if isinstance(rf, dict):
                sev = str(rf.get("severity") or "info").upper()
                title = str(rf.get("title") or rf.get("id") or rf.get("rule_id") or "异常提示").strip()
                desc = str(rf.get("description") or "").strip()
                rid = str(rf.get("rule_id") or "").strip()
                tag = f" (`{rid}`)" if rid else ""
                formatted_rf.append(f"**[{sev}] {title}**{tag}" + (f"：{desc}" if desc else ""))
            else:
                formatted_rf.append(f"`{rf}`")
        rf_block = "\n  - " + "\n  - ".join(formatted_rf)
        questions.insert(
            0,
            f"财务取证红旗核查：请打开最近一份年报/季报附注逐项核实以下异常成因：{rf_block}",
        )
    if gaps:
        gap_names = "、".join(str(g.get("missing_field") or "") for g in gaps[:5] if g.get("missing_field"))
        if gap_names:
            questions.append(f"缺失字段补齐：自动抓取缺少 `{gap_names}`，请在巨潮原文中确认数值后再锁定估值。")
    verdict_action = str(evr_mod.get("augmented_gate_action") or evr_mod.get("quant_only_gate_action") or "")
    if verdict_action in {"WATCH", "REDUCE", "VETO"}:
        questions.insert(0, f"门禁预警复核：当前综合门禁为 `{verdict_action}`，在投入深研或建仓前必须确认是否触及基本面硬伤。")

    lines = [
        f"# 人工主观核查清单：{symbol} {name}".strip(),
        "",
        f"- **信息截止**：`{as_of}`",
        "- **使用方式**：机器负责排雷、还原与算账；以下问题需要你结合年报原文、行业常识与商业理解亲自判断。",
        "",
    ]
    for idx, q in enumerate(questions[:6], start=1):
        lines.append(f"- [ ] **{idx}.** {q}")
    lines.extend(
        [
            "",
            "## 证伪条件记录",
            f"- 建档命令：`evr thesis init --case <本目录> --symbol {symbol} --claim \"一句话核心逻辑\" --indicator \"gross_margin>=0.30\"`",
        ]
    )
    return "\n".join(lines) + "\n"


def _dossier_to_investigations(dossier: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(dossier, dict):
        return []
    out: list[dict[str, Any]] = []
    for idx, trig in enumerate(dossier.get("quantitative_triggers") or (), start=1):
        if not isinstance(trig, dict):
            continue
        code = str(trig.get("trigger_code") or f"TRIG_{idx}")
        sev = str(trig.get("severity") or "MEDIUM").upper()
        summary = str(trig.get("summary") or code)
        out.append(
            {
                "id": code,
                "title": f"{code}: {summary}",
                "question": summary,
                "priority": sev,
                "status": "open",
                "owner": "researcher",
                "due_at": "",
            }
        )
    return out


def _cmd_deep(args: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="evr research deep",
        description="One-click subjective deep research (QData/Tushare/EastMoney or offline --ledger).",
    )
    ap.add_argument("symbol", help="A-share symbol (e.g. 600519.SH or 300760.SZ).")
    ap.add_argument("--as-of", default=None, help="As-of / PIT date (YYYY-MM-DD).")
    ap.add_argument("--case", default=None, help="Explicit case directory path.")
    ap.add_argument("--base-dir", default=None, help="Base directory for research cases.")
    ap.add_argument("--ledger", default=None, help="Optional offline CanonicalFinancialLedger JSON path.")
    ap.add_argument("--facts", default=None, help="Optional qualitative_facts.json override path.")
    ap.add_argument("--assumptions", default=None, help="Optional assumptions.json override path.")
    ap.add_argument(
        "--provider",
        choices=["auto", "qdata", "tushare", "eastmoney", "composite"],
        default="auto",
        help="Data provider selection when --ledger is omitted.",
    )
    ap.add_argument("--qdata-dir", default=None, help="Optional qdata snapshot directory path.")
    ap.add_argument("--state-dir", default=None, help="Optional shared ResearchEventStore root directory.")
    ap.add_argument("--lookback-years", type=int, default=5, help="Historical statement years to fetch.")
    ap.add_argument("--no-risk-monitor", action="store_true", help="Skip Risk Monitor evaluation.")
    ap.add_argument("--with-cpe", action="store_true", help="Also scaffold CPE four-file templates.")
    ns = ap.parse_args(args)

    import datetime as dt

    from equity_valuation_risk.deep_research.bridge import run_research_workbench
    from equity_valuation_risk.deep_research.case import resolve_case_dir
    from equity_valuation_risk.providers.factory import build_ledger_provider
    from equity_valuation_risk.research.case_inputs import (
        evaluate_case_assumptions,
        load_case_assumptions,
        load_case_qualitative_facts,
    )
    from equity_valuation_risk.research.event_store import ResearchEventStore
    from equity_valuation_risk.research.monitoring import (
        evaluate_thesis_against_ledger,
        load_thesis_ledger,
        save_thesis_ledger,
    )
    from equity_valuation_risk.research.review import render_one_page_summary_zh
    from equity_valuation_risk.research.snapshot import (
        ResearchRequest,
        build_research_snapshot,
        compute_restatement_diff,
    )

    eff_as_of = (ns.as_of or dt.date.today().isoformat())[:10]
    provider_used = "offline_ledger"
    if ns.ledger:
        ledger_data = _load_json(ns.ledger)
    else:
        prov, provider_used = build_ledger_provider(
            ns.provider,
            qdata_snapshot_dir=ns.qdata_dir,
        )
        ledger_data = prov.fetch_ledger(ns.symbol, as_of=eff_as_of, lookback_years=ns.lookback_years)

    sym = str(ledger_data.get("symbol") or ns.symbol).strip().upper()
    name = str(ledger_data.get("name") or sym)
    instrument_id = str(ledger_data.get("instrument_id") or f"CN:{sym}")

    target_case_dir = resolve_case_dir(
        sym,
        as_of_date=eff_as_of,
        base_dir=ns.base_dir,
        case_dir=ns.case,
    )
    qualitative_facts = load_case_qualitative_facts(target_case_dir, override_path=ns.facts)
    assumptions_doc = load_case_assumptions(target_case_dir, override_path=ns.assumptions)

    summary = run_research_workbench(
        ticker=sym,
        company_name=name,
        as_of_date=eff_as_of,
        case_dir=target_case_dir,
        base_dir=ns.base_dir,
        ledger=ledger_data,
        qualitative_facts=qualitative_facts,
        run_evr_core=True,
        run_risk_monitor=not ns.no_risk_monitor,
        risk_rule_profile="fundamental",
        run_forensics=True,
        run_fqe_engine=True,
        init_cpe_scaffold=ns.with_cpe,
        run_qa_audit=True,
        skip_cpe_in_qa=not ns.with_cpe,
        render_memo=True,
    )
    case_root = Path(summary["case_dir"])
    integrated_dir = case_root / "integrated"
    integrated_dir.mkdir(parents=True, exist_ok=True)
    # Persist fetched ledger in case root for repeatable `evr thesis review` / `evr research refresh-prices`
    atomic_write_json(case_root / "ledger.json", ledger_data)

    store_root = Path(ns.state_dir) if ns.state_dir else (case_root / "archive")
    store = ResearchEventStore(store_root)
    prev_row = store.get_latest_official_snapshot_row(instrument_id)
    prev_snap = store.load_snapshot_payload(prev_row["snapshot_id"]) if prev_row else None

    forecast_bundle: dict[str, Any] | None = None
    valuation_attribution: dict[str, Any] | None = None
    stress_test_results: list[dict[str, Any]] | None = None
    forecast_comparisons: list[Any] = []
    assumptions_version = "v1"
    if assumptions_doc is not None:
        eval_res = evaluate_case_assumptions(
            assumptions_doc,
            ledger_data,
            decision_at=eff_as_of,
            previous_snapshot=prev_snap,
        )
        assumptions_version = str(eval_res["assumptions_version"])
        forecast_bundle = eval_res["forecast_bundle"]
        valuation_attribution = eval_res["valuation_attribution"]
        stress_test_results = eval_res["stress_test_results"]
        forecast_comparisons = list(eval_res["forecast_comparisons"])

    thesis_evaluations: list[dict[str, Any]] | None = None
    thesis_state: str | None = None
    thesis_path = integrated_dir / "thesis_ledger.json"
    if thesis_path.is_file():
        try:
            thesis_rec = load_thesis_ledger(case_root)
            evr_mod = (summary.get("modules") or {}).get("evr_core") or {}
            ks_action = str(
                ((evr_mod.get("verdict") or {}).get("augmented_gate") or {}).get("action") or "PASS"
            )
            t_rev = evaluate_thesis_against_ledger(
                thesis_rec,
                ledger_data,
                as_of_date=eff_as_of,
                kill_switch_action=ks_action,
            )
            thesis_state = str(t_rev["new_state"])
            thesis_evaluations = list(t_rev["indicator_results"])
            save_thesis_ledger(case_root, t_rev["updated_record"])
        except Exception as exc:
            print(f"[warn] thesis evaluation skipped: {exc}", file=sys.stderr)

    dossier = ((summary.get("modules") or {}).get("evr_core") or {}).get("dossier")
    investigations = _dossier_to_investigations(dossier)

    snap_dict: dict[str, Any] | None = None
    snapshot_id: str | None = None
    prev_snapshot_id: str | None = prev_row["snapshot_id"] if prev_row else None
    one_page_path = integrated_dir / "one_page_summary.md"
    try:
        req = ResearchRequest(
            instrument_id=instrument_id,
            decision_at=eff_as_of,
            mode="full",
            assumptions_version=assumptions_version,
            previous_snapshot_id=prev_snapshot_id,
        )
        restatement = compute_restatement_diff(
            ledger_data,
            prev_snap,
            current_verdict=((summary.get("modules") or {}).get("evr_core") or {}).get("verdict"),
        )
        snap = build_research_snapshot(
            req,
            ledger_data,
            qualitative_facts=qualitative_facts,
            previous_snapshot=prev_snap,
            status="official",
            investigations=investigations,
            forecast_bundle=forecast_bundle,
            valuation_attribution=valuation_attribution,
            stress_test_results=stress_test_results,
            thesis_evaluations=thesis_evaluations,
            restatement_diff=restatement,
        )
        latest_rp = str(
            (snap.verdict.get("data_lineage") or {}).get("latest_report_period") or eff_as_of
        )
        store.register_snapshot(snap, report_period=latest_rp, promote_official=True)
        snapshot_id = snap.snapshot_id
        snap_dict = snap.to_research_dict()
        one_page_md = render_one_page_summary_zh(
            snap,
            forecast_comparisons=forecast_comparisons,
        )
    except Exception as exc:
        one_page_md = (
            f"# 研究一页摘要：{sym} {name}\n\n"
            f"- **信息截止**：{eff_as_of} ｜ **数据源**：`{provider_used}`\n"
            f"- **说明**：自动快照构建异常（`{exc}`），请参考同目录 `ic_memo.md` 与 `qa_report.json`。\n"
        )
    one_page_path.write_text(one_page_md, encoding="utf-8")

    checklist_path = integrated_dir / "manual_checklist.md"
    checklist_md = _build_manual_checklist_markdown(sym, name, eff_as_of, summary, snap_dict)
    checklist_path.write_text(checklist_md, encoding="utf-8")

    compact = {
        "case_dir": str(case_root),
        "symbol": sym,
        "name": name,
        "provider": provider_used,
        "as_of": eff_as_of,
        "snapshot_id": snapshot_id,
        "previous_snapshot_id": prev_snapshot_id,
        "has_qualitative_facts": qualitative_facts is not None,
        "has_assumptions": assumptions_doc is not None,
        "has_valuation_attribution": valuation_attribution is not None,
        "thesis_state": thesis_state,
        "qa_verdict": (summary["modules"].get("qa") or {}).get("qa_verdict"),
        "artifacts": {
            "ledger": str(case_root / "ledger.json"),
            "archive_root": str(store_root),
            "one_page_summary": str(one_page_path),
            "ic_memo": str(integrated_dir / "ic_memo.md"),
            "manual_checklist": str(checklist_path),
        },
    }
    print(json.dumps(compact, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


def _cmd_refresh_prices(args: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="evr research refresh-prices",
        description="Refresh market prices across research cases in locked-WACC price_refresh mode.",
    )
    ap.add_argument("--case", action="append", default=[], help="Explicit case directory (repeatable).")
    ap.add_argument("--cases-dir", action="append", default=[], help="Directory containing case folders (repeatable).")
    ap.add_argument("--as-of", default=None, help="Price refresh date (YYYY-MM-DD).")
    ap.add_argument("--prices-json", default=None, help="Optional JSON mapping symbol -> latest price.")
    ap.add_argument("--state-dir", default=None, help="Optional shared ResearchEventStore root directory.")
    ap.add_argument(
        "--provider",
        choices=["none", "auto", "qdata", "tushare", "eastmoney", "composite"],
        default="none",
        help="Optional live provider when --prices-json does not supply a symbol's price.",
    )
    ap.add_argument("--qdata-dir", default=None, help="Optional qdata snapshot directory path.")
    ap.add_argument("--out", default=None, help="Optional output path for Markdown summary.")
    ap.add_argument("--json", dest="as_json", action="store_true", help="Print JSON summary to stdout.")
    ns = ap.parse_args(args)

    from equity_valuation_risk.research.price_refresh import refresh_case_prices

    targets = list(ns.case or []) + list(ns.cases_dir or [])
    if not targets:
        targets = ["research_cases"]
    price_overrides = _load_json(ns.prices_json) if ns.prices_json else None
    provider_obj: Any = None
    if ns.provider != "none":
        from equity_valuation_risk.providers.factory import build_ledger_provider

        provider_obj, _ = build_ledger_provider(
            ns.provider,
            qdata_snapshot_dir=ns.qdata_dir,
        )
    res = refresh_case_prices(
        targets,
        as_of=ns.as_of,
        state_dir=ns.state_dir,
        price_overrides=price_overrides,
        provider=provider_obj,
        update_summary=True,
    )
    if ns.out:
        dest = Path(ns.out)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(res["markdown"], encoding="utf-8")
    if ns.as_json:
        compact = {k: v for k, v in res.items() if k != "markdown"}
        print(json.dumps(compact, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(res["markdown"], end="")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        _print_help()
        return 0
    sub, rest = args[0], args[1:]
    dispatch = {
        "deep": _cmd_deep,
        "init": _cmd_init,
        "run": _cmd_run,
        "fqe": _cmd_fqe,
        "cpe-init": _cmd_cpe_init,
        "cpe-seed": _cmd_cpe_seed,
        "qa": _cmd_qa,
        "memo": _cmd_memo,
        "fqe-deep": _cmd_fqe_deep,
        "red-team": _cmd_red_team,
        "funnel": _cmd_funnel,
        "thesis-review": _cmd_thesis_review,
        "refresh-prices": _cmd_refresh_prices,
        "benchmark-global": _cmd_benchmark_global,
    }
    handler = dispatch.get(sub)
    if handler is None:
        names = ", ".join(repr(k) for k in dispatch)
        print(
            f"Unknown research subcommand: {sub!r}. Use {names}.",
            file=sys.stderr,
        )
        return 2
    return handler(rest)
