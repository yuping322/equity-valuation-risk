"""Regression & boundary unit tests + AST guards for EVR Deep Runtime Audit (Rounds 1-3)."""

from __future__ import annotations

import ast
import json
import math
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest


# ---------------------------------------------------------------------------
# Round 1: Accounting Period Boundaries, Valuation Guards, Forensics & QA Veto
# ---------------------------------------------------------------------------


def test_r1_build_comps_rejects_negative_ev_and_negative_target_metric() -> None:
    from equity_valuation_risk.valuation.models.build_comps import _calc_multiple, build_comps

    # Negative numerator (EV < 0) or NaN must return None, never negative multiple
    assert _calc_multiple({"ev": -500.0, "ebitda": 100.0}, "ev_ebitda") is None
    assert _calc_multiple({"ev": float("nan"), "ebitda": 100.0}, "ev_ebitda") is None
    assert _calc_multiple({"ev": 500.0, "ebitda": -10.0}, "ev_ebitda") is None
    assert _calc_multiple({"ev": 500.0, "ebitda": float("inf")}, "ev_ebitda") is None
    assert _calc_multiple({"ev": 500.0, "ebitda": 100.0}, "ev_ebitda") == pytest.approx(5.0)

    # Negative target net income / EBITDA / book value must NOT produce negative implied equity
    peers = [
        {"name": "P1", "market_cap": 1000, "ev": 1100, "net_income": 50, "ebitda": 100, "book_value": 500},
        {"name": "P2", "market_cap": 1200, "ev": 1300, "net_income": 60, "ebitda": 120, "book_value": 600},
        {"name": "P3", "market_cap": 1500, "ev": 1600, "net_income": 75, "ebitda": 150, "book_value": 750},
    ]
    target = {"net_income": -100.0, "ebitda": -50.0, "book_value": -20.0, "net_debt": 150.0}
    res = build_comps(peers, target, ["pe", "ev_ebitda", "pb"])
    implied = res.get("implied") or res.get("implied_valuations") or {}
    for k in ("pe", "ev_ebitda", "pb"):
        if k in implied and isinstance(implied[k], dict):
            assert implied[k].get("equity") is None and implied[k].get("implied_equity") is None


def test_r1_analytics_bisect_unconverged_and_non_finite_guards() -> None:
    from equity_valuation_risk.valuation.core.analytics import _bisect_bracket, _eval_dcf_per_share

    # Discontinuous step function that never hits target 0.0 -> must return UNCONVERGED, not SOLVED
    val, status = _bisect_bracket(
        lambda x: -10.0 if x < 0.5 else 10.0, 0.0, 0.0, 1.0, -10.0, 10.0, tol=1e-12, max_iter=15
    )
    assert val is None
    assert status == "UNCONVERGED"

    # Non-finite diluted_shares or wacc must return None
    assert _eval_dcf_per_share({}, {}, {}, float("nan"), lambda *a, **k: {"equity_value": 100.0}, object) is None
    assert (
        _eval_dcf_per_share({}, {}, {"wacc": float("inf")}, 10.0, lambda *a, **k: {"equity_value": 100.0}, object)
        is None
    )


def test_r1_engine_discount_cf_nan_and_negative_weights_and_stale_ytd() -> None:
    from equity_valuation_risk.valuation.core.engine import (
        Issues,
        _apply_final_qc_guards,
        discount_cash_flows,
        normalize_weights,
    )

    assert math.isnan(discount_cash_flows([100.0, float("nan"), 100.0], 0.1))
    assert math.isnan(discount_cash_flows([100.0, float("inf")], 0.1))

    issues = Issues()
    w = normalize_weights({"dcf": -0.5, "comps": 1.0}, {"dcf": 100.0, "comps": 120.0}, issues)
    assert w["dcf"] == pytest.approx(0.0)
    assert w["comps"] == pytest.approx(1.0)
    assert any("Negative model weight" in msg for msg in issues.warnings)

    # Stale YTD (2022-09-30) against 2026 as_of_date must trigger stale gate error
    qc_issues = Issues()
    _apply_final_qc_guards(
        issues=qc_issues,
        basis="YTD (2022-09-30)",
        model_financials={"revenue": 1000.0, "net_income": 100.0},
        model_balance_sheet={"total_equity": 500.0},
        market_outputs={},
        meta={"as_of_date": "2026-06-01"},
    )
    assert any("STALE" in e.upper() or "2022" in e for e in qc_issues.errors)


