"""Offline empirical 5-year FCF/earnings CAGR base-rate calibration script.

Supports two read-only input modes:
- ``--ledgers-dir <dir>``: scan canonical EVR ledger JSON files on disk
- ``--qdata-dir <dir>``: read PIT ledgers from a local ``quant-data-platform`` snapshot

Outputs a reproducible ``evr.base_rates/1.0`` JSON artifact containing empirical
CDFs built via ``BaseRateDistribution.from_samples`` and explicit sample metadata
(window, firm count, delisted/ST inclusion, negative-base exclusions).
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.numerics import atomic_write_json, finite_float
from equity_valuation_risk.core.expectations.base_rates import BaseRateDistribution, BaseRateTable


def _is_annual_period(period: dict[str, Any]) -> bool:
    pt = str(period.get("period_type") or "").strip().upper()
    rp = str(period.get("report_period") or "")
    if pt in {"FY", "ANNUAL", "YEAR", "FULL_YEAR", "12M"}:
        return True
    if pt in {"Q1", "Q2", "Q3", "Q4", "H1", "HY", "INTERIM", "9M", "TTM"}:
        return False
    return rp.endswith("-12-31")


def _extract_annual_fcf_or_ni(period: dict[str, Any]) -> float | None:
    ocf = finite_float(period.get("ocf"))
    capex = finite_float(period.get("capex"))
    if ocf is not None and capex is not None:
        return ocf - abs(capex)
    return finite_float(period.get("net_profit_parent"))


def calibrate_from_ledgers(
    ledgers: list[dict[str, Any]],
    *,
    horizon_years: int = 5,
    source_note: str = "Calibrated from local PIT canonical ledgers",
) -> tuple[dict[str, Any], BaseRateTable]:
    """Compute rolling N-year CAGR samples by sector and return serialized payload + table."""
    all_samples: list[float] = []
    sector_samples: dict[str, list[float]] = defaultdict(list)
    seen_years: list[int] = []
    delisted_or_st_count = 0
    negative_base_excluded = 0

    for led in ledgers:
        if not isinstance(led, dict):
            continue
        name = str(led.get("name") or "")
        gov = led.get("governance") if isinstance(led.get("governance"), dict) else {}
        is_distressed = bool(gov.get("is_st")) or ("ST" in name.upper()) or ("退" in name)
        if is_distressed:
            delisted_or_st_count += 1

        sector = str(led.get("industry") or led.get("archetype") or "default").strip().lower() or "default"
        annual_by_year: dict[int, float] = {}
        for p in led.get("periods") or ():
            if not isinstance(p, dict) or not _is_annual_period(p):
                continue
            rp = str(p.get("report_period") or "")
            if len(rp) < 4 or not rp[:4].isdigit():
                continue
            val = _extract_annual_fcf_or_ni(p)
            if val is not None:
                yr = int(rp[:4])
                annual_by_year[yr] = val
                seen_years.append(yr)

        years_sorted = sorted(annual_by_year)
        for yr in years_sorted:
            end_yr = yr + horizon_years
            if end_yr not in annual_by_year:
                continue
            v0 = annual_by_year[yr]
            v1 = annual_by_year[end_yr]
            if v0 <= 0.0:
                negative_base_excluded += 1
                continue
            if v1 <= 0.0:
                # Distressed / negative terminal outcome retained in left tail
                cagr = -0.35
            else:
                cagr = (v1 / v0) ** (1.0 / horizon_years) - 1.0
                cagr = max(-0.50, min(1.00, cagr))
            all_samples.append(cagr)
            sector_samples[sector].append(cagr)

    dists: dict[str, BaseRateDistribution] = {}
    if len(all_samples) >= 2:
        dists["default"] = BaseRateDistribution.from_samples(
            sector_key="default",
            display_name="Calibrated All-Market",
            samples=all_samples,
            aliases=("default", "all_market"),
            survivorship_adjusted=(delisted_or_st_count > 0),
            source_note=source_note,
        )
    for sec, samples in sorted(sector_samples.items()):
        if sec == "default" or len(samples) < 2:
            continue
        dists[sec] = BaseRateDistribution.from_samples(
            sector_key=sec,
            display_name=sec,
            samples=samples,
            aliases=(sec,),
            survivorship_adjusted=(delisted_or_st_count > 0),
            source_note=source_note,
        )

    if not dists:
        raise ValueError(
            f"Insufficient valid {horizon_years}-year CAGR samples to calibrate BaseRateTable."
        )

    table = BaseRateTable(distributions=dists, default_key="default")
    metadata: dict[str, Any] = {
        "horizon_years": horizon_years,
        "window_start": min(seen_years) if seen_years else None,
        "window_end": max(seen_years) if seen_years else None,
        "total_firms": len(ledgers),
        "total_samples": len(all_samples),
        "delisted_or_st_included": delisted_or_st_count > 0,
        "delisted_or_st_count": delisted_or_st_count,
        "negative_base_excluded_count": negative_base_excluded,
        "sector_sample_counts": {k: len(v) for k, v in sorted(sector_samples.items())},
    }
    return table.to_dict(metadata=metadata), table


def _load_ledgers_from_dir(ledgers_dir: Path) -> list[dict[str, Any]]:
    ledgers: list[dict[str, Any]] = []
    for path in sorted(ledgers_dir.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("periods"), list):
            ledgers.append(data)
    return ledgers


def _load_ledgers_from_qdata(qdata_dir: Path, symbols: list[str], as_of: str, lookback_years: int) -> list[dict[str, Any]]:
    from equity_valuation_risk.providers.qdata_provider import QDataProvider

    prov = QDataProvider(snapshot_dir=qdata_dir)
    out: list[dict[str, Any]] = []
    for sym in symbols:
        out.append(prov.fetch_ledger(sym, as_of=as_of, lookback_years=lookback_years))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Calibrate empirical EVR BaseRateTable JSON from PIT ledgers.")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--ledgers-dir", help="Directory containing canonical ledger JSON files.")
    src.add_argument("--qdata-dir", help="Local qdata snapshot directory (requires --symbols).")
    parser.add_argument("--symbols", nargs="*", default=[], help="Symbols to fetch when using --qdata-dir.")
    parser.add_argument("--as-of", default="2026-12-31", help="PIT cutoff date when using --qdata-dir.")
    parser.add_argument("--lookback-years", type=int, default=10, help="Lookback years when using --qdata-dir.")
    parser.add_argument("--horizon-years", type=int, default=5, help="Rolling CAGR horizon in years (default: 5).")
    parser.add_argument("--out", required=True, help="Output path for calibrated evr.base_rates/1.0 JSON.")
    args = parser.parse_args(argv)

    if args.ledgers_dir:
        ledgers = _load_ledgers_from_dir(Path(args.ledgers_dir))
        note = f"calibrated_from_ledgers_dir:{args.ledgers_dir}"
    else:
        if not args.symbols:
            parser.error("--symbols is required when using --qdata-dir.")
        ledgers = _load_ledgers_from_qdata(
            Path(args.qdata_dir),
            list(args.symbols),
            as_of=args.as_of,
            lookback_years=args.lookback_years,
        )
        note = f"calibrated_from_qdata:{args.qdata_dir}"

    payload, _ = calibrate_from_ledgers(
        ledgers,
        horizon_years=max(1, int(args.horizon_years)),
        source_note=note,
    )
    atomic_write_json(Path(args.out), payload)
    print(json.dumps({"out": args.out, "metadata": payload.get("metadata")}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
