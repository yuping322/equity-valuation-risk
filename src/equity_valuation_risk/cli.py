"""Unified CLI entrypoint for equity-valuation-risk (`evr`).

Unified M2 subcommands:
  evr evaluate --input <ledger.json> [--facts <facts.json>] [--out <verdict.json>] [--markdown <report.md>]
  evr gate --input <ledger.json> [--facts <facts.json>] [--out <gate.json>]
  evr dossier --input <ledger.json> [--out <dossier.json>]
  evr export-fpe --input <verdict_or_list.json> --out <fpe.json>
  evr benchmark [--corpus <manifest.json>] [--out <summary.json>]

Legacy domain subcommands (preserved for backward compatibility):
  evr valuation ...           Valuation engine CLI (fetch / run / batch / diff)
  evr risk <cmd> ...          Risk monitor CLI (scan / event-update / replay / validate-rules / lint-rules)
  evr forensics ...           Fundamental forensics CLI (--input / --symbol / --symbols-file)
"""

from __future__ import annotations

import argparse
import inspect
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from equity_valuation_risk import __version__


def _print_help() -> None:
    print(
        f"""equity-valuation-risk v{__version__}

Usage:
  evr <command> [args...]

Unified Subjective Research Entry Point:
  research    Unified deep research workbench (init / run / fqe / cpe-init / cpe-seed / qa)

Unified Core Commands (independent):
  evaluate    Run full 3-stage deterministic pipeline (Gate -> Normalizer -> Expectations)
  gate        Run Stage 1 Survival & Governance Gate (quant_only vs augmented)
  dossier     Generate agent investigation dossier from a ledger
  export-fpe  Export Factor-Portfolio-Engine (FPE) trading restrictions contract
  benchmark   Run historical benchmark corpus evaluation

Legacy Domain Commands:
  valuation   Intrinsic valuation, comps, scenarios, industry models, and QC
  risk        Event-driven risk monitor (scan / event-update / replay / validate-rules / lint-rules)
  forensics   Endogenous financial forensics, fragility scorecard, and forensics_gate

Examples:
  evr research run --ledger ledger.json --case research_cases/case_20260412_600519
  evr research fqe --input sample_financial_facts.json --case research_cases/case_20260412_600519
  evr evaluate --input ledger.json --facts facts.json --out verdict.json --markdown report.md
  evr gate --input ledger.json --out gate.json
  evr dossier --input ledger.json --out dossier.json
  evr export-fpe --input verdict.json --out fpe.json
  evr benchmark --corpus manifest.json --out summary.json
  evr valuation run --input <sample.json> --outdir ./out
  evr risk scan --watchlist 600519 --as-of-date 2026-04-12 --mode engine_only --offline
  evr forensics --input <sample.json> --output-dir ./ff_out
"""
    )


def _load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_json(payload: Any, out_path: str | Path | None) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    if out_path:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    else:
        print(text, end="")


def _dispatch_evaluate(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="evr evaluate",
        description="Run the 3-stage deterministic fundamental evaluation pipeline.",
    )
    parser.add_argument("--input", required=True, help="Path to CanonicalFinancialLedger JSON file.")
    parser.add_argument("--facts", default=None, help="Optional path to qualitative facts JSON file.")
    parser.add_argument("--decision-at", default=None, help="Optional PIT decision timestamp/date.")
    parser.add_argument("--out", default=None, help="Optional output path for FundamentalVerdict JSON.")
    parser.add_argument(
        "--markdown",
        default=None,
        help="Optional output path for rendered Markdown report.",
    )
    ns = parser.parse_args(args)

    from equity_valuation_risk.core.pipeline import evaluate_ledger

    ledger_data = _load_json(ns.input)
    facts_data = _load_json(ns.facts) if ns.facts else None

    verdict = evaluate_ledger(
        ledger_data,
        qualitative_facts=facts_data,
        decision_at=ns.decision_at,
    )
    _write_json(verdict.to_dict(), ns.out)

    if ns.markdown:
        from equity_valuation_risk.presentation.markdown_report import (
            render_verdict_markdown,
        )

        md_text = render_verdict_markdown(verdict)
        md_dest = Path(ns.markdown)
        md_dest.parent.mkdir(parents=True, exist_ok=True)
        md_dest.write_text(md_text, encoding="utf-8")

    return 0