def test_r1_periods_epv_and_yoy_near_zero_and_bad_date() -> None:
    from equity_valuation_risk.core.periods import (
        PeriodObservation,
        align_fiscal_quarter_sequence,
        build_fy_normalization_window,
        compute_epv_from_window,
    )

    with pytest.raises(ValueError, match="tax_rate"):
        compute_epv_from_window(100.0, 1.2, 0.1, 10.0)
    with pytest.raises(ValueError, match="finite"):
        compute_epv_from_window(float("nan"), 0.25, 0.1, 10.0)

    # build_fy_normalization_window must skip malformed period_end instead of crashing
    obs = [
        PeriodObservation(
            observation_id="bad",
            instrument_id="CN:600519",
            metric="revenue",
            scope="consolidated",
            period_start=None,
            period_end="not-a-date",
            basis="FY",
            value=100.0,
            known_at="2025-04-01T00:00:00Z",
        ),
        PeriodObservation(
            observation_id="good",
            instrument_id="CN:600519",
            metric="revenue",
            scope="consolidated",
            period_start="2024-01-01",
            period_end="2024-12-31",
            basis="FY",
            value=1000.0,
            known_at="2025-04-01T00:00:00Z",
        ),
    ]
    win = build_fy_normalization_window(obs, decision_at="2025-05-01T00:00:00Z")
    assert win["fy_count"] == 1

    # Near-zero prior quarter (1e-12) must NOT explode YoY growth to 1e14
    q_obs = [
        PeriodObservation(
            observation_id="q1_24",
            instrument_id="US:NVDA",
            metric="net_income",
            scope="consolidated",
            period_start="2024-01-29",
            period_end="2024-04-28",
            basis="SQ",
            value=1e-12,
            known_at="2024-05-25T00:00:00Z",
        ),
        PeriodObservation(
            observation_id="q1_25",
            instrument_id="US:NVDA",
            metric="net_income",
            scope="consolidated",
            period_start="2025-01-27",
            period_end="2025-04-27",
            basis="SQ",
            value=100.0,
            known_at="2025-05-25T00:00:00Z",
        ),
    ]
    aligned = align_fiscal_quarter_sequence(q_obs, fiscal_year_end_month=1, decision_at="2025-06-01T00:00:00Z")
    assert aligned[-1]["yoy_growth"] is None


def test_r1_fx_multiplier_and_forensics_non_finite_and_qa_veto_isolation(tmp_path: Path) -> None:
    from equity_valuation_risk.deep_research.qa import run_qa
    from equity_valuation_risk.forensics.engine.combos import compute_combo_score
    from equity_valuation_risk.forensics.engine.gate import is_cash_fortress
    from equity_valuation_risk.forensics.engine.peer_norm import _midrank_percentile
    from equity_valuation_risk.valuation.adapters.eastmoney_global_adapter import compute_fx_multiplier

    # inf FX rate must be ignored in favor of default finite rate
    mult = compute_fx_multiplier("USD", "CNY", fx_rates={"USD_CNY": float("inf")})
    assert math.isfinite(mult) and mult > 0

    # Forensics non-finite guards
    assert is_cash_fortress({"cash_to_short_debt": float("nan"), "debt_to_assets_pct": 10.0}) is False
    assert (
        is_cash_fortress(
            {"cash_to_short_debt": 8.0, "debt_to_assets_pct": 10.0, "goodwill_to_equity_pct": float("nan")}
        )
        is False
    )
    combo_score, _ = compute_combo_score({"a": 20.0, "b": float("nan")}, {})
    assert math.isfinite(combo_score) and combo_score == pytest.approx(20.0)
    assert math.isfinite(_midrank_percentile(10.0, [1.0, float("nan"), 10.0, 20.0]))

    # QA hard veto: corrupt valuation_v10_4_result.json must NOT skip moat/FQE hard veto!
    (tmp_path / "valuation_v10_4_result.json").write_text("{bad json", encoding="utf-8")
    (tmp_path / "subjective_thesis.json").write_text(
        json.dumps({"ic_recommendation": "BUY", "moat_strength": "none", "moat_trend": "narrowing"}),
        encoding="utf-8",
    )
    res = run_qa(tmp_path)
    issues = res.get("issues", [])
    assert any("护城河" in str(i.get("description", "")) or "moat" in str(i.get("description", "")).lower() for i in issues)


