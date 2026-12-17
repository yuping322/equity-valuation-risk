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


def _load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _print_help() -> None:
    print(
        """Usage:
  evr research <subcommand> [args...]

Unified Subjective Research Workbench Commands:
  init       Initialize a standardized research case workspace
  run        Unified entry point: orchestrate EVR core, FQE, CPE seed/scaffold, and QA
  fqe        Run Financial Quality Engine independently (--input facts.json or --ledger ledger.json)
  cpe-init   Scaffold Competitive Positioning Engine four-file templates
  cpe-seed   Seed quantitative peer-comparison claims from EVR ledgers
  qa         Run Deep Research QA (FQE + CPE + EVR cross-engine consistency)
  memo       Render unified subjective IC Memo Markdown from case artifacts

Examples:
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

    from equity_valuation_risk.deep_research.case import ResearchCase, record_module_status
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


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        _print_help()
        return 0
    sub, rest = args[0], args[1:]
    dispatch = {
        "init": _cmd_init,
        "run": _cmd_run,
        "fqe": _cmd_fqe,
        "cpe-init": _cmd_cpe_init,
        "cpe-seed": _cmd_cpe_seed,
        "qa": _cmd_qa,
        "memo": _cmd_memo,
    }
    handler = dispatch.get(sub)
    if handler is None:
        print(
            f"Unknown research subcommand: {sub!r}. Use 'init', 'run', 'fqe', 'cpe-init', 'cpe-seed', 'qa', or 'memo'.",
            file=sys.stderr,
        )
        return 2
    return handler(rest)
