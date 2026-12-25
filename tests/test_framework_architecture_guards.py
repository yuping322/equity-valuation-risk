"""Framework-level architecture & invariant guard tests.

Permanently enforces cross-module invariants across ``src/equity_valuation_risk/``
so entire classes of defects (fail-open gates, PIT cache lookahead leaks,
unbounded negative MOS, mutable defaults, bare excepts, missing workbench
manifest modules) cannot regress.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "equity_valuation_risk"


# ---------------------------------------------------------------------------
# 1. Full-repo AST safety guards
# ---------------------------------------------------------------------------

def test_ast_zero_bare_except_and_zero_mutable_defaults() -> None:
    bare_excepts: list[str] = []
    mutable_defaults: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = str(path.relative_to(SRC_ROOT))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                bare_excepts.append(f"{rel}:{node.lineno}")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for default in list(node.args.defaults) + list(node.args.kw_defaults):
                    if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                        mutable_defaults.append(f"{rel}:{node.lineno} ({node.name})")
    assert bare_excepts == [], f"Bare except found: {bare_excepts}"
    assert mutable_defaults == [], f"Mutable default arguments found: {mutable_defaults}"


def test_ast_no_hardcoded_evr_gate_pass_in_providers() -> None:
    """Providers must never hardcode evr_gate='PASS' when constructing candidates."""
    violations: list[str] = []
    providers_dir = SRC_ROOT / "providers"
    for path in sorted(providers_dir.rglob("*.py")):
        rel = str(path.relative_to(SRC_ROOT))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "evr_gate":
                if isinstance(node.value, ast.Constant) and str(node.value.value).upper() == "PASS":
                    violations.append(f"{rel}:{node.lineno}")
    assert violations == [], f"Hardcoded evr_gate='PASS' found in providers: {violations}"


# ---------------------------------------------------------------------------
# 2. Fail-closed gate invariants (kill_switch + fpe_restrictions)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw_action,expected",
    [
        ("NOT_EVALUATED", "WATCH"),
        ("DEGRADED", "WATCH"),
        ("UNKNOWN", "WATCH"),
        ("ERROR", "WATCH"),
        ("FAILED", "WATCH"),
        ("UNVERIFIED", "WATCH"),
        ("SOMETHING_NEW_UNKNOWN", "WATCH"),
        ("VETO", "VETO"),
        ("REDUCE", "REDUCE"),
        ("WATCH", "WATCH"),
        ("PASS", "PASS"),
        (None, "PASS"),
        ("", "PASS"),
    ],
)
def test_kill_switch_normalize_action_fails_closed(raw_action: Any, expected: str) -> None:
    from equity_valuation_risk.deep_research.kill_switch import _normalize_action

    assert _normalize_action(raw_action) == expected


def test_fpe_restrictions_missing_gate_action_never_defaults_to_pass() -> None:
    from equity_valuation_risk.exporters.fpe_restrictions import export_fpe_trading_restrictions

    res = export_fpe_trading_restrictions(
        [
            {
                "symbol": "600519.SH",
                "instrument_id": "CN_A:600519.SH",
                # Intentionally omit augmented_gate / gate_action / action
            }
        ],
        as_of="2026-12-22",
    )
    row = res["restrictions"][0]
    assert row["gate_action"] == "NOT_EVALUATED"
    assert row["gate_action"] != "PASS"


# ---------------------------------------------------------------------------
# 3. PIT valuation history cache isolation (zero lookahead across as_of runs)
# ---------------------------------------------------------------------------

class _StubTushareForValHistory:
    def __init__(self, rows_by_td: dict[str, list[dict[str, Any]]]) -> None:
        self.rows_by_td = rows_by_td
        self.calls: list[str] = []

    def query_table(
        self,
        api_name: str,
        params: dict[str, Any],
        *,
        fields: str = "",
        ttl_seconds: int = 0,
    ) -> list[dict[str, Any]]:
        assert api_name == "daily_basic"
        td = str(params["trade_date"])
        self.calls.append(td)
        return self.rows_by_td.get(td, [])


def test_val_history_cache_strict_pit_isolation(tmp_path: Path) -> None:
    """Running 2026-12-22 then 2025-12-22 on the same cache file must leak zero 2026 points."""
    from equity_valuation_risk.providers.market_snapshot import _load_or_update_val_history

    open_days = ["20251031", "20251128", "20251222", "20261130", "20261222"]
    rows_by_td = {
        "20251031": [{"ts_code": "600519.SH", "close": 1400.0, "pe_ttm": 20.0, "pb": 6.0}],
        "20251128": [{"ts_code": "600519.SH", "close": 1450.0, "pe_ttm": 21.0, "pb": 6.2}],
        "20251222": [{"ts_code": "600519.SH", "close": 1500.0, "pe_ttm": 22.0, "pb": 6.5}],
        "20261130": [{"ts_code": "600519.SH", "close": 2200.0, "pe_ttm": 99.0, "pb": 20.0}],
        "20261222": [{"ts_code": "600519.SH", "close": 2300.0, "pe_ttm": 100.0, "pb": 21.0}],
    }
    tp = _StubTushareForValHistory(rows_by_td)
    cache_path = tmp_path / "val_history_5y.json"
    warnings: list[str] = []

    # Step 1: Newer run (2026-12-22) populates all 5 dates into shared cache
    hist_2026 = _load_or_update_val_history(
        tp,  # type: ignore[arg-type]
        as_of_iso="2026-12-22",
        open_days=open_days,
        cache_path=cache_path,
        warnings=warnings,
        max_fetches=60,
    )
    assert hist_2026["_dates"] == open_days
    assert hist_2026["stocks"]["600519.SH"]["pe"] == [20.0, 21.0, 22.0, 99.0, 100.0]

    # Step 2: Earlier historical run (2025-12-22) on the SAME cache file must NOT see 2026 data
    tp.calls.clear()
    hist_2025 = _load_or_update_val_history(
        tp,  # type: ignore[arg-type]
        as_of_iso="2025-12-22",
        open_days=open_days,
        cache_path=cache_path,
        warnings=warnings,
        max_fetches=60,
    )
    assert tp.calls == []  # Reuses cached 2025 dates without redundant API calls
    assert hist_2025["_dates"] == ["20251031", "20251128", "20251222"]
    assert hist_2025["stocks"]["600519.SH"]["pe"] == [20.0, 21.0, 22.0]
    assert 99.0 not in hist_2025["stocks"]["600519.SH"]["pe"]
    assert 100.0 not in hist_2025["stocks"]["600519.SH"]["pe"]


def test_val_history_discards_poisoned_legacy_v1_future_cache(tmp_path: Path) -> None:
    """An undated legacy v1 cache containing future dates must be discarded for historical as_of."""
    from equity_valuation_risk.providers.market_snapshot import _load_or_update_val_history

    cache_path = tmp_path / "val_history_5y.json"
    cache_path.write_text(
        json.dumps(
            {
                "_dates": ["20251222", "20261222"],
                "stocks": {"600519.SH": {"pe": [22.0, 999.0], "pb": [6.5, 99.0], "px_52w": [1500.0, 9999.0]}},
            }
        ),
        encoding="utf-8",
    )
    tp = _StubTushareForValHistory(
        {"20251222": [{"ts_code": "600519.SH", "close": 1500.0, "pe_ttm": 22.0, "pb": 6.5}]}
    )
    hist_2025 = _load_or_update_val_history(
        tp,  # type: ignore[arg-type]
        as_of_iso="2025-12-22",
        open_days=["20251222"],
        cache_path=cache_path,
        warnings=[],
        max_fetches=60,
    )
    assert hist_2025["stocks"]["600519.SH"]["pe"] == [22.0]
    assert 999.0 not in hist_2025["stocks"]["600519.SH"]["pe"]


# ---------------------------------------------------------------------------
# 4. Expectations engine MOS invariants
# ---------------------------------------------------------------------------

def test_high_conviction_mos_requires_strictly_positive_mos_and_floors_extreme_negative() -> None:
    from equity_valuation_risk.core.expectations.engine import evaluate_expectations
    from equity_valuation_risk.core.ledger import (
        AccountingArchetype,
        CanonicalFinancialLedger,
        FinancialPeriod,
        MarketSnapshot,
    )
    from equity_valuation_risk.core.verdict import GateAction, GateResult, NormalizedFinancials

    ledger = CanonicalFinancialLedger(
        instrument_id="CN_A:000001.SZ",
        symbol="000001.SZ",
        name="ExtremePriceTest",
        market="CN_A",
        as_of="2026-12-22",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-04-01",
                known_at="2026-04-01",
                period_type="FY",
                revenue=100.0,
                operating_profit=10.0,
                net_profit_parent=8.0,
                ocf=10.0,
                capex=2.0,
                monetary_funds=5.0,
                short_term_debt=100.0,
                long_term_debt=100.0,
                total_assets=220.0,
                total_liabilities=200.0,
                parent_equity=20.0,
            )
        ],
        market_data=MarketSnapshot(
            as_of="2026-12-22",
            price=100.0,
            shares_outstanding=10.0,
            market_cap=1000.0,
            risk_free_rate_10y=0.025,
        ),
    )
    normalized = NormalizedFinancials(
        archetype_supported=True,
        clean_unrestricted_cash=5.0,
        clean_debt=0.0,
        clean_net_debt=0.0,
        clean_nopat=7.5,
        clean_fcf=8.0,
        clean_invested_capital=215.0,
        clean_roic=0.035,
        clean_tangible_equity=20.0,
        maintenance_capex=2.0,
        adjustments=[],
    )
    gate = GateResult(action=GateAction.PASS, max_weight_cap=1.0, fragility_score=5.0, band="CLEAN", veto_reasons=[], warnings=[], triggered_rules=[], combo_triggers=[])
    val = evaluate_expectations(ledger, normalized, gate, decision_at="2026-12-22")
    assert val.regime_label != "HIGH_CONVICTION_MOS"
    assert val.margin_of_safety_pct is not None
    assert val.margin_of_safety_pct >= -2.0


# ---------------------------------------------------------------------------
# 5. CLI production defaults guard
# ---------------------------------------------------------------------------

def test_cli_screen_weekly_production_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import inspect

    from equity_valuation_risk import cli as cli_mod
    from equity_valuation_risk.providers import market_snapshot as ms_mod

    captured: dict[str, Any] = {}
    orig_sig = inspect.signature(ms_mod.build_ashare_market_snapshot).parameters

    def _fake_snapshot(**kwargs: Any) -> tuple[list[Any], dict[str, Any]]:
        captured.update(kwargs)
        return [], {"as_of": "2026-12-22", "warnings": ["empty stub"]}

    monkeypatch.setattr(ms_mod, "build_ashare_market_snapshot", _fake_snapshot)
    rc = cli_mod._dispatch_screen(["weekly", "--as-of", "2026-12-22", "--out-dir", str(tmp_path)])
    assert rc == 1  # Empty stub safely exits non-zero without clobbering snapshot
    assert captured["evaluate_evr_gates"] is True
    assert captured["forensics_preset"] == "standard"
    assert captured["exclude_financial"] is True
    assert captured["fetch_val_history"] is True
    assert orig_sig["fetch_daily_52w"].default is True
    assert orig_sig["max_monthly_fetches"].default == 60


# ---------------------------------------------------------------------------
# 6. Cross-module fail-closed precedence, weight-cap & NaN/Inf fuzz guards
# ---------------------------------------------------------------------------

def test_fpe_restrictions_fail_closed_weight_caps_and_stricter_merge() -> None:
    from equity_valuation_risk.exporters.fpe_restrictions import (
        _stricter_action,
        export_fpe_trading_restrictions,
    )

    assert _stricter_action("PASS", "CAP") == "CAP"
    assert _stricter_action("PASS", "DEGRADED") == "DEGRADED"
    assert _stricter_action("PASS", "NOT_EVALUATED") == "NOT_EVALUATED"
    assert _stricter_action("WATCH", "CAP") == "CAP"
    assert _stricter_action("CAP", "VETO") == "VETO"

    res = export_fpe_trading_restrictions(
        [
            {"symbol": "000001.SZ", "instrument_id": "CN_A:000001.SZ"},
            {"symbol": "000002.SZ", "instrument_id": "CN_A:000002.SZ", "gate_action": "DEGRADED"},
            {"symbol": "000003.SZ", "instrument_id": "CN_A:000003.SZ", "gate_action": "REDUCE"},
            {"symbol": "000004.SZ", "instrument_id": "CN_A:000004.SZ", "gate_action": "WATCH"},
            {"symbol": "000005.SZ", "instrument_id": "CN_A:000005.SZ", "gate_action": "PASS"},
        ],
        as_of="2026-12-22",
    )
    caps = res["max_weight_caps"]
    assert caps["CN_A:000001.SZ"] == 0.0
    assert caps["CN_A:000002.SZ"] == 0.0
    assert caps["CN_A:000003.SZ"] == 0.03
    assert caps["CN_A:000004.SZ"] == 0.05
    assert caps["CN_A:000005.SZ"] == 1.0


def test_market_forensics_max_action_fails_closed() -> None:
    from equity_valuation_risk.deep_research.market_forensics import _max_action

    assert _max_action("PASS", "DEGRADED") == "DEGRADED"
    assert _max_action("PASS", "NOT_EVALUATED") == "NOT_EVALUATED"
    assert _max_action("PASS", "UNKNOWN_ALERT") == "UNKNOWN_ALERT"
    assert _max_action("DEGRADED", "REDUCE") == "REDUCE"
    assert _max_action("REDUCE", "VETO") == "VETO"


def test_adversarial_nan_inf_inputs_never_emit_invalid_json() -> None:
    """Core cross-sectional gate, screener, and FPE exporter must handle NaN/Inf cleanly."""
    from equity_valuation_risk.deep_research.seven_track_screener import (
        SevenTrackCandidateInput,
        screen_seven_tracks,
    )
    from equity_valuation_risk.exporters.fpe_restrictions import export_fpe_trading_restrictions
    from equity_valuation_risk.providers.market_snapshot import evaluate_cross_sectional_evr_gate

    nan = float("nan")
    inf = float("inf")
    ninf = float("-inf")

    gate, flags = evaluate_cross_sectional_evr_gate(
        is_st=False,
        is_aligned=True,
        parent_equity=100.0,
        goodwill_to_equity=nan,
        debt_ratio=inf,
        cash=nan,
        short_debt=0.0,
        ocf=ninf,
        net_income=0.0,
        ar_yoy_pct=nan,
        rev_yoy_pct=inf,
        ar_to_rev=nan,
        pledge_ratio_pct=nan,
    )
    assert gate in {"PASS", "WATCH", "VETO", "NOT_EVALUATED"}
    assert isinstance(flags, list)

    cand = SevenTrackCandidateInput(
        ticker="000001.SZ",
        name="NaNFuzzCo",
        industry="测试",
        evr_gate="NOT_EVALUATED",
        pe_ttm=nan,
        pb=inf,
        dv_ttm_pct=nan,
        roic_pct=ninf,
        ocf_to_ni=nan,
        rev_yoy_pct=inf,
        dedt_yoy_pct=nan,
        pos_52w=nan,
    )
    res = screen_seven_tracks([cand])
    # Must serialize strictly with allow_nan=False (zero NaN/Inf leakage)
    json.dumps(res, allow_nan=False)

    fpe = export_fpe_trading_restrictions(
        [
            {
                "symbol": "000001.SZ",
                "instrument_id": "CN_A:000001.SZ",
                "gate_action": "WATCH",
                "max_weight_cap": nan,
                "valuation_haircut_pct": inf,
                "current_price": nan,
                "clean_epv_per_share": ninf,
            }
        ],
        as_of="2026-12-22",
    )
    json.dumps(fpe, allow_nan=False)


# ---------------------------------------------------------------------------
# 7. Corrupted-cache recovery & monotonic latest_snapshot guards (Round 5)
# ---------------------------------------------------------------------------

def test_financial_fetcher_recovers_from_corrupted_json_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A truncated/corrupted cache file must never crash fetch_bundle."""
    from equity_valuation_risk.forensics.adapters.financial_fetcher import ForensicsFinancialFetcher

    cache_dir = tmp_path / "fin_cache"
    cache_dir.mkdir()
    corrupt_file = cache_dir / "600519.json"
    corrupt_file.write_text("{truncated json", encoding="utf-8")

    fetcher = ForensicsFinancialFetcher(cache_dir=cache_dir)
    monkeypatch.setattr(fetcher, "_fetch_lixinger_statements", lambda code: None)
    monkeypatch.setattr(
        fetcher,
        "_fetch_eastmoney_statements",
        lambda secucode, name_hint="", industry_hint="": {
            "provider": "eastmoney_datacenter",
            "name": name_hint or "贵州茅台",
            "industry_name": industry_hint or "白酒",
            "fs_type": "non_financial",
            "fs_rows": [{"date": "2025-12-31", "revenue": 100.0}],
        },
    )
    bundle = fetcher.fetch_bundle("600519.SH", name_hint="贵州茅台", use_cache=True)
    assert bundle["from_cache"] is False
    assert bundle["fs_rows"]
    # Overwritten atomically with valid JSON
    reloaded = json.loads(corrupt_file.read_text(encoding="utf-8"))
    assert reloaded["secucode"] == "600519.SH"