def _dispatch_gate(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="evr gate",
        description="Run Stage 1 Survival & Governance Gate (dual-track).",
    )
    parser.add_argument("--input", required=True, help="Path to CanonicalFinancialLedger JSON file.")
    parser.add_argument("--facts", default=None, help="Optional path to qualitative facts JSON file.")
    parser.add_argument("--decision-at", default=None, help="Optional PIT decision timestamp/date.")
    parser.add_argument("--out", default=None, help="Optional output path for Gate JSON.")
    ns = parser.parse_args(args)

    from equity_valuation_risk.core.gate.engine import evaluate_gate
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger

    ledger_data = _load_json(ns.input)
    ledger = CanonicalFinancialLedger.from_dict(ledger_data)
    facts_data = _load_json(ns.facts) if ns.facts else None
    eff_decision_at = ns.decision_at or ledger.as_of

    quant_only_gate, augmented_gate = evaluate_gate(
        ledger,
        qualitative_facts=facts_data,
        decision_at=eff_decision_at,
    )
    payload = {
        "instrument_id": ledger.instrument_id,
        "symbol": ledger.symbol,
        "name": ledger.name,
        "as_of": ledger.as_of,
        "decision_at": eff_decision_at,
        "quant_only_gate": quant_only_gate.to_dict(),
        "augmented_gate": augmented_gate.to_dict(),
    }
    _write_json(payload, ns.out)
    return 0


def _dispatch_dossier(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="evr dossier",
        description="Generate an investigation dossier from a financial ledger.",
    )
    parser.add_argument("--input", required=True, help="Path to CanonicalFinancialLedger JSON file.")
    parser.add_argument("--facts", default=None, help="Optional path to qualitative facts JSON file.")
    parser.add_argument("--decision-at", default=None, help="Optional PIT decision timestamp/date.")
    parser.add_argument("--out", default=None, help="Optional output path for dossier JSON.")
    ns = parser.parse_args(args)

    from equity_valuation_risk.agent_bridge.dossier import (
        generate_investigation_dossier,
    )
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger
    from equity_valuation_risk.core.pipeline import evaluate_ledger

    ledger_data = _load_json(ns.input)
    ledger = CanonicalFinancialLedger.from_dict(ledger_data)
    facts_data = _load_json(ns.facts) if ns.facts else None

    verdict = evaluate_ledger(
        ledger,
        qualitative_facts=facts_data,
        decision_at=ns.decision_at,
    )
    dossier = generate_investigation_dossier(ledger, verdict)
    _write_json(dossier, ns.out)
    return 0


def _dispatch_export_fpe(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="evr export-fpe",
        description="Export Factor-Portfolio-Engine (FPE) trading restrictions contract.",
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to a FundamentalVerdict JSON file or a JSON list of verdicts.",
    )
    parser.add_argument("--out", required=True, help="Output path for FPE restrictions JSON.")
    parser.add_argument("--as-of", default=None, help="Optional explicit as_of date override.")
    ns = parser.parse_args(args)

    from equity_valuation_risk.exporters.fpe_restrictions import (
        write_fpe_restrictions_json,
    )

    raw = _load_json(ns.input)
    if isinstance(raw, list):
        verdicts = raw
    elif isinstance(raw, dict):
        if isinstance(raw.get("verdicts"), list):
            verdicts = raw["verdicts"]
        else:
            verdicts = [raw]
    else:
        raise TypeError(f"Expected verdict dict or list of verdicts, got {type(raw).__name__}")

    write_fpe_restrictions_json(verdicts, ns.out, as_of=ns.as_of)
    return 0


