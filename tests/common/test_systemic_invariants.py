"""Systemic codebase invariants & anti-regression guardrails (Gate 2).

Automatically prevents entire classes of defects from ever re-entering the repo:
1. Every ``*safe_float*`` / ``*to_float*`` helper across all modules rejects ``bool``, ``NaN``, ``Inf``.
2. Every ``clamp`` helper across forensics / FQE / funnel never promotes ``NaN`` to upper bound ``hi``.
3. Zero bare ``except:`` clauses and zero non-binary ``open()`` without ``encoding=`` in ``src/``.
4. Core valuation / pipeline / snapshot diff / memo renderers remain RFC-8259 JSON safe under
   adversarial dirty inputs (``NaN``, ``Inf``, ``bool``, negative WACC, empty lists, future PIT).
"""
from __future__ import annotations

import ast
import importlib
import inspect
import json
import math
import pkgutil
import re
from pathlib import Path

import equity_valuation_risk


SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "equity_valuation_risk"


def test_invariant_all_float_helpers_reject_bool_nan_inf() -> None:
    """Every float coercion helper in src/ must reject bool, NaN, and Inf."""
    violations: list[str] = []
    for modinfo in pkgutil.walk_packages(
        equity_valuation_risk.__path__,
        prefix="equity_valuation_risk.",
    ):
        try:
            mod = importlib.import_module(modinfo.name)
        except Exception:
            continue
        for attr in dir(mod):
            if not any(
                k in attr.lower()
                for k in ("safe_float", "to_float", "as_float", "parse_float", "clean_float", "coerce_float")
            ):
                continue
            fn = getattr(mod, attr)
            if not callable(fn) or getattr(fn, "__module__", "") != modinfo.name:
                continue
            sig = inspect.signature(fn)
            if len(sig.parameters) < 1:
                continue
            try:
                if fn(True) == 1.0:
                    violations.append(f"{modinfo.name}.{attr}: bool True -> 1.0")
            except Exception:
                pass
            try:
                r_nan = fn(float("nan"))
                if isinstance(r_nan, float) and math.isnan(r_nan):
                    violations.append(f"{modinfo.name}.{attr}: NaN -> NaN")
            except Exception:
                pass
            try:
                r_inf = fn(float("inf"))
                if isinstance(r_inf, float) and math.isinf(r_inf):
                    violations.append(f"{modinfo.name}.{attr}: Inf -> Inf")
            except Exception:
                pass
    assert not violations, "Defective float helpers detected:\n" + "\n".join(violations)


def test_invariant_clamp_helpers_never_promote_nan_to_upper_bound() -> None:
    """Clamp helpers must return lower bound (never upper bound) when fed NaN."""
    from equity_valuation_risk.deep_research.fqe import _clamp as fqe_clamp
    from equity_valuation_risk.deep_research.multi_track_funnel import _clamp as mtf_clamp
    from equity_valuation_risk.forensics.engine.combos import _clamp as combo_clamp
    from equity_valuation_risk.forensics.engine.scoring import clamp as score_clamp

    for name, fn in (
        ("forensics.scoring.clamp", score_clamp),
        ("forensics.combos._clamp", combo_clamp),
        ("deep_research.fqe._clamp", fqe_clamp),
        ("deep_research.multi_track_funnel._clamp", mtf_clamp),
    ):
        assert fn(float("nan"), 0.0, 100.0) == 0.0, f"{name} promoted NaN!"


