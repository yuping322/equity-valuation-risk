"""Unit tests for P1.1 Dual-Track Quarterly/TTM Marginal Deterioration Engine."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest

from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
from equity_valuation_risk.deep_research.quarterly_drift import evaluate_quarterly_drift
from equity_valuation_risk.research.gaps import validate_data_gap


def _quarter_dates(start_year: int, num_quarters: int) -> list[tuple[int, int, str, str]]:
    """Return list of (year, q, report_period, known_at) for consecutive quarters."""
    q_ends = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}
    known_dates = {1: "04-28", 2: "08-25", 3: "10-28", 4: "04-20"}
    out: list[tuple[int, int, str, str]] = []
    for idx in range(num_quarters):
        yr = start_year + (idx // 4)
        q = (idx % 4) + 1
        rp = f"{yr:04d}-{q_ends[q]}"
        known_yr = yr + 1 if q == 4 else yr
        ka = f"{known_yr:04d}-{known_dates[q]}"
        out.append((yr, q, rp, ka))
    return out


def _make_period(
    report_period: str,
    known_at: str,
    *,
    revenue: float = 0.0,
    operating_profit: float = 0.0,
    net_profit_parent: float = 0.0,
    ocf: float = 0.0,
    accounts_receivable: float = 0.0,
    inventory: float = 0.0,
    extras: dict[str, Any] | None = None,
) -> FinancialPeriod:
    p = FinancialPeriod(
        report_period=report_period,
        published_date=known_at,
        known_at=known_at,
        revenue=revenue,
        operating_profit=operating_profit,
        net_profit_parent=net_profit_parent,
        ocf=ocf,
        accounts_receivable=accounts_receivable,
        inventory=inventory,
    )
    if extras:
        for k, v in extras.items():
            setattr(p, k, v)
    return p


def _build_cn_ytd_ledger(
    sq_rows: list[dict[str, Any]],
    *,
    start_year: int = 2022,
    as_of: str = "2026-12-16",
    symbol: str = "600809.SH",
    name: str = "Test CN Co",
) -> CanonicalFinancialLedger:
    """Cumulate single-quarter flow dicts into A-share YTD/FY FinancialPeriods."""
    schedule = _quarter_dates(start_year, len(sq_rows))
    flow_keys = (
        "revenue",
        "gross_profit",
        "cost_of_revenue",
        "operating_profit",
        "net_profit_parent",
        "ocf",
        "credit_impairment_loss",
        "asset_impairment_loss",
        "sga_expense",
    )
    stock_keys = (
        "accounts_receivable",
        "inventory",
        "contract_liabilities",
        "rpo_or_crpo",
        "dso",
        "dio",
        "next_q_rev_yoy",
    )

    periods: list[FinancialPeriod] = []
    cum: dict[str, float] = {}
    prev_yr: int | None = None

    for (yr, _q, rp, default_ka), row in zip(schedule, sq_rows, strict=True):
        if yr != prev_yr:
            cum = {k: 0.0 for k in flow_keys}
            prev_yr = yr

        present_flows: set[str] = set()
        for k in flow_keys:
            if k in row and row[k] is not None:
                cum[k] += float(row[k])
                present_flows.add(k)

        ka = str(row.get("known_at", default_ka))
        extras: dict[str, Any] = {}
        for k in ("gross_profit", "cost_of_revenue", "credit_impairment_loss", "asset_impairment_loss", "sga_expense"):
            if k in present_flows:
                extras[k] = cum[k]
        for k in stock_keys:
            if k not in {"accounts_receivable", "inventory"} and k in row and row[k] is not None:
                extras[k] = row[k]

        periods.append(
            _make_period(
                rp,
                ka,
                revenue=cum["revenue"],
                operating_profit=cum["operating_profit"],
                net_profit_parent=cum["net_profit_parent"],
                ocf=cum["ocf"],
                accounts_receivable=float(row.get("accounts_receivable", 0.0)),
                inventory=float(row.get("inventory", 0.0)),
                extras=extras,
            )
        )

    return CanonicalFinancialLedger(
        instrument_id=f"CN:{symbol}",
        symbol=symbol,
        name=name,
        market="CN",
        as_of=as_of,
        periods=periods,
    )


def _healthy_sq_row(
    *,
    revenue: float = 100.0,
    gm: float = 0.75,
    op: float = 35.0,
    ni: float = 25.0,
    ocf: float = 28.0,
    ar: float = 25.0,
    inv: float = 30.0,
    contract_liabilities: float = 50.0,
    credit_imp: float = 1.0,
    asset_imp: float = 0.5,
    sga: float = 15.0,
) -> dict[str, Any]:
    gp = revenue * gm
    return {
        "revenue": revenue,
        "gross_profit": gp,
        "cost_of_revenue": revenue - gp,
        "operating_profit": op,
        "net_profit_parent": ni,
        "ocf": ocf,
        "accounts_receivable": ar,
        "inventory": inv,
        "contract_liabilities": contract_liabilities,
        "credit_impairment_loss": credit_imp,
        "asset_impairment_loss": asset_imp,
        "sga_expense": sga,
    }


def _flags_by_id(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["rule_id"]: f for f in result["red_flags"]}


def test_healthy_cn_ledger_no_flags_and_rfc8259() -> None:
    rows = [_healthy_sq_row() for _ in range(13)]
    ledger = _build_cn_ytd_ledger(rows, start_year=2022, as_of="2026-12-16")
    result = evaluate_quarterly_drift(ledger)

    assert result["status"] == "ok"
    assert result["market"] == "CN"
    assert result["single_quarter_count"] == 13
    assert result["red_flags"] == []
    assert result["data_gaps"] == []
    assert result["ttm_metrics"]["revenue_ttm"] == pytest.approx(400.0)
    assert result["ttm_metrics"]["ocf_to_ni_ttm"] == pytest.approx(28.0 / 25.0)
    # Strict RFC-8259 check
    serialized = json.dumps(result, allow_nan=False)
    assert "NaN" not in serialized and "Infinity" not in serialized


def test_rule_fq_qtr_001_gross_margin_breakdown() -> None:
    rows = [_healthy_sq_row(gm=0.75) for _ in range(12)]
    # Latest quarter drops 500 bps (>300 bps) below 75% mean AND below 75% 3Y min
    rows.append(_healthy_sq_row(gm=0.70))
    ledger = _build_cn_ytd_ledger(rows, start_year=2022)
    result = evaluate_quarterly_drift(ledger)

    flags = _flags_by_id(result)
    assert "fq_qtr_001" in flags
    assert flags["fq_qtr_001"]["severity"] == "high"
    assert flags["fq_qtr_001"]["metrics"]["drop_bps"] == pytest.approx(500.0)


def test_rule_fq_qtr_002_ocf_ni_cliff() -> None:
    # 12 healthy quarters (prior FY OCF/NI = 28/25 = 1.12), then 2 SQs with NI>0, OCF<0
    rows = [_healthy_sq_row(ni=25.0, ocf=28.0) for _ in range(12)]
    rows.append(_healthy_sq_row(ni=25.0, ocf=-10.0))
    rows.append(_healthy_sq_row(ni=25.0, ocf=-15.0))
    ledger = _build_cn_ytd_ledger(rows, start_year=2022)
    result = evaluate_quarterly_drift(ledger)

    flags = _flags_by_id(result)
    assert "fq_qtr_002" in flags
    assert flags["fq_qtr_002"]["severity"] == "high"
    # TTM OCF = 28 + 28 - 10 - 15 = 31, TTM NI = 100 -> 0.31 vs prior FY 1.12 (drop = 0.81 > 0.40)
    assert flags["fq_qtr_002"]["metrics"]["ocf_to_ni_drop"] > 0.40


def test_rule_fq_qtr_003_leading_demand_stall_us_crpo() -> None:
    """US single-quarter track using rpo_or_crpo."""
    schedule = _quarter_dates(2023, 9)
    periods: list[FinancialPeriod] = []
    for idx, (_yr, _q, rp, ka) in enumerate(schedule):
        rev = 100.0 if idx < 8 else 110.0  # +10% YoY
        crpo = 200.0 if idx < 8 else 160.0  # -20% YoY -> scissors = 30 pct > 20 pct
        periods.append(
            _make_period(
                rp,
                ka,
                revenue=rev,
                operating_profit=30.0,
                net_profit_parent=20.0,
                ocf=24.0,
                accounts_receivable=30.0,
                inventory=10.0,
                extras={
                    "gross_profit": rev * 0.80,
                    "cost_of_revenue": rev * 0.20,
                    "rpo_or_crpo": crpo,
                    "credit_impairment_loss": 0.5,
                    "asset_impairment_loss": 0.5,
                    "sga_expense": rev * 0.20,
                },
            )
        )
    ledger = CanonicalFinancialLedger(
        instrument_id="US:SAAS",
        symbol="SAAS",
        name="US SaaS Co",
        market="US",
        as_of="2026-12-16",
        periods=periods,
    )
    result = evaluate_quarterly_drift(ledger)

    assert result["market"] == "US"
    assert result["single_quarter_count"] == 9
    flags = _flags_by_id(result)
    assert "fq_qtr_003" in flags
    assert flags["fq_qtr_003"]["severity"] == "high"
    assert flags["fq_qtr_003"]["metrics"]["leading_indicator_field"] == "rpo_or_crpo"
    assert flags["fq_qtr_003"]["metrics"]["scissors"] == pytest.approx(0.30)


def test_rule_fq_qtr_004_dso_deterioration_and_peer_gate() -> None:
    rows = [_healthy_sq_row(revenue=100.0, ar=30.0) for _ in range(11)]
    # 2 consecutive QoQ rises: Q11 ar=30 -> Q12 ar=45 -> Q13 ar=60
    # TTM rev = 400 -> DSO: 27.375 -> 41.0625 -> 54.75 (+27.375 days YoY > +15)
    rows.append(_healthy_sq_row(revenue=100.0, ar=45.0))
    rows.append(_healthy_sq_row(revenue=100.0, ar=60.0))
    ledger = _build_cn_ytd_ledger(rows, start_year=2022)

    # Without peer filter -> fires medium (single metric, +27.4 days <= 30)
    res_no_peer = evaluate_quarterly_drift(ledger)
    flags = _flags_by_id(res_no_peer)
    assert "fq_qtr_004" in flags
    assert flags["fq_qtr_004"]["severity"] == "medium"
    assert flags["fq_qtr_004"]["expansion_working_capital"] is False

    # With peer 75th pct ABOVE latest DSO (54.75 < 70) -> suppressed
    res_peer_ok = evaluate_quarterly_drift(ledger, peer_percentiles={"dso_p75": 70.0})
    assert "fq_qtr_004" not in _flags_by_id(res_peer_ok)

    # With peer 75th pct BELOW latest DSO (54.75 > 45) -> fires
    res_peer_breach = evaluate_quarterly_drift(ledger, peer_percentiles={"dso_p75": 45.0})
    assert "fq_qtr_004" in _flags_by_id(res_peer_breach)


def test_rule_fq_qtr_004_catl_dhi_active_restocking_downgrade_to_info() -> None:
    """CATL / DHI lesson: strong rev growth (>=20%), stable GM (>=-1.5 pct), 3Y OCF/NI >= 1.0."""
    rows = [_healthy_sq_row(revenue=100.0, gm=0.25, ni=15.0, ocf=20.0, inv=20.0) for _ in range(10)]
    # Ramp inventory for 2 consecutive QoQ rises while revenue surges +30% YoY and GM holds at 24.5%
    rows.append(_healthy_sq_row(revenue=110.0, gm=0.25, ni=16.0, ocf=22.0, inv=26.0))
    rows.append(_healthy_sq_row(revenue=120.0, gm=0.25, ni=18.0, ocf=24.0, inv=40.0))
    rows.append(_healthy_sq_row(revenue=130.0, gm=0.245, ni=20.0, ocf=26.0, inv=65.0))
    ledger = _build_cn_ytd_ledger(rows, start_year=2022, symbol="300750.SZ", name="CATL-style Co")

    result = evaluate_quarterly_drift(ledger, peer_percentiles={"dio_p75": 45.0})
    flags = _flags_by_id(result)
    assert "fq_qtr_004" in flags
    assert flags["fq_qtr_004"]["severity"] == "info"
    assert flags["fq_qtr_004"]["expansion_working_capital"] is True

    # Negative control: if gross margin collapses -3 pct YoY, discriminator does NOT downgrade
    rows[-1]["gross_profit"] = 130.0 * 0.22
    rows[-1]["cost_of_revenue"] = 130.0 * 0.78
    ledger_bad_gm = _build_cn_ytd_ledger(rows, start_year=2022)
    res_bad_gm = evaluate_quarterly_drift(ledger_bad_gm, peer_percentiles={"dio_p75": 45.0})
    flags_bad_gm = _flags_by_id(res_bad_gm)
    assert "fq_qtr_004" in flags_bad_gm
    assert flags_bad_gm["fq_qtr_004"]["severity"] in {"medium", "high"}
    assert flags_bad_gm["fq_qtr_004"]["expansion_working_capital"] is False


def test_rule_fq_qtr_005_impairment_spike_and_sga_compression() -> None:
    # Branch A: single-quarter impairment / abs(op_profit) > 0.30
    rows_imp = [_healthy_sq_row(op=30.0, credit_imp=1.0, asset_imp=1.0) for _ in range(12)]
    rows_imp.append(_healthy_sq_row(op=30.0, credit_imp=6.0, asset_imp=5.0))  # 11 / 30 = 36.7%
    res_imp = evaluate_quarterly_drift(_build_cn_ytd_ledger(rows_imp, start_year=2022))
    flags_imp = _flags_by_id(res_imp)
    assert "fq_qtr_005" in flags_imp
    assert flags_imp["fq_qtr_005"]["severity"] == "medium"
    assert flags_imp["fq_qtr_005"]["metrics"]["impairment_triggered"] is True

    # Branch B: rev_yoy < 5% and sga_ratio_yoy_diff < -2.5%
    rows_sga = [_healthy_sq_row(revenue=100.0, sga=18.0) for _ in range(12)]
    rows_sga.append(_healthy_sq_row(revenue=102.0, sga=14.0))  # rev_yoy=+2%, sga_ratio 13.7% vs 18.0% (-4.3%)
    res_sga = evaluate_quarterly_drift(_build_cn_ytd_ledger(rows_sga, start_year=2022))
    flags_sga = _flags_by_id(res_sga)
    assert "fq_qtr_005" in flags_sga
    assert flags_sga["fq_qtr_005"]["severity"] == "medium"
    assert flags_sga["fq_qtr_005"]["metrics"]["sga_compression_triggered"] is True


def test_shanxi_fenjiu_style_early_warning_on_ytd_masking() -> None:
    """YTD revenue stays positive (+11%), but single-quarter decomposition exposes deterioration."""
    rows = [
        _healthy_sq_row(revenue=100.0, gm=0.76, ni=28.0, ocf=32.0, contract_liabilities=60.0)
        for _ in range(12)
    ]
    # 2025 Q1 strong, Q2/Q3 deteriorate sharply in single-quarter terms while YTD revenue still grows
    rows.append(_healthy_sq_row(revenue=120.0, gm=0.76, ni=32.0, ocf=35.0, contract_liabilities=58.0))
    rows.append(_healthy_sq_row(revenue=108.0, gm=0.74, ni=25.0, ocf=-8.0, contract_liabilities=50.0))
    rows.append(_healthy_sq_row(revenue=105.0, gm=0.70, ni=22.0, ocf=-12.0, contract_liabilities=42.0))

    ledger = _build_cn_ytd_ledger(rows, start_year=2022, symbol="600809.SH", name="Shanxi Fenjiu")
    result = evaluate_quarterly_drift(ledger)

    flags = _flags_by_id(result)
    assert result["status"] == "ok"
    assert "fq_qtr_001" in flags and flags["fq_qtr_001"]["severity"] == "high"
    assert "fq_qtr_002" in flags and flags["fq_qtr_002"]["severity"] == "high"
    assert "fq_qtr_003" in flags and flags["fq_qtr_003"]["severity"] == "high"
    # Verify YTD revenue in 2025-09-30 was indeed positive vs 2024-09-30 (+11%)
    p_2025_q3 = next(p for p in ledger.periods if p.report_period == "2025-09-30")
    p_2024_q3 = next(p for p in ledger.periods if p.report_period == "2024-09-30")
    assert (p_2025_q3.revenue - p_2024_q3.revenue) / p_2024_q3.revenue == pytest.approx(0.11)


def test_missing_data_graceful_data_gaps_and_blocked() -> None:
    # Minimal ledger with only revenue/ni/ocf for 2 quarters (missing GM, contract liab, WC history, imp/SGA)
    periods = [
        _make_period("2025-03-31", "2025-04-28", revenue=100.0, operating_profit=20.0, net_profit_parent=15.0, ocf=18.0),
        _make_period("2025-06-30", "2025-08-25", revenue=210.0, operating_profit=42.0, net_profit_parent=31.0, ocf=35.0),
    ]
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:000001.SZ",
        symbol="000001.SZ",
        name="Minimal Co",
        market="CN",
        as_of="2026-12-16",
        periods=periods,
    )
    result = evaluate_quarterly_drift(ledger)
    assert result["status"] == "partial"
    assert result["single_quarter_count"] == 2
    assert len(result["data_gaps"]) >= 4
    for gap in result["data_gaps"]:
        validate_data_gap(gap)

    # Blocked when no PIT periods are visible
    blocked = evaluate_quarterly_drift(ledger, decision_at="2024-01-01")
    assert blocked["status"] == "blocked"
    assert blocked["single_quarter_count"] == 0
    assert len(blocked["data_gaps"]) == 1
    validate_data_gap(blocked["data_gaps"][0])


def test_pit_leakage_prevention() -> None:
    """Future deteriorating quarter must be invisible before its known_at date."""
    rows = [_healthy_sq_row() for _ in range(12)]
    # Q13 (2025-03-31, known_at 2025-04-28) has severe deterioration across multiple rules
    bad_q = _healthy_sq_row(
        revenue=105.0,
        gm=0.65,
        op=20.0,
        ni=15.0,
        ocf=-20.0,
        contract_liabilities=30.0,
        credit_imp=8.0,
        asset_imp=4.0,
    )
    bad_q["known_at"] = "2025-04-28"
    rows.append(bad_q)
    ledger = _build_cn_ytd_ledger(rows, start_year=2022, as_of="2026-12-16")

    # Evaluate on 2025-04-25 (after 2024 FY known_at 2025-04-20, BEFORE 2025 Q1 known_at 2025-04-28)
    before = evaluate_quarterly_drift(ledger, decision_at="2025-04-25")
    assert before["latest_period"] == "2024-12-31"
    assert before["single_quarter_count"] == 12
    assert before["red_flags"] == []

    # Evaluate on 2025-04-30 (AFTER 2025 Q1 known_at 2025-04-28)
    after = evaluate_quarterly_drift(ledger, decision_at="2025-04-30")
    assert after["latest_period"] == "2025-03-31"
    assert after["single_quarter_count"] == 13
    after_ids = set(_flags_by_id(after).keys())
    assert {"fq_qtr_001", "fq_qtr_003", "fq_qtr_005"}.issubset(after_ids)


def test_non_finite_peer_percentiles_sanitized() -> None:
    rows = [_healthy_sq_row() for _ in range(13)]
    ledger = _build_cn_ytd_ledger(rows, start_year=2022)
    result = evaluate_quarterly_drift(
        ledger,
        peer_percentiles={"dso_p75": math.nan, "dio_p75": math.inf},
    )
    json.dumps(result, allow_nan=False)
    assert result["status"] == "ok"