def _load_benchmark_runner() -> Any:
    try:
        from benchmarks.evaluator import evaluate_corpus

        return evaluate_corpus
    except ImportError:
        pass
    try:
        from equity_valuation_risk.benchmarks.runner import run_benchmark

        return run_benchmark
    except ImportError:
        pass

    import importlib.util

    candidates = [
        Path(__file__).resolve().parents[2] / "benchmarks" / "evaluator.py",
        Path.cwd() / "benchmarks" / "evaluator.py",
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("_evr_benchmarks_evaluator", path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                spec.loader.exec_module(mod)
                fn = getattr(mod, "evaluate_corpus", None)
                if callable(fn):
                    return fn
    raise ImportError("Could not locate benchmarks/evaluator.py or equity_valuation_risk.benchmarks")


def _dispatch_benchmark(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="evr benchmark",
        description="Run historical benchmark corpus evaluation.",
    )
    parser.add_argument("--corpus", default=None, help="Optional path to benchmark corpus manifest JSON.")
    parser.add_argument("--out", default=None, help="Optional output path for benchmark summary JSON.")
    ns = parser.parse_args(args)

    try:
        runner_fn = _load_benchmark_runner()
    except ImportError as exc:
        print(f"Benchmark module is not available: {exc}", file=sys.stderr)
        return 2

    sig = inspect.signature(runner_fn)
    kwargs: dict[str, Any] = {}
    if ns.corpus is not None:
        for candidate in ("corpus_path", "manifest_path", "corpus"):
            if candidate in sig.parameters:
                kwargs[candidate] = ns.corpus
                break
    if ns.out is not None:
        for candidate in ("output_path", "out_path", "out"):
            if candidate in sig.parameters:
                kwargs[candidate] = ns.out
                break

    result = runner_fn(**kwargs)
    if hasattr(result, "to_dict") and callable(result.to_dict):
        result_payload = result.to_dict()
    else:
        result_payload = result

    # Write summary if the runner did not handle ns.out directly (or if printing to stdout)
    runner_handled_out = any(k in kwargs for k in ("output_path", "out_path", "out"))
    if ns.out is None:
        _write_json(result_payload, None)
    elif not runner_handled_out or not Path(ns.out).exists():
        _write_json(result_payload, ns.out)
    return 0


def _dispatch_risk(args: list[str]) -> int:
    if not args or args[0] in {"-h", "--help"}:
        print(
            "Usage: evr risk {scan|event-update|replay|validate-rules|lint-rules} [args...]\n"
            "  validate-rules   Validate all risk rule JSONs against rules-schema.json\n"
            "  lint-rules       Run semantic, AST, and feature-registry lint on all risk rules\n"
            "  scan / event-update / replay   Run RiskMonitorOrchestrator"
        )
        return 0
    sub = args[0]
    if sub == "validate-rules":
        from equity_valuation_risk.risk_monitor.validation.validate_rules import (
            main as validate_main,
        )

        return int(validate_main())
    if sub == "lint-rules":
        from equity_valuation_risk.risk_monitor.validation.lint_rules import (
            main as lint_main,
        )

        return int(lint_main())
    from equity_valuation_risk.risk_monitor.orchestrator.runner import (
        main as runner_main,
    )

    return int(runner_main(args))


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        _print_help()
        return 0
    if args[0] in {"-V", "--version"}:
        print(f"equity-valuation-risk {__version__}")
        return 0

    domain, rest = args[0], args[1:]
    if domain == "research":
        from equity_valuation_risk.deep_research.cli import main as research_main

        rc = research_main(rest)
        return 0 if rc is None else int(rc)
    if domain == "evaluate":
        return _dispatch_evaluate(rest)
    if domain == "gate":
        return _dispatch_gate(rest)
    if domain == "dossier":
        return _dispatch_dossier(rest)
    if domain == "export-fpe":
        return _dispatch_export_fpe(rest)
    if domain == "benchmark":
        return _dispatch_benchmark(rest)
    if domain == "valuation":
        from equity_valuation_risk.valuation.cli import main as val_main

        rc = val_main(rest)
        return 0 if rc is None else int(rc)
    if domain == "risk":
        return _dispatch_risk(rest)
    if domain == "forensics":
        from equity_valuation_risk.forensics.cli import main as forensics_main

        rc = forensics_main(rest)
        return 0 if rc is None else int(rc)
    if domain == "earnings":
        from equity_valuation_risk.earnings.cli import main as earnings_main

        rc = earnings_main(rest)
        return 0 if rc is None else int(rc)

    print(
        f"Unknown command: {domain!r}. Use 'research', 'evaluate', 'gate', 'dossier', "
        "'export-fpe', 'benchmark', 'valuation', 'risk', 'forensics', or 'earnings'.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