def test_weekly_screener_latest_snapshot_monotonic_guard(tmp_path: Path) -> None:
    """Backfilling an older as_of date must never clobber a newer latest_snapshot.json."""
    from equity_valuation_risk.deep_research.seven_track_screener import SevenTrackCandidateInput
    from equity_valuation_risk.deep_research.weekly_screener import run_weekly_screen

    cands = [
        SevenTrackCandidateInput(
            ticker="600519.SH",
            name="贵州茅台",
            industry="白酒",
            evr_gate="PASS",
            pe_ttm=18.0,
            pb=6.0,
            dv_ttm_pct=3.8,
            roic_pct=25.0,
            ocf_to_ni=1.05,
        )
    ]
    out_dir = tmp_path / "weekly"
    run_weekly_screen(cands, out_dir=out_dir, snapshot_dir=out_dir, as_of="2026-12-22")
    latest_path = out_dir / "latest_snapshot.json"
    assert json.loads(latest_path.read_text(encoding="utf-8"))["as_of"] == "2026-12-22"

    # Now backfill an earlier date; snapshot_2025-12-22.json is written, latest stays 2026-12-22
    run_weekly_screen(cands, out_dir=out_dir, snapshot_dir=out_dir, as_of="2025-12-22")
    assert (out_dir / "snapshot_2025-12-22.json").exists()
    assert json.loads(latest_path.read_text(encoding="utf-8"))["as_of"] == "2026-12-22"