# ---------------------------------------------------------------------------
# Round 2: External Providers, PIT Dedup, Exporters & Watcher Fault Tolerance
# ---------------------------------------------------------------------------


def test_r2_tushare_provider_malformed_data_and_empty_trade_date() -> None:
    from equity_valuation_risk.providers.tushare_provider import TushareProvider

    # query_table must not crash when data is a list instead of dict
    tp = TushareProvider(token="dummy", post_json_fn=lambda url, payload: {"code": 0, "data": []})
    assert tp.query_table("daily_basic", {"ts_code": "600519.SH"}) == []


def test_r2_lixinger_provider_api_error_and_period_dedup() -> None:
    from equity_valuation_risk.providers.lixinger_provider import LixingerProvider

    lp_err = LixingerProvider(token="dummy", query_fn=lambda ep, p: {"code": 500, "message": "quota exceeded"})
    with pytest.raises(RuntimeError, match="quota exceeded"):
        lp_err._call("cn/company", {})

    # Duplicate period_end rows in fetch_ledger must be deduplicated keeping latest PIT announcement
    def _mock_query(ep: str, p: dict[str, Any]) -> dict[str, Any]:
        if ep == "cn/company":
            return {"code": 1, "data": [{"stockCode": "600519", "name": "贵州茅台", "fsType": "non_financial"}]}
        if ep.startswith("cn/company/fs/"):
            return {
                "code": 1,
                "data": [
                    {"date": "2024-12-31", "announcementDate": "2025-03-20", "q": {"ps": {"oi": {"t": 100.0}}}},
                    {"date": "2024-12-31", "announcementDate": "2025-04-02", "q": {"ps": {"oi": {"t": 120.0}}}},
                ],
            }
        return {"code": 1, "data": []}

    lp = LixingerProvider(token="dummy", query_fn=_mock_query)
    ledger = lp.fetch_ledger("600519.SH", as_of="2025-05-01")
    assert len(ledger["periods"]) == 1
    assert ledger["periods"][0]["revenue"] == pytest.approx(120.0)


def test_r2_eastmoney_company_type_and_fpe_restrictions_bool_string() -> None:
    from equity_valuation_risk.exporters.fpe_restrictions import export_fpe_trading_restrictions
    from equity_valuation_risk.providers.eastmoney_provider import EastMoneyProvider

    assert EastMoneyProvider._preferred_company_types("白酒", "贵州茅台")[0] == "4"
    assert EastMoneyProvider._preferred_company_types("银行", "招商银行")[0] == "3"

    # String "false" for is_blacklisted must NOT blacklist a PASS stock!
    out = export_fpe_trading_restrictions(
        [
            {
                "instrument_id": "CN:600519",
                "symbol": "600519.SH",
                "gate_action": "PASS",
                "is_blacklisted": "false",
                "max_weight_cap": 0.10,
            }
        ]
    )
    assert out["blacklist"] == []
    assert out["restrictions"][0]["is_blacklisted"] is False


