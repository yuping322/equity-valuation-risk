#!/usr/bin/env python3
"""Resumable batch runner for the EVR + Deep Research (FQE + QA + IC Memo) pipeline.

Designed for local large-scale A-share validation (e.g., 100 / 300 / 1,000+ stocks)
using either LixingerProvider (when LIXINGER_TOKEN is set) or EastMoneyProvider
with local SQLite TTL caching, token-bucket rate limiting, and JSON checkpointing.

Examples:
    # Run 1,000 non-financial A-share stocks from CSI 300 + CSI 500 + CSI 1000
    python3 scripts/run_deep_research_batch.py --source csindex --count 1000 --exclude-financial

    # Run from a custom symbol list file (one code per line or CSV with 'symbol' column)
    python3 scripts/run_deep_research_batch.py --source file --symbols-file my_universe.txt --workers 4
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.lixinger_client import resolve_lixinger_token
from equity_valuation_risk.common.paths import default_cache_dir, default_research_dir
from equity_valuation_risk.core.ledger import CanonicalFinancialLedger
from equity_valuation_risk.deep_research.bridge import run_research_workbench
from equity_valuation_risk.providers import (
    EastMoneyProvider,
    LixingerProvider,
    RateLimiter,
    TTLCache,
    normalize_cn_symbol,
)

FINANCIAL_KEYWORDS = ("银行", "证券", "保险", "信托", "期货", "多元金融")
CSV_FIELDNAMES = [
    "symbol",
    "name",
    "index_source",
    "status",
    "archetype",
    "evr_quant_gate",
    "evr_augmented_gate",
    "fqe_grade",
    "fqe_score",
    "fqe_red_flags",
    "qa_status",
    "evr_fqe_tensions",
    "periods_count",
    "latest_period",
    "error",
]


def _is_financial_name(name: str) -> bool:
    return any(kw in (name or "") for kw in FINANCIAL_KEYWORDS)


def _canonical_symbol(raw: str) -> str:
    return normalize_cn_symbol(raw)[1]


def load_universe_from_csindex(
    indices: list[str],
    *,
    exclude_financial: bool = True,
) -> list[dict[str, str]]:
    """Fetch A-share constituent universe from CSI index constituents via AkShare."""
    try:
        import akshare as ak  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "Loading CSI index constituents requires akshare (`pip install -e '.[akshare]'`)."
        ) from exc

    seen: set[str] = set()
    universe: list[dict[str, str]] = []
    for idx_code in indices:
        df = ak.index_stock_cons_csindex(symbol=idx_code.strip())
        if df is None or df.empty:
            continue
        code_col = next((c for c in df.columns if "成分券代码" in str(c) or "code" in str(c).lower()), df.columns[0])
        name_col = next((c for c in df.columns if "成分券名称" in str(c) or "name" in str(c).lower()), None)
        for _, row in df.iterrows():
            raw_code = str(row[code_col]).strip().zfill(6)
            if not raw_code.isdigit() or len(raw_code) != 6:
                continue
            sym = _canonical_symbol(raw_code)
            if sym in seen:
                continue
            name = str(row[name_col]).strip() if name_col is not None else raw_code
            if exclude_financial and _is_financial_name(name):
                continue
            seen.add(sym)
            universe.append({"symbol": sym, "name": name, "index_source": idx_code.strip()})
    return universe


def load_universe_from_file(path: Path) -> list[dict[str, str]]:
    """Load symbols from a JSON list, CSV file, or newline-delimited text file."""
    if not path.exists():
        raise FileNotFoundError(f"Symbols file not found: {path}")

    suffix = path.suffix.lower()
    entries: list[dict[str, str]] = []
    seen: set[str] = set()

    if suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            payload = payload.get("symbols") or payload.get("universe") or []
        for item in payload:
            if isinstance(item, str):
                sym = _canonical_symbol(item)
                name = sym.split(".")[0]
                src = "file"
            elif isinstance(item, dict):
                raw = str(item.get("symbol") or item.get("ticker") or item.get("code") or "").strip()
                if not raw:
                    continue
                sym = _canonical_symbol(raw)
                name = str(item.get("name") or sym.split(".")[0]).strip()
                src = str(item.get("index_source") or item.get("source") or "file").strip()
            else:
                continue
            if sym not in seen:
                seen.add(sym)
                entries.append({"symbol": sym, "name": name, "index_source": src})
        return entries

    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                raw = str(row.get("symbol") or row.get("ticker") or row.get("code") or "").strip()
                if not raw:
                    continue
                sym = _canonical_symbol(raw)
                if sym in seen:
                    continue
                seen.add(sym)
                entries.append(
                    {
                        "symbol": sym,
                        "name": str(row.get("name") or sym.split(".")[0]).strip(),
                        "index_source": str(row.get("index_source") or "file").strip(),
                    }
                )
        return entries

    for line in path.read_text(encoding="utf-8").splitlines():
        token = line.strip()
        if not token or token.startswith("#"):
            continue
        parts = [p.strip() for p in token.replace("\t", ",").split(",")]
        sym = _canonical_symbol(parts[0])
        if sym in seen:
            continue
        seen.add(sym)
        entries.append(
            {
                "symbol": sym,
                "name": parts[1] if len(parts) > 1 and parts[1] else sym.split(".")[0],
                "index_source": "file",
            }
        )
    return entries


def build_provider(
    provider_name: str,
    *,
    cache_db: Path,
    rate_limit: float,
    token: str | None = None,
) -> EastMoneyProvider | LixingerProvider:
    cache = TTLCache(db_path=cache_db)
    limiter = RateLimiter(calls_per_second=rate_limit)
    resolved_token = token or os.environ.get("LIXINGER_TOKEN") or resolve_lixinger_token()

    if provider_name == "lixinger" or (provider_name == "auto" and resolved_token):
        if not resolved_token:
            raise RuntimeError("Lixinger provider selected but no LIXINGER_TOKEN was found.")
        return LixingerProvider(token=resolved_token, cache=cache, rate_limiter=limiter)
    return EastMoneyProvider(cache=cache, rate_limiter=limiter)


def _evaluate_one(
    item: dict[str, str],
    *,
    provider: EastMoneyProvider | LixingerProvider,
    as_of: str,
    cases_dir: Path,
    render_memo: bool,
) -> dict[str, Any]:
    sym = item["symbol"]
    name = item.get("name") or sym.split(".")[0]
    idx_src = item.get("index_source") or ""
    row: dict[str, Any] = {
        "symbol": sym,
        "name": name,
        "index_source": idx_src,
        "status": "ERROR",
        "archetype": "",
        "evr_quant_gate": "",
        "evr_augmented_gate": "",
        "fqe_grade": "",
        "fqe_score": "",
        "fqe_red_flags": 0,
        "qa_status": "",
        "evr_fqe_tensions": 0,
        "periods_count": 0,
        "latest_period": "",
        "error": "",
    }
    try:
        raw_ledger = provider.fetch_ledger(sym, as_of=as_of)
        ledger = (
            raw_ledger
            if isinstance(raw_ledger, CanonicalFinancialLedger)
            else CanonicalFinancialLedger.from_dict(raw_ledger)
        )
        if not ledger.name and name:
            ledger.name = name
        case_path = cases_dir / f"case_{as_of.replace('-', '')}_{sym.split('.')[0]}"
        res = run_research_workbench(
            ledger=ledger,
            as_of_date=as_of,
            case_dir=case_path,
            run_evr_core=True,
            run_fqe_engine=True,
            init_cpe_scaffold=False,
            run_qa_audit=True,
            skip_cpe_in_qa=True,
            render_memo=render_memo,
        )
        evr_verdict = res["modules"].get("evr_core", {}).get("verdict", {})
        fqe_verdict = res["modules"].get("fqe", {})
        qa_report = res["modules"].get("qa", {})
        tensions = [
            f
            for f in qa_report.get("issues", [])
            if str(f.get("rule_id") or "").startswith("EVR_")
        ]
        pit_periods = ledger.pit_periods(as_of)
        fqe_verdict_inner = fqe_verdict.get("verdict") if isinstance(fqe_verdict.get("verdict"), dict) else {}
        fqe_scores_inner = fqe_verdict.get("scores") if isinstance(fqe_verdict.get("scores"), dict) else {}
        fqe_red_flags = fqe_verdict.get("red_flags") or fqe_verdict.get("red_flags_summary") or []
        row.update(
            {
                "name": ledger.name or name,
                "status": "OK",
                "archetype": str(getattr(ledger.archetype, "value", ledger.archetype)),
                "evr_quant_gate": evr_verdict.get("quant_only_gate", {}).get("action", ""),
                "evr_augmented_gate": evr_verdict.get("augmented_gate", {}).get("action", ""),
                "fqe_grade": fqe_verdict_inner.get("grade", fqe_verdict.get("grade", "")),
                "fqe_score": fqe_scores_inner.get("overall", fqe_verdict.get("overall_score", "")),
                "fqe_red_flags": len(fqe_red_flags),
                "qa_status": qa_report.get("qa_verdict", ""),
                "evr_fqe_tensions": len(tensions),
                "periods_count": len(pit_periods),
                "latest_period": pit_periods[-1].report_period if pit_periods else "",
            }
        )
    except Exception as exc:  # noqa: BLE001
        row["error"] = f"{type(exc).__name__}: {exc}"
    return row


def write_csv(rows: list[dict[str, Any]], out_csv: Path) -> None:
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in CSV_FIELDNAMES})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resumable batch runner for EVR Core + Deep Research (FQE + QA + IC Memo)."
    )
    parser.add_argument(
        "--source",
        choices=("csindex", "file"),
        default="csindex",
        help="Universe source: CSI index constituents via AkShare or local symbols file.",
    )
    parser.add_argument(
        "--indices",
        default="000300,000905,000852",
        help="Comma-separated CSI index codes when --source=csindex (default: 000300,000905,000852).",
    )
    parser.add_argument(
        "--symbols-file",
        type=Path,
        default=None,
        help="Path to .txt/.csv/.json file containing symbols when --source=file.",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=100,
        help="Maximum number of stocks to process (0 means all in universe).",
    )
    parser.add_argument(
        "--exclude-financial",
        action="store_true",
        default=False,
        help="Exclude banks, brokers, insurers, and trusts by name filter.",
    )
    parser.add_argument(
        "--provider",
        choices=("auto", "lixinger", "eastmoney"),
        default="auto",
        help="Data provider backend (default: auto, prefers Lixinger if token is present).",
    )
    parser.add_argument(
        "--as-of",
        default=date.today().isoformat(),
        help="PIT as-of date in YYYY-MM-DD format (default: today).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Concurrent worker threads (default: 4).",
    )
    parser.add_argument(
        "--rate-limit",
        type=float,
        default=4.0,
        help="Max API calls per second across workers (default: 4.0).",
    )
    parser.add_argument(
        "--cases-dir",
        type=Path,
        default=None,
        help="Directory to write per-stock research cases (default: EVR_RESEARCH_DIR/batch_cases).",
    )
    parser.add_argument(
        "--out-csv",
        type=Path,
        default=Path("research_cases/deep_research_batch_results.csv"),
        help="Output CSV summary path.",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=Path("research_cases/deep_research_batch_checkpoint.json"),
        help="Resumable JSON checkpoint path.",
    )
    parser.add_argument(
        "--cache-db",
        type=Path,
        default=None,
        help="SQLite TTL cache path (default: EVR_CACHE_DIR/deep_research_batch_cache.sqlite).",
    )
    parser.add_argument(
        "--render-memo",
        action="store_true",
        default=False,
        help="Also render integrated/ic_memo.md for every stock.",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        default=False,
        help="Ignore existing checkpoint and re-run all selected symbols.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.source == "csindex":
        indices = [x.strip() for x in args.indices.split(",") if x.strip()]
        universe = load_universe_from_csindex(indices, exclude_financial=args.exclude_financial)
    else:
        if args.symbols_file is None:
            raise SystemExit("--symbols-file is required when --source=file")
        universe = load_universe_from_file(args.symbols_file)

    if args.count and args.count > 0:
        universe = universe[: args.count]

    cases_dir = args.cases_dir or (default_research_dir() / "batch_cases")
    cases_dir.mkdir(parents=True, exist_ok=True)
    cache_db = args.cache_db or (default_cache_dir() / "deep_research_batch_cache.sqlite")
    cache_db.parent.mkdir(parents=True, exist_ok=True)

    completed: dict[str, dict[str, Any]] = {}
    if not args.no_resume and args.checkpoint.exists():
        loaded = json.loads(args.checkpoint.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            completed = {k: v for k, v in loaded.items() if isinstance(v, dict) and v.get("status") == "OK"}

    pending = [item for item in universe if item["symbol"] not in completed]
    print(
        f"[batch] universe={len(universe)}, resumed_ok={len(completed)}, pending={len(pending)}, "
        f"provider={args.provider}, workers={args.workers}, rate_limit={args.rate_limit}/s"
    )

    if pending:
        provider = build_provider(
            args.provider,
            cache_db=cache_db,
            rate_limit=args.rate_limit,
        )
        t0 = time.monotonic()
        done_count = 0
        args.checkpoint.parent.mkdir(parents=True, exist_ok=True)

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {
                pool.submit(
                    _evaluate_one,
                    item,
                    provider=provider,
                    as_of=args.as_of,
                    cases_dir=cases_dir,
                    render_memo=args.render_memo,
                ): item["symbol"]
                for item in pending
            }
            for fut in as_completed(futures):
                row = fut.result()
                completed[row["symbol"]] = row
                done_count += 1
                if done_count % 25 == 0 or done_count == len(pending):
                    args.checkpoint.write_text(
                        json.dumps(completed, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    elapsed = time.monotonic() - t0
                    ok_now = sum(1 for r in completed.values() if r.get("status") == "OK")
                    print(
                        f"[batch] progress {done_count}/{len(pending)} "
                        f"(total_ok={ok_now}/{len(universe)}, elapsed={elapsed:.1f}s)"
                    )

    ordered_rows = [completed[item["symbol"]] for item in universe if item["symbol"] in completed]
    write_csv(ordered_rows, args.out_csv)

    ok_rows = [r for r in ordered_rows if r.get("status") == "OK"]
    err_rows = [r for r in ordered_rows if r.get("status") != "OK"]
    print(
        f"[batch] finished: ok={len(ok_rows)}, errors={len(err_rows)}, "
        f"csv={args.out_csv}"
    )
    return 0 if not err_rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
