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

from equity_valuation_risk.common.numerics import shanghai_today_iso
import argparse
import inspect
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from equity_valuation_risk import __version__
from equity_valuation_risk.common.numerics import atomic_write_text, strip_exchange_suffix


def _print_help() -> None:
    print(
        f"""equity-valuation-risk v{__version__}

Usage:
  evr <command> [args...]

Daily & Weekly Subjective Fundamental Workflows:
  doctor      Check data provider configuration and live connectivity (--network)
  screen      Weekly multi-style A-share screener & research pack (screen weekly)
  watch       Earnings time-window two-stage watcher (watch earnings)
  research    Unified deep research workbench (deep / init / run / fqe / cpe-init / cpe-seed / qa / memo / refresh-prices)
  thesis      Subjective investment thesis & hard-falsifier ledger (init / review / decide)
  review      Cross-case periodic review checklist (expired theses, deviations, forecast errors, open reads)
  notify      Send DingTalk/Feishu/WeCom/generic JSON webhook notifications (no-op if unset)

Unified Core Commands (independent):
  evaluate    Run full 3-stage deterministic pipeline (Gate -> Normalizer -> Expectations)
  gate        Run Stage 1 Survival & Governance Gate (quant_only vs augmented)
  dossier     Generate agent investigation dossier from a ledger
  export-fpe  Export Factor-Portfolio-Engine (FPE) trading restrictions contract
  benchmark   Run historical benchmark corpus evaluation

Domain Commands:
  valuation   Intrinsic valuation, comps, scenarios, industry models, and QC
  risk        Event-driven risk monitor (scan / event-update / replay / validate-rules / lint-rules)
  forensics   Endogenous financial forensics, fragility scorecard, and forensics_gate
  earnings    Earnings expectation-gap scorer (score / rank / scan)

Examples:
  evr doctor --network
  evr screen weekly --out-dir reports/weekly --watchlist config/core_watchlist.json
  evr watch earnings --stage fast --state-dir .cache/evr_watch --out-dir reports/earnings
  evr research deep 600519.SH --case research_cases/600519
  evr thesis init --case research_cases/600519 --symbol 600519.SH --claim "高端白酒定价权稳固"
  evr review --cases-dir research_cases
  evr valuation run --input <sample.json> --outdir ./out
  evr risk scan --watchlist 600519 --as-of-date 2026-04-12 --profile fundamental --offline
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
        atomic_write_text(dest, text)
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
        atomic_write_text(md_dest, md_text)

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
    parser.add_argument(
        "--format",
        choices=["evr_v1", "fpe_v2"],
        default="evr_v1",
        help="Output contract format: evr_v1 (fpe_trading_restrictions/1.0, default) or fpe_v2 (trading_restrictions/2.0).",
    )
    parser.add_argument(
        "--known-at",
        default=None,
        help="Optional ISO-8601 known_at timestamp override (used with --format fpe_v2).",
    )
    ns = parser.parse_args(args)

    from equity_valuation_risk.exporters.fpe_restrictions import (
        write_fpe_restrictions_json,
        write_fpe_restrictions_v2_json,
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

    if ns.format == "fpe_v2":
        write_fpe_restrictions_v2_json(verdicts, ns.out, as_of=ns.as_of, known_at=ns.known_at)
    else:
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


def _dispatch_screen(args: list[str]) -> int:
    if not args or args[0] in {"-h", "--help"}:
        print(
            "Usage: evr screen weekly [args...]\n"
            "  weekly   Run 8-track subjective A-share screener (incl. Track K turnaround & price position)"
        )
        return 0
    if args[0] != "weekly":
        print(f"Unknown screen subcommand: {args[0]!r}. Use 'weekly'.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(
        prog="evr screen weekly",
        description="Run weekly 8-track subjective A-share fundamental screener and generate Markdown research pack.",
    )
    parser.add_argument("--as-of", default=None, help="As-of date (YYYY-MM-DD).")
    parser.add_argument("--out-dir", default="reports/weekly", help="Output directory for Markdown/CSV/JSON reports.")
    parser.add_argument("--snapshot-dir", default=None, help="Optional state directory for prior weekly snapshots.")
    parser.add_argument("--cache-dir", default=None, help="Optional cache directory for Tushare snapshot & 5Y history.")
    parser.add_argument("--watchlist", default="config/core_watchlist.json", help="Core watchlist JSON/txt path.")
    parser.add_argument("--input", default=None, help="Optional offline JSON list of SevenTrackCandidateInput dicts.")
    parser.add_argument("--max-new", type=int, default=15, help="Max featured new entrants in weekly report.")
    parser.add_argument("--max-turnaround", type=int, default=5, help="Max Track K turnaround picks.")
    parser.add_argument("--max-per-industry", type=int, default=2, help="Max featured picks per industry (0 disables cap).")
    parser.add_argument("--max-per-macro", type=int, default=0, help="Max featured picks per macro bucket (0 disables cap).")
    parser.add_argument("--include-financial", action="store_true", help="Include banking/insurance/brokerage stocks.")
    parser.add_argument("--no-val-history", action="store_true", help="Skip 5Y valuation percentile sampling.")
    parser.add_argument("--no-daily-52w", action="store_true", help="Skip 52W daily qfq high/low cache refresh.")
    parser.add_argument(
        "--forensics-preset",
        choices=["standard", "strict_smallcap"],
        default="standard",
        help="Forensics gate preset used during automatic EVR gate evaluation.",
    )
    parser.add_argument(
        "--no-evr-gate",
        action="store_true",
        help="Skip automatic financial forensics & risk_monitor gate evaluation (marks evr_gate=NOT_EVALUATED).",
    )
    parser.add_argument(
        "--allow-unevaluated-evr",
        action="store_true",
        help="Allow preliminary screening when EVR gates are NOT_EVALUATED (clearly flagged in report).",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Print JSON summary to stdout.")
    ns = parser.parse_args(args[1:])

    from equity_valuation_risk.deep_research.seven_track_screener import (
        SevenTrackCandidateInput,
        SevenTrackConfig,
    )
    from equity_valuation_risk.deep_research.weekly_screener import run_weekly_screen
    from equity_valuation_risk.providers.market_snapshot import (
        build_ashare_market_snapshot,
    )

    warnings: list[str] = []
    if ns.input:
        raw = _load_json(ns.input)
        items = raw if isinstance(raw, list) else (raw.get("candidates") or [])
        cands = []
        for row in items:
            if not isinstance(row, dict):
                continue
            cleaned = dict(row)
            for tf in ("evr_gate_reasons", "risk_monitor_alerts"):
                if isinstance(cleaned.get(tf), list):
                    cleaned[tf] = tuple(str(x) for x in cleaned[tf])
            cands.append(SevenTrackCandidateInput(**cleaned))
    else:
        cands, meta = build_ashare_market_snapshot(
            as_of=ns.as_of,
            cache_dir=ns.cache_dir or (Path(ns.snapshot_dir or ns.out_dir) / "cache"),
            exclude_financial=not ns.include_financial,
            fetch_val_history=not ns.no_val_history,
            fetch_daily_52w=not ns.no_daily_52w,
            evaluate_evr_gates=not ns.no_evr_gate,
            forensics_preset=ns.forensics_preset,
        )
        warnings.extend(str(w) for w in (meta.get("warnings") or []))

        if not cands:
            print("全市场可评估样本为空，保留上次快照。", *warnings, file=sys.stderr)
            return 1
        ns.as_of = meta["as_of"]

    cfg = SevenTrackConfig.with_turnaround(
        top_n_per_track=20,
        require_evr_pass=not ns.allow_unevaluated_evr,
    )
    res = run_weekly_screen(
        cands,
        out_dir=ns.out_dir,
        snapshot_dir=ns.snapshot_dir or ns.out_dir,
        watchlist=ns.watchlist,
        as_of=ns.as_of,
        config=cfg,
        max_total_new=ns.max_new,
        max_turnaround=ns.max_turnaround,
        max_per_industry=ns.max_per_industry,
        max_per_macro=ns.max_per_macro,
        warnings=warnings,
    )
    if ns.as_json:
        compact = {k: v for k, v in res.items() if k not in {"markdown", "all_matched"}}
        _write_json(compact, None)
    else:
        print(res["markdown"], end="")
    return 0


def _dispatch_watch(args: list[str]) -> int:
    if not args or args[0] in {"-h", "--help"}:
        print(
            "Usage: evr watch earnings [args...]\n"
            "  earnings   Two-stage A-share earnings time-window watcher (fast flash + full 3-statement recompute)"
        )
        return 0
    if args[0] != "earnings":
        print(f"Unknown watch subcommand: {args[0]!r}. Use 'earnings'.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(
        prog="evr watch earnings",
        description="Run two-stage A-share earnings time-window watcher (Tushare Pro primary).",
    )
    parser.add_argument("--stage", choices=["fast", "full", "both"], default="fast")
    parser.add_argument("--as-of", default=None, help="As-of date (YYYY-MM-DD).")
    parser.add_argument("--state-dir", default=".cache/evr_watch", help="SQLite event store directory.")
    parser.add_argument("--out-dir", default="reports/earnings", help="Output directory for Markdown/JSON reports.")
    parser.add_argument("--watchlist", default="config/core_watchlist.json", help="Tier 1 core watchlist path.")
    parser.add_argument("--pool-file", default=None, help="Optional Tier 2 weekly matched snapshot JSON path.")
    parser.add_argument("--case-dir", action="append", default=[], help="Optional research case directory.")
    parser.add_argument("--lookback-days", type=int, default=2, help="Lookback window in calendar days.")
    parser.add_argument("--offline-events", default=None, help="Optional offline JSON file of earnings events.")
    parser.add_argument("--offline-ledgers", default=None, help="Optional directory of offline ledger JSON files.")
    parser.add_argument("--no-eastmoney-fallback", action="store_true", help="Disable EastMoney free fallback.")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Print JSON summary to stdout.")
    ns = parser.parse_args(args[1:])

    from equity_valuation_risk.research.earnings_watcher import run_earnings_watch

    res = run_earnings_watch(
        stage=ns.stage,
        as_of=ns.as_of,
        state_dir=ns.state_dir,
        out_dir=ns.out_dir,
        watchlist_path=ns.watchlist,
        pool_file=ns.pool_file,
        case_dirs=ns.case_dir,
        lookback_days=ns.lookback_days,
        offline_events_path=ns.offline_events,
        offline_ledgers_dir=ns.offline_ledgers,
        use_eastmoney_fallback=not ns.no_eastmoney_fallback,
    )
    if ns.as_json:
        compact = {k: v for k, v in res.items() if k != "markdown"}
        _write_json(compact, None)
    else:
        print(res["markdown"], end="")
    return 0


def _parse_indicator_spec(
    spec: str,
    idx: int,
    *,
    period_basis: str = "FY",
    consecutive: int = 2,
) -> Any:
    import re

    from equity_valuation_risk.research.monitoring import ThesisIndicator

    m = re.match(r"^\s*([a-zA-Z0-9_]+)\s*(<=|>=|==|!=|<|>)\s*(-?\d+(?:\.\d+)?)\s*$", spec)
    if not m:
        raise ValueError(
            f"Invalid --indicator spec {spec!r}. Expected format like 'gross_margin>=0.30' or 'ocf_to_ni>=0.8'."
        )
    metric, op, num_s = m.group(1), m.group(2), m.group(3)
    return ThesisIndicator(
        indicator_id=f"IND_{idx}_{metric}",
        metric=metric,
        period_basis=str(period_basis or "FY").strip().upper(),
        operator=op,
        threshold=float(num_s),
        consecutive_periods_required=max(1, int(consecutive)),
        is_hard_falsifier=True,
    )


def _parse_catalyst_spec(spec: str) -> Any:
    from equity_valuation_risk.research.monitoring import CatalystCheckpoint

    parts = [p.strip() for p in str(spec).split("|")]
    if len(parts) < 3 or not parts[0] or not parts[2]:
        raise ValueError(
            f"Invalid --catalyst spec {spec!r}. Expected format '<id>|<description>|<YYYY-MM-DD>'."
        )
    return CatalystCheckpoint(
        catalyst_id=parts[0],
        description=parts[1],
        expected_by=parts[2],
    )


def _dispatch_thesis(args: list[str]) -> int:
    if not args or args[0] in {"-h", "--help"}:
        print(
            "Usage: evr thesis {init|review|decide} [args...]\n"
            "  init     Create or update <case>/integrated/thesis_ledger.json with falsifiable indicators\n"
            "  review   Evaluate thesis_ledger.json against PIT financial ledger periods\n"
            "  decide   Append an immutable human decision (maintain/revise/falsified/expired) and catalyst update"
        )
        return 0
    sub, rest = args[0], args[1:]
    if sub == "init":
        parser = argparse.ArgumentParser(prog="evr thesis init")
        parser.add_argument("--case", required=True, help="Research case directory path.")
        parser.add_argument("--symbol", required=True, help="Stock symbol (e.g. 600519.SH).")
        parser.add_argument("--claim", required=True, help="Core subjective investment thesis claim.")
        parser.add_argument("--owner", default="researcher", help="Thesis owner.")
        parser.add_argument("--expires", default="2027-12-31", help="Review expiry date (YYYY-MM-DD).")
        parser.add_argument(
            "--indicator",
            action="append",
            default=[],
            help="Falsifiable threshold, e.g. 'gross_margin>=0.30' (repeatable).",
        )
        parser.add_argument(
            "--period-basis",
            choices=["FY", "TTM", "SQ", "H1", "Q1", "Q2", "Q3", "Q4"],
            default="FY",
            help="Reporting period basis for --indicator thresholds (default: FY).",
        )
        parser.add_argument(
            "--consecutive",
            type=int,
            default=2,
            help="Consecutive deviating periods required to trigger forced review (default: 2).",
        )
        parser.add_argument(
            "--catalyst",
            action="append",
            default=[],
            help="Optional catalyst checkpoint '<id>|<description>|<YYYY-MM-DD>' (repeatable).",
        )
        parser.add_argument("--thesis-id", default=None, help="Optional explicit thesis ID.")
        ns = parser.parse_args(rest)

        from equity_valuation_risk.research.monitoring import (
            ThesisRecord,
            save_thesis_ledger,
        )

        sym = str(ns.symbol).strip().upper()
        indicators = tuple(
            _parse_indicator_spec(
                spec,
                i + 1,
                period_basis=ns.period_basis,
                consecutive=ns.consecutive,
            )
            for i, spec in enumerate(ns.indicator)
        )
        catalysts = tuple(_parse_catalyst_spec(spec) for spec in ns.catalyst)
        tid = ns.thesis_id or f"THESIS_{strip_exchange_suffix(sym)}"
        record = ThesisRecord(
            thesis_id=tid,
            instrument_id=f"CN:{sym}",
            claim=ns.claim,
            owner=ns.owner,
            expires_at=ns.expires,
            indicators=indicators,
            catalysts=catalysts,
        )
        dest = save_thesis_ledger(ns.case, record)
        _write_json({"thesis_ledger": str(dest), "thesis": record.to_dict()}, None)
        return 0

    if sub == "review":
        parser = argparse.ArgumentParser(prog="evr thesis review")
        parser.add_argument("--case", required=True, help="Case directory with integrated/thesis_ledger.json.")
        parser.add_argument("--ledger", default=None, help="Optional CanonicalFinancialLedger JSON path.")
        parser.add_argument("--as-of", default="", help="PIT review date (YYYY-MM-DD).")
        parser.add_argument("--persist", action="store_true", help="Persist updated lifecycle state and review_history.")
        ns = parser.parse_args(rest)

        from equity_valuation_risk.research.monitoring import (
            evaluate_thesis_against_ledger,
            load_thesis_ledger,
            save_thesis_ledger,
        )

        case_dir = Path(ns.case)
        rec = load_thesis_ledger(case_dir)
        ledger_path = Path(ns.ledger) if ns.ledger else (case_dir / "ledger.json")
        if ledger_path.exists():
            ledger_data = _load_json(ledger_path)
            eff_as_of = ns.as_of or str(ledger_data.get("as_of") or "2099-12-31")
            res = evaluate_thesis_against_ledger(
                rec,
                ledger_data,
                as_of_date=eff_as_of,
                kill_switch_action="PASS",
            )
            if ns.persist:
                save_thesis_ledger(case_dir, res["updated_record"])
            _write_json(
                {
                    "thesis_id": res["thesis_id"],
                    "thesis_state": res["new_state"],
                    "previous_state": res["previous_state"],
                    "thesis_triggers": list(res["triggers"]),
                    "indicator_results": list(res["indicator_results"]),
                    "expired_catalysts": list(res["expired_catalysts"]),
                    "materialized_catalysts": list(res["materialized_catalysts"]),
                    "persisted": bool(ns.persist),
                },
                None,
            )
            return 0
        _write_json(
            {
                "thesis_id": rec.thesis_id,
                "state": rec.lifecycle_state.value,
                "note": "未找到 ledger.json，仅展示当前台账状态",
            },
            None,
        )
        return 0

    if sub == "decide":
        parser = argparse.ArgumentParser(prog="evr thesis decide")
        parser.add_argument("--case", required=True, help="Case directory with integrated/thesis_ledger.json.")
        parser.add_argument(
            "--action",
            required=True,
            choices=["maintain", "revise", "falsified", "expired"],
            help="Human thesis adjudication action.",
        )
        parser.add_argument("--rationale", required=True, help="Explicit written rationale (required).")
        parser.add_argument("--owner", default="researcher", help="Decision maker.")
        parser.add_argument("--as-of", default="", help="Decision date (YYYY-MM-DD).")
        parser.add_argument("--new-claim", default=None, help="Updated claim (used with --action revise).")
        parser.add_argument("--new-expires", default=None, help="Updated expiry date (used with --action revise).")
        parser.add_argument("--catalyst-id", default=None, help="Optional catalyst ID to update.")
        parser.add_argument(
            "--catalyst-status",
            choices=["PENDING", "MATERIALIZED", "EXPIRED", "CANCELLED"],
            default=None,
            help="New status for --catalyst-id.",
        )
        parser.add_argument("--catalyst-evidence", default="", help="Evidence note for catalyst status update.")
        ns = parser.parse_args(rest)


        from equity_valuation_risk.research.monitoring import (
            load_thesis_ledger,
            record_thesis_decision,
            save_thesis_ledger,
        )

        case_dir = Path(ns.case)
        rec = load_thesis_ledger(case_dir)
        eff_date = (ns.as_of or shanghai_today_iso())[:10]
        updated = record_thesis_decision(
            rec,
            action=ns.action,
            rationale=ns.rationale,
            decided_by=ns.owner,
            decided_at=eff_date,
            new_claim=ns.new_claim,
            new_expires_at=ns.new_expires,
            catalyst_id=ns.catalyst_id,
            catalyst_status=ns.catalyst_status,
            catalyst_evidence=ns.catalyst_evidence,
        )
        dest = save_thesis_ledger(case_dir, updated)
        _write_json(
            {
                "thesis_ledger": str(dest),
                "thesis_id": updated.thesis_id,
                "version": updated.version,
                "lifecycle_state": updated.lifecycle_state.value,
                "decision_count": len(updated.decisions),
                "latest_decision": updated.decisions[-1],
            },
            None,
        )
        return 0

    print(f"Unknown thesis subcommand: {sub!r}. Use 'init', 'review', or 'decide'.", file=sys.stderr)
    return 2


def _dispatch_review(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="evr review",
        description="Aggregate cross-case periodic review checklist (expired theses, deviations, forecast errors, open reads).",
    )
    parser.add_argument("--cases-dir", action="append", default=[], help="Directory containing case folders (repeatable).")
    parser.add_argument("--case", action="append", default=[], help="Explicit case directory path (repeatable).")
    parser.add_argument("--state-dir", default=None, help="Optional shared ResearchEventStore root directory.")
    parser.add_argument("--as-of", default=None, help="Review cutoff date (YYYY-MM-DD).")
    parser.add_argument(
        "--error-threshold",
        type=float,
        default=0.15,
        help="Relative forecast error alert threshold (default: 0.15 = 15%%).",
    )
    parser.add_argument("--persist", action="store_true", help="Persist updated thesis review_history back to each case.")
    parser.add_argument("--out", default=None, help="Optional output Markdown report path.")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Print JSON checklist to stdout.")
    ns = parser.parse_args(args)

    from equity_valuation_risk.research.review import (
        collect_review_checklist,
        render_review_checklist_markdown,
    )

    targets = list(ns.case or []) + list(ns.cases_dir or [])
    if not targets:
        targets = ["research_cases"]
    checklist = collect_review_checklist(
        targets,
        state_dir=ns.state_dir,
        as_of=ns.as_of,
        error_alert_threshold_pct=ns.error_threshold,
        persist_thesis=ns.persist,
    )
    md_text = render_review_checklist_markdown(checklist)
    if ns.out:
        dest = Path(ns.out)
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(dest, md_text)
    if ns.as_json:
        _write_json(checklist, None)
    else:
        print(md_text, end="")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        _print_help()
        return 0
    if args[0] in {"-V", "--version"}:
        print(f"equity-valuation-risk {__version__}")
        return 0

    domain, rest = args[0], args[1:]
    if domain == "screen":
        return _dispatch_screen(rest)
    if domain == "watch":
        return _dispatch_watch(rest)
    if domain == "thesis":
        return _dispatch_thesis(rest)
    if domain == "review":
        return _dispatch_review(rest)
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
    if domain == "doctor":
        from equity_valuation_risk.providers.doctor import main as doctor_main

        rc = doctor_main(rest)
        return 0 if rc is None else int(rc)
    if domain == "earnings":
        from equity_valuation_risk.earnings.cli import main as earnings_main

        rc = earnings_main(rest)
        return 0 if rc is None else int(rc)
    if domain == "notify":
        from equity_valuation_risk.common.notify_webhook import main as notify_main

        rc = notify_main(rest)
        return 0 if rc is None else int(rc)

    print(
        f"Unknown command: {domain!r}. Use 'doctor', 'screen', 'watch', 'research', 'thesis', 'review', 'notify', "
        "'evaluate', 'gate', 'dossier', 'export-fpe', 'benchmark', 'valuation', 'risk', 'forensics', or 'earnings'.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