def test_r2_capital_actions_dedup_and_iso_boundary() -> None:
    from equity_valuation_risk.providers.lixinger_capital_actions import (
        DividendRecord,
        EquityChangeRecord,
        ObservationStatus,
        align_dividends_by_fiscal_year,
        summarize_share_dilution,
    )

    divs = [
        DividendRecord(
            instrument_id="CN:600519",
            announcement_date="2025-03-30",
            fs_end_date="2024-12-31",
            known_at="2025-03-30T18:00:00+08:00",
            currency="CNY",
            dividend_per_share=25.0,
            dividend_per_share_status=ObservationStatus.REPORTED,
            dividend_amount=300e8,
            dividend_amount_status=ObservationStatus.REPORTED,
            annual_net_profit=700e8,
            payout_ratio=0.43,
            ex_date=None,
            payment_date=None,
        ),
        DividendRecord(
            instrument_id="CN:600519",
            announcement_date="2025-05-10",
            fs_end_date="2024-12-31",
            known_at="2025-05-10T18:00:00+08:00",
            currency="CNY",
            dividend_per_share=25.0,
            dividend_per_share_status=ObservationStatus.REPORTED,
            dividend_amount=300e8,
            dividend_amount_status=ObservationStatus.REPORTED,
            annual_net_profit=700e8,
            payout_ratio=0.43,
            ex_date="2025-06-20",
            payment_date="2025-06-20",
        ),
    ]
    aligned = align_dividends_by_fiscal_year(divs)
    # Must NOT double-count 300e8 + 300e8 = 600e8
    assert aligned[2024]["total_dividend_amount"] == pytest.approx(300e8)

    # ISO timestamp on boundary end_date must still be included
    eq = [
        EquityChangeRecord(
            instrument_id="CN:600519",
            effective_date="2024-01-01T00:00:00+08:00",
            declaration_date="2024-01-01",
            known_at="2024-01-01T00:00:00+08:00",
            change_reason="initial",
            capitalization=100.0,
            capitalization_status=ObservationStatus.REPORTED,
            outstanding_shares_a=100.0,
            limited_shares_a=0.0,
            outstanding_shares_h=0.0,
            capitalization_change_ratio=0.0,
        ),
        EquityChangeRecord(
            instrument_id="CN:600519",
            effective_date="2025-12-31T08:00:00+08:00",
            declaration_date="2025-12-31",
            known_at="2025-12-31T08:00:00+08:00",
            change_reason="buyback",
            capitalization=95.0,
            capitalization_status=ObservationStatus.REPORTED,
            outstanding_shares_a=95.0,
            limited_shares_a=0.0,
            outstanding_shares_h=0.0,
            capitalization_change_ratio=-0.05,
        ),
    ]
    summ = summarize_share_dilution(eq, "2024-01-01", "2025-12-31")
    assert summ["sample_count"] == 2
    assert summ["net_change_pct"] == pytest.approx(-0.05)


def test_r2_tushare_akshare_forecast_pit_before_dedup() -> None:
    from equity_valuation_risk.earnings.storage.tushare_akshare_provider import TushareAkshareProvider

    seen_ann_dates: list[str] = []

    class _FakePro:
        def forecast(self, period: str) -> pd.DataFrame:
            return pd.DataFrame(
                [
                    {"ts_code": "600519.SH", "ann_date": "20250110", "net_profit_min": 100.0, "net_profit_max": 120.0},
                    {"ts_code": "600519.SH", "ann_date": "20250220", "net_profit_min": 150.0, "net_profit_max": 160.0},
                ]
            )

    prov = TushareAkshareProvider.__new__(TushareAkshareProvider)
    prov.pro = _FakePro()
    prov._throttle = lambda: None  # type: ignore[method-assign]
    prov._next_trade_date = lambda d: (seen_ann_dates.append(d.isoformat()) or d)  # type: ignore[method-assign]
    prov._get_stock_daily = lambda ts, d: pd.DataFrame()  # type: ignore[method-assign]
    assert prov.fetch_forecast_batch("20241231", target_date=date(2025, 1, 15)) == []
    # Before fix, 20250220 won drop_duplicates and 20250110 was lost -> seen_ann_dates was empty!
    assert seen_ann_dates == ["2025-01-10"]


def test_r2_price_refresh_skips_corrupt_ledger_json(tmp_path: Path) -> None:
    from equity_valuation_risk.research.price_refresh import refresh_case_prices

    bad_dir = tmp_path / "BAD"
    bad_dir.mkdir()
    (bad_dir / "ledger.json").write_text("{corrupt", encoding="utf-8")
    res = refresh_case_prices([bad_dir], as_of="2026-06-01")
    assert len(res["skipped"]) == 1
    assert "corrupt ledger.json" in res["skipped"][0]["reason"]


# ---------------------------------------------------------------------------
# Round 3: Risk Monitor Engine, Portfolio Agg, State Store & Recurring Runner
# ---------------------------------------------------------------------------


def test_r3_evaluator_dsl_preserves_string_literals() -> None:
    from equity_valuation_risk.risk_monitor.engine.evaluator import normalize_dsl_to_python

    expr = 'status == "true!" && tag != "a||b" && !flag'
    py_expr = normalize_dsl_to_python(expr)
    assert '"true!"' in py_expr
    assert '"a||b"' in py_expr
    assert " and " in py_expr
    assert " not flag" in py_expr