def test_invariant_no_bare_except_or_missing_utf8_encoding_in_src() -> None:
    """Enforce zero bare except: and explicit encoding= on all text open/read_text/write_text."""
    bare_excepts: list[str] = []
    missing_encoding: list[str] = []

    for path in sorted(SRC_ROOT.rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        rel = path.relative_to(SRC_ROOT.parent.parent)
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                bare_excepts.append(f"{rel}:{node.lineno}")
            if isinstance(node, ast.Call):
                fn = node.func
                is_open = (isinstance(fn, ast.Name) and fn.id == "open") or (
                    isinstance(fn, ast.Attribute) and fn.attr in ("open", "read_text", "write_text")
                )
                if not is_open:
                    continue
                kw_names = {kw.arg for kw in node.keywords}
                mode_str = ""
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                    mode_str = node.args[1].value
                for kw in node.keywords:
                    if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        mode_str = kw.value.value
                if "b" not in mode_str and "encoding" not in kw_names:
                    missing_encoding.append(f"{rel}:{node.lineno}")

    assert not bare_excepts, f"Bare except found: {bare_excepts}"
    assert not missing_encoding, f"Text file I/O missing encoding=: {missing_encoding}"


def test_invariant_adversarial_dirty_inputs_remain_rfc8259_json_and_pit_safe() -> None:
    """Adversarial NaN/Inf/bool/negative-WACC/future-PIT fuzz check across core engines."""
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod, MarketDataSnapshot
    from equity_valuation_risk.core.pipeline import evaluate_ledger
    from equity_valuation_risk.deep_research.snapshot_diff import compute_snapshot_diff
    from equity_valuation_risk.presentation.research_memo import render_research_memo
    from equity_valuation_risk.valuation.core import analytics, engine

    # 1. Core pipeline with NaN/Inf + future PIT period (must not leak future period or NaN)
    p_valid = FinancialPeriod(
        report_period="2024-12-31", published_date="2025-04-01", known_at="2025-04-01",
        revenue=1000.0, operating_profit=120.0, net_profit_parent=90.0, ocf=100.0, capex=20.0,
    )
    p_future = FinancialPeriod(
        report_period="2025-03-31", published_date="2025-05-10", known_at="2025-05-10",
        revenue=888888.0, operating_profit=444444.0, net_profit_parent=333333.0, ocf=333333.0,
    )
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:000001", symbol="000001.SZ", name="FuzzCo", market="CN",
        as_of="2025-05-01", periods=[p_valid, p_future],
        market_data=MarketDataSnapshot(as_of="2025-05-01", price=float("nan"), shares_outstanding=100.0, market_cap=float("nan")),
    )
    verdict = evaluate_ledger(ledger)
    raw_json = json.dumps(verdict.to_dict(), allow_nan=False, default=str)
    assert "888888" not in raw_json

    # 2. Valuation engine & analytics under negative WACC & NaN/Inf
    fin = {"revenue": 1000.0, "ebit": 150.0, "da": 50.0, "capex": 60.0, "nwc_change": 10.0}
    bs = {"cash": 200.0, "debt": 100.0, "minority_interest": 0.0, "preferred_equity": 0.0}
    dcf_bad = engine.calc_dcf(
        fin, bs,
        {"wacc": -1.5, "terminal_growth": -2.0, "tax_rate": 0.25, "years": 5, "revenue_growth": [0.1] * 5, "ebit_margin": [0.15] * 5},
        engine.Issues(),
    )
    json.dumps(dcf_bad, allow_nan=False)
    assert engine.compute_irr([-100.0, float("nan"), 120.0]) is None
    rdcf = analytics.calc_reverse_dcf(fin, bs, {"wacc": 0.1, "terminal_growth": 0.0}, 100.0, float("nan"), dcf_bad, engine.calc_dcf, engine.Issues)
    json.dumps(rdcf, allow_nan=False)

    # 3. Snapshot diff & research memo under NaN/Inf/bool
    diff = compute_snapshot_diff(
        [{"symbol": "000001.SZ", "market": "CN", "kill_switch": "PASS", "fqe_grade": "A", "upside_pct": float("nan")}],
        [{"symbol": "000001.SZ", "market": "CN", "kill_switch": "VETO", "fqe_grade": "D", "upside_pct": float("inf")}],
    )
    json.dumps(diff, allow_nan=False)

    memo = render_research_memo(
        manifest={"symbol": "000001.SZ", "name": "FuzzCo", "as_of": "2025-05-01"},
        valuation_summary={"market_outputs": {"current_price": 10.0, "target_price": float("nan"), "upside": float("inf")}},
    )
    assert re.search(r"\b(nan|inf)\b", memo.lower()) is None
