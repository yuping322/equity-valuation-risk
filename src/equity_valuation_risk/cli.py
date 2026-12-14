"""Unified CLI entrypoint for equity-valuation-risk (`evr`).

Subcommands:
  evr valuation ...           Valuation engine CLI (fetch / run / batch / diff)
  evr risk <cmd> ...          Risk monitor CLI (scan / event-update / replay / validate-rules / lint-rules)
  evr forensics ...           Fundamental forensics CLI (--input / --symbol / --symbols-file)
"""

from __future__ import annotations

import sys
from typing import Sequence

from equity_valuation_risk import __version__


def _print_help() -> None:
    print(
        f"""equity-valuation-risk v{__version__}

Usage:
  evr <domain> [args...]

Domains:
  valuation   Intrinsic valuation, comps, scenarios, industry models, and QC
  risk        Event-driven risk monitor (scan / event-update / replay / validate-rules / lint-rules)
  forensics   Endogenous financial forensics, fragility scorecard, and forensics_gate

Examples:
  evr valuation run --input <sample.json> --outdir ./out
  evr risk scan --watchlist 600519 --as-of-date 2026-04-12 --mode engine_only --offline
  evr risk validate-rules
  evr risk lint-rules
  evr forensics --input <sample.json> --output-dir ./ff_out
"""
    )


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
        from equity_valuation_risk.risk_monitor.validation.validate_rules import main as validate_main

        return int(validate_main())
    if sub == "lint-rules":
        from equity_valuation_risk.risk_monitor.validation.lint_rules import main as lint_main

        return int(lint_main())
    from equity_valuation_risk.risk_monitor.orchestrator.runner import main as runner_main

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

    print(f"Unknown domain: {domain!r}. Use 'valuation', 'risk', or 'forensics'.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