def test_r3_portfolio_agg_zero_weight_and_empty_results_and_duplicate_holdings() -> None:
    from equity_valuation_risk.risk_monitor.engine.portfolio_agg import PortfolioAggregator, PortfolioHolding
    from equity_valuation_risk.risk_monitor.orchestrator.runner import parse_portfolio

    # Duplicate canonical tickers in parse_portfolio must aggregate weights & notionals
    raw = json.dumps(
        [
            {"security_id": "600519", "weight": 0.10, "notional_cny": 100_000.0},
            {"security_id": "600519.SH", "weight": 0.15, "notional_cny": 150_000.0},
        ]
    )
    holdings = parse_portfolio(raw)
    assert len(holdings) == 1
    assert holdings["600519.SH"].weight == pytest.approx(0.25)
    assert holdings["600519.SH"].notional_cny == pytest.approx(250_000.0)

    agg = PortfolioAggregator()
    # Zero total weight must return {} instead of fabricating 0.0 (quality="ok")
    assert (
        agg.compute_portfolio_features({"600519.SH": PortfolioHolding("600519.SH", 0.0, 0.0)}, {}, "2026-06-01") == {}
    )
    # Empty results must fail-closed to Watch, not Keep
    assert agg.recommend_security_action([]) == ("Watch", "low")


def test_r3_state_store_corrupt_date_and_preserve_last_triggered_at() -> None:
    from equity_valuation_risk.risk_monitor.engine.evaluator import RuleEvalResult
    from equity_valuation_risk.risk_monitor.engine.state_store import AlertStateStore

    store = AlertStateStore(":memory:")
    try:
        assert store.record_sustain_check("600519.SH", "R1", "c1", "2026-06-01", True) == 1
        # Corrupt date must NOT inflate streak to 2
        assert store.record_sustain_check("600519.SH", "R1", "c1", "not-a-date", True) == 1

        # Trigger alert, then resolve -> last_triggered_at must be preserved (not wiped to NULL)
        trig = RuleEvalResult(
            rule_id="R1",
            security_id="600519.SH",
            as_of_date="2026-06-01",
            risk_dimensions=["pledge"],
            rule_type="single_dimension",
            status="triggered",
            triggered=True,
            severity="high",
            confidence=0.9,
            thesis="t",
            trigger_logic="x > 1",
        )
        t0 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
        store.apply_evaluation(trig, now=t0)
        st1 = store.get_state("600519.SH", "R1")
        assert st1 is not None and st1["last_triggered_at"] is not None

        clr = RuleEvalResult(
            rule_id="R1",
            security_id="600519.SH",
            as_of_date="2026-06-02",
            risk_dimensions=["pledge"],
            rule_type="single_dimension",
            status="clear",
            triggered=False,
            severity="high",
            confidence=0.9,
            thesis="t",
            trigger_logic="x > 1",
        )
        t1 = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        store.apply_evaluation(clr, now=t1)
        st2 = store.get_state("600519.SH", "R1")
        assert st2 is not None and st2["last_triggered_at"] == st1["last_triggered_at"]
    finally:
        store.close()


def test_r3_recurring_observation_log_idempotent_same_day_rerun(tmp_path: Path) -> None:
    from equity_valuation_risk.deep_research.recurring_runner import _append_observation_log

    diff_res = {
        "curr_count": 5,
        "deteriorated_to_reduce_veto": [
            {"symbol": "600519.SH", "name": "贵州茅台", "prev_ks": "PASS", "curr_ks": "REDUCE", "curr_grade": "B"}
        ],
        "new_upside_triggers": [],
    }
    for _ in range(2):
        _append_observation_log(
            tmp_path,
            as_of="2026-06-01",
            diff_result=diff_res,
            summary_counts={"PASS": 4, "REDUCE": 1},
            live_prices_refreshed=5,
            interims_refreshed=1,
        )
    hist_lines = (tmp_path / "run_history.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(hist_lines) == 1
    obs_txt = (tmp_path / "observation_log.md").read_text(encoding="utf-8")
    assert obs_txt.count("## 2026-06-01") == 1


# ---------------------------------------------------------------------------
# AST CI Guard: No raw open(..., "w"/"a") on persistent reports/logs in hardened runners
# ---------------------------------------------------------------------------


def test_ast_guard_atomic_writes_in_runners_and_exporters() -> None:
    """Guard against regressing back to raw .open('w') / open(..., 'a') in hardened runners."""
    src_root = Path(__file__).resolve().parents[1] / "src" / "equity_valuation_risk"
    guarded_files = [
        src_root / "deep_research" / "recurring_runner.py",
        src_root / "valuation" / "reporting" / "batch_runner.py",
    ]
    for path in guarded_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                is_open = (isinstance(func, ast.Name) and func.id == "open") or (
                    isinstance(func, ast.Attribute) and func.attr == "open"
                )
                if not is_open:
                    continue
                mode_arg = None
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                    mode_arg = node.args[1].value
                for kw in node.keywords:
                    if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        mode_arg = kw.value.value
                if mode_arg and any(ch in mode_arg for ch in ("w", "a", "x")):
                    pytest.fail(
                        f"Non-atomic file write {mode_arg!r} found in {path.name}:{node.lineno}; "
                        "use atomic_write_text / atomic_write_json instead."
                    )


# ---------------------------------------------------------------------------
# Round 5 (Red-Team Patch Self-Audit): PIT NOTICE_DATE max, None-DPS dedup,
# strict 8-digit ann_date, and same-day alert-clear observation_log cleanup
# ---------------------------------------------------------------------------


def test_r5_eastmoney_notice_date_never_regresses_across_statements() -> None:
    from equity_valuation_risk.providers.eastmoney_provider import EastMoneyProvider
    from equity_valuation_risk.providers.cache import RateLimiter

    def _mock_get_json(url: str, params: dict[str, Any] | None) -> Any:
        if "CompanySurvey" in url:
            return {"jbzl": [{"SECURITY_NAME_ABBR": "测试公司", "EM2016": "制造业"}]}
        rname = (params or {}).get("reportName", "")
        if rname == "RPT_F10_FINANCE_GINCOME":
            return {
                "result": {
                    "data": [
                        {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-04-30", "TOTAL_OPERATE_INCOME": 500.0}
                    ]
                }
            }
        if rname == "RPT_F10_FINANCE_GBALANCE":
            return {
                "result": {
                    "data": [
                        {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-25", "TOTAL_ASSETS": 1000.0}
                    ]
                }
            }
        if rname == "RPT_F10_FINANCE_GCASHFLOW":
            return {"result": {"data": []}}
        return {"result": {"data": []}}

    em = EastMoneyProvider(get_json_fn=_mock_get_json, rate_limiter=RateLimiter(1000.0))
    # as_of=2025-04-15 is BEFORE income statement NOTICE_DATE=2025-04-30:
    # the 2025-04-30 income statement (revenue=500.0) must NOT leak into as_of=2025-04-15!
    ledger_before = em.fetch_ledger("600519.SH", as_of="2025-04-15")
    if ledger_before["periods"]:
        assert ledger_before["periods"][0]["revenue"] == 0.0
        assert ledger_before["periods"][0]["published_date"] == "2025-03-25"
    # as_of=2025-05-05 sees both statements; NOTICE_DATE must stay 2025-04-30 (never regressed to 2025-03-25)
    ledger_after = em.fetch_ledger("600519.SH", as_of="2025-05-05")
    assert len(ledger_after["periods"]) == 1
    assert ledger_after["periods"][0]["revenue"] == pytest.approx(500.0)
    assert ledger_after["periods"][0]["published_date"] == "2025-04-30"


def test_r5_capital_actions_none_dps_proposal_not_dropped() -> None:
    from equity_valuation_risk.providers.lixinger_capital_actions import (
        DividendRecord,
        ObservationStatus,
        align_dividends_by_fiscal_year,
    )

    divs = [
        DividendRecord(
            instrument_id="CN:600519",
            announcement_date="2025-03-30",
            fs_end_date="2024-12-31",
            known_at="2025-03-30T18:00:00+08:00",
            currency="CNY",
            dividend_per_share=None,
            dividend_per_share_status=ObservationStatus.NOT_DISCLOSED,
            dividend_amount=200e8,
            dividend_amount_status=ObservationStatus.REPORTED,
            annual_net_profit=700e8,
            payout_ratio=None,
            ex_date="2025-06-20",
            payment_date="2025-06-20",
        ),
        DividendRecord(
            instrument_id="CN:600519",
            announcement_date="2025-04-15",
            fs_end_date="2024-12-31",
            known_at="2025-04-15T18:00:00+08:00",
            currency="CNY",
            dividend_per_share=None,
            dividend_per_share_status=ObservationStatus.NOT_DISCLOSED,
            dividend_amount=50e8,
            dividend_amount_status=ObservationStatus.REPORTED,
            annual_net_profit=700e8,
            payout_ratio=None,
            ex_date=None,
            payment_date=None,
        ),
    ]
    aligned = align_dividends_by_fiscal_year(divs)
    assert aligned[2024]["total_dividend_amount"] == pytest.approx(250e8)


def test_r5_recurring_observation_log_clears_stale_section_on_clean_rerun(tmp_path: Path) -> None:
    from equity_valuation_risk.deep_research.recurring_runner import _append_observation_log

    dirty_diff = {
        "curr_count": 5,
        "deteriorated_to_reduce_veto": [
            {"symbol": "600519.SH", "name": "贵州茅台", "prev_ks": "PASS", "curr_ks": "REDUCE", "curr_grade": "B"}
        ],
        "new_upside_triggers": [],
    }
    clean_diff = {"curr_count": 5, "deteriorated_to_reduce_veto": [], "new_upside_triggers": []}
    _append_observation_log(
        tmp_path,
        as_of="2026-06-01",
        diff_result=dirty_diff,
        summary_counts={"PASS": 4, "REDUCE": 1},
        live_prices_refreshed=5,
        interims_refreshed=1,
    )
    assert "## 2026-06-01" in (tmp_path / "observation_log.md").read_text(encoding="utf-8")
    _append_observation_log(
        tmp_path,
        as_of="2026-06-01",
        diff_result=clean_diff,
        summary_counts={"PASS": 5, "REDUCE": 0},
        live_prices_refreshed=5,
        interims_refreshed=1,
    )
    assert "## 2026-06-01" not in (tmp_path / "observation_log.md").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Round 6 (Post-Main-Merge Deep Audit): Non-Dec FYE LTM, string NaN/inf in ledger,
# EastMoney PIT-before-merge, Tushare malformed pub_date, state_store mixed-ISO
# streak, and runner exception isolation schema keys
# ---------------------------------------------------------------------------


def test_r6_compute_ltm_flow_non_dec_fye_and_malformed_dates() -> None:
    from equity_valuation_risk.forensics.adapters.financial_fetcher import _compute_ltm, _compute_yoy_pct
    from equity_valuation_risk.valuation.adapters.data_builder import compute_ltm_flow

    # Non-12/31 FYE annual series (e.g., Sep FYE): must be labeled FY2025, not YTD
    sep_annual = [
        {"date": "2024-09-30", "revenue": 100.0},
        {"date": "2025-09-30", "revenue": 120.0},
    ]
    val, label = compute_ltm_flow(sep_annual, "revenue")
    assert val == pytest.approx(120.0)
    assert label == "FY2025"

    # Non-12/31 FYE quarterly series with fiscal_year_end_month=9: must NOT treat 12-31 as annual
    sep_q = [
        {"date": "2024-09-30", "revenue": 400.0},
        {"date": "2024-12-31", "revenue": 110.0},
        {"date": "2025-03-31", "revenue": 220.0},
        {"date": "2025-09-30", "revenue": 440.0},
        {"date": "2025-12-31", "revenue": 120.0},
        {"date": "2026-03-31", "revenue": 250.0},
    ]
    val_q, label_q = compute_ltm_flow(sep_q, "revenue", fiscal_year_end_month=9)
    # LTM = 250 + 440 - 220 = 470
    assert val_q == pytest.approx(470.0)
    assert label_q == "LTM (2026-03-31)"
    assert _compute_ltm(sep_q, "revenue", fiscal_year_end_month=9) == pytest.approx(470.0)

    # Malformed date & NaN values must not crash
    dirty = [{"date": "N/A", "revenue": 100.0}, {"date": "2025-12-31", "revenue": float("nan")}]
    assert compute_ltm_flow(dirty, "revenue") == (None, "MISSING")
    assert _compute_ltm(dirty, "revenue") is None
    assert _compute_yoy_pct(dirty, "revenue") is None


def test_r6_ledger_flags_string_nan_inf_as_non_finite() -> None:
    from equity_valuation_risk.core.ledger import FinancialPeriod

    fp = FinancialPeriod(
        report_period="2025-12-31",
        published_date="2026-04-15",
        known_at="2026-04-15T18:00:00+08:00",
        revenue="NaN",  # type: ignore[arg-type]
        ocf="inf",  # type: ignore[arg-type]
    )
    assert fp.revenue == 0.0
    assert fp.ocf == 0.0
    assert "revenue" in fp._sanitized_non_finite_fields
    assert "ocf" in fp._sanitized_non_finite_fields


def test_r6_observations_malformed_ingested_at_fail_closed() -> None:
    from equity_valuation_risk.core.observations import resolve_date_only_known_at

    assert resolve_date_only_known_at("2025-04-30", ingested_at="not-a-timestamp") is None


def test_r6_eastmoney_restatement_pit_filter_before_merge() -> None:
    from equity_valuation_risk.providers.cache import RateLimiter
    from equity_valuation_risk.providers.eastmoney_provider import EastMoneyProvider

    def _mock_get_json(url: str, params: dict[str, Any] | None) -> Any:
        if "CompanySurvey" in url:
            return {"jbzl": [{"SECURITY_NAME_ABBR": "测试公司", "EM2016": "制造业"}]}
        rname = (params or {}).get("reportName", "")
        if rname == "RPT_F10_FINANCE_GINCOME":
            return {
                "result": {
                    "data": [
                        {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-04-20", "TOTAL_OPERATE_INCOME": 400.0},
                        {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2026-04-25", "TOTAL_OPERATE_INCOME": 500.0},
                    ]
                }
            }
        return {"result": {"data": []}}

    em = EastMoneyProvider(get_json_fn=_mock_get_json, rate_limiter=RateLimiter(1000.0))
    # Querying at 2025-06-01 must keep the original 2025-04-20 filing (400.0), NOT drop it or leak 500.0!
    ledger_mid = em.fetch_ledger("600519.SH", as_of="2025-06-01")
    assert len(ledger_mid["periods"]) == 1
    assert ledger_mid["periods"][0]["revenue"] == pytest.approx(400.0)
    assert ledger_mid["periods"][0]["published_date"] == "2025-04-20"
    # Querying at 2026-05-01 sees the restated 500.0
    ledger_late = em.fetch_ledger("600519.SH", as_of="2026-05-01")
    assert len(ledger_late["periods"]) == 1
    assert ledger_late["periods"][0]["revenue"] == pytest.approx(500.0)


def test_r6_tushare_malformed_pub_date_fail_closed() -> None:
    from equity_valuation_risk.providers.tushare_provider import _pick_pit_revision

    rows = [
        {"end_date": "20241231", "ann_date": "00000000", "report_type": "1", "revenue": 999.0},
        {"end_date": "20241231", "ann_date": "2025-13-45", "report_type": "1", "revenue": 888.0},
        {"end_date": "20241231", "ann_date": "20250410", "report_type": "1", "revenue": 500.0},
    ]
    sel, _ = _pick_pit_revision(rows, "2025-04-20", strict_next_day_pit=True)
    assert "2024-12-31" in sel
    assert sel["2024-12-31"]["revenue"] == pytest.approx(500.0)


def test_r6_state_store_same_day_mixed_datetime_no_streak_inflation() -> None:
    from equity_valuation_risk.risk_monitor.engine.state_store import AlertStateStore

    store = AlertStateStore(":memory:")
    try:
        assert store.record_sustain_check("600519.SH", "R1", "c1", "2026-12-28", True) == 1
        assert store.record_sustain_check("600519.SH", "R1", "c1", "2026-12-28T15:30:00Z", True) == 1
        assert store.record_sustain_check("600519.SH", "R1", "c1", "2026-12-28", True) == 1
        assert store.record_sustain_check("600519.SH", "R1", "c1", "2026-12-29", True) == 2
    finally:
        store.close()
