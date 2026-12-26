"""Tests for M1/M2 presentation layer (Markdown & charts) and FPE exporters."""

from __future__ import annotations

import builtins
import csv
import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.exporters import (
    SCHEMA_VERSION,
    export_fpe_trading_restrictions,
    write_fpe_restrictions_json,
    write_fpe_restrictions_table,
)
from equity_valuation_risk.exporters import fpe_restrictions as fpe_mod
from equity_valuation_risk.presentation import (
    plot_accounting_bridge,
    plot_expectations_margin,
    render_verdict_markdown,
)


@dataclass
class _StubVerdictObject:
    """Minimal FundamentalVerdict-like object exposing .to_dict()."""

    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return dict(self.payload)


def _sample_verdict_pass() -> dict[str, Any]:
    return {
        "symbol": "600519.SH",
        "name": "Kweichow Moutai",
        "instrument_id": "CN_A:600519.SH",
        "as_of": "2026-12-14",
        "archetype": "QUALITY_COMPOUNDER",
        "deterministic_hash": "a1b2c3d4e5f60001",
        "gate": {
            "quant_only_gate": "PASS",
            "augmented_gate": "CAP",
            "max_weight_cap": 0.05,
            "fragility_score": 28.5,
            "veto_reasons": [],
            "combo_triggers": ["CHANNEL_INVENTORY_WATCH"],
        },
        "accounting_audit": [
            {
                "slot": "operating_earnings",
                "line_item": "Reported EBIT",
                "raw_value": 1000.0,
                "adjustment_amount": -45.0,
                "clean_value": 955.0,
                "source": "Annual Report Note 14",
                "overridden_heuristic": True,
                "rationale": "Removed non-recurring government subsidy | one-off gain",
            },
            {
                "slot": "maintenance_capex",
                "line_item": "Capital Expenditure",
                "raw_value": 120.0,
                "adjustment_amount": 30.0,
                "clean_value": 150.0,
                "source": "5Y Depreciation Heuristic",
                "overridden_heuristic": False,
                "rationale": "Normalized maintenance capex to 5Y average D&A",
            },
        ],
        "expectations": {
            "current_price": 1520.0,
            "clean_asset_floor": 410.0,
            "clean_epv_floor": 1350.0,
            "epv_wacc_band": {
                "epv_low": 1180.0,
                "epv_mid": 1350.0,
                "epv_high": 1560.0,
                "wacc_low": 0.075,
                "wacc_high": 0.095,
            },
            "implied_5y_fcf_cagr": 0.0825,
            "base_rate_feasibility": 0.62,
            "regime_label": "REASONABLE_GROWTH",
        },
    }


def _sample_verdict_veto() -> dict[str, Any]:
    return {
        "symbol": "000999.SZ",
        "name": "Distressed Holdings",
        "instrument_id": "CN_A:000999.SZ",
        "as_of": "2026-12-14",
        "archetype": "CAPITAL_INTENSIVE_CYCLICAL",
        "deterministic_hash": "deadbeef99990002",
        "quant_only_gate": "WATCH",
        "augmented_gate": "VETO",
        "max_weight_cap": 0.0,
        "fragility_score": 88.0,
        "veto_reasons": ["AUDIT_QUALIFICATION", "PLEDGE_RATIO_EXTREME"],
        "combo_triggers": ["ACCRUALS_HIGH + CFO_NEGATIVE"],
        "accounting_audit": [],
        "current_price": 12.5,
        "clean_asset_floor": 4.2,
        "clean_epv_floor": 3.0,
        "implied_5y_fcf_cagr": 0.34,
        "base_rate_feasibility": 0.04,
        "regime_label": "SPECULATIVE_BUBBLE",
    }


class TestMarkdownReport:
    def test_render_verdict_markdown_from_dict_and_object(self) -> None:
        raw = _sample_verdict_pass()
        md_from_dict = render_verdict_markdown(raw)
        md_from_obj = render_verdict_markdown(_StubVerdictObject(raw))
        assert md_from_dict == md_from_obj

        # Header
        assert "# Fundamental Verdict: 600519.SH — Kweichow Moutai" in md_from_dict
        assert "CN_A:600519.SH" in md_from_dict
        assert "2026-12-14" in md_from_dict
        assert "QUALITY_COMPOUNDER" in md_from_dict
        assert "a1b2c3d4e5f60001" in md_from_dict

        # Survival & Governance Gate table (side-by-side quant_only vs augmented)
        assert "## Survival & Governance Gate" in md_from_dict
        assert "| Quant-Only Gate | Augmented Gate | Max Weight Cap | Fragility Score |" in md_from_dict
        assert "| `PASS` | `CAP` | 5.00% | 28.50 |" in md_from_dict
        assert "CHANNEL_INVENTORY_WATCH" in md_from_dict

        # Forensic Accounting Reconciliation Waterfall table
        assert "## Forensic Accounting Reconciliation Waterfall" in md_from_dict
        assert "operating_earnings" in md_from_dict
        assert "Reported EBIT" in md_from_dict
        assert "1,000.00" in md_from_dict
        assert "-45.00" in md_from_dict
        assert "955.00" in md_from_dict
        assert "Annual Report Note 14" in md_from_dict
        assert "Yes" in md_from_dict
        # Pipe inside rationale is escaped
        assert "subsidy \\| one-off gain" in md_from_dict

        # Expectations & Floor Valuation section
        assert "## Expectations & Floor Valuation" in md_from_dict
        assert "Clean Asset Floor" in md_from_dict
        assert "410.00" in md_from_dict
        assert "Clean EPV Floor" in md_from_dict
        assert "1,350.00" in md_from_dict
        assert "1,180.00 / 1,350.00 / 1,560.00" in md_from_dict
        assert "8.25%" in md_from_dict
        assert "Base-Rate Feasibility P(g >= g_implied)" in md_from_dict
        assert "62.0%" in md_from_dict
        assert "REASONABLE_GROWTH" in md_from_dict

    def test_render_verdict_markdown_empty_adjustments_and_veto(self) -> None:
        md = render_verdict_markdown(_sample_verdict_veto())
        assert "| `WATCH` | `VETO` | 0.00% | 88.00 |" in md
        assert "AUDIT_QUALIFICATION, PLEDGE_RATIO_EXTREME" in md
        assert "ACCRUALS_HIGH + CFO_NEGATIVE" in md
        assert "_No forensic accounting adjustments recorded._" in md
        assert "SPECULATIVE_BUBBLE" in md


class TestCharts:
    def test_lazy_import_does_not_load_matplotlib_on_module_import(self) -> None:
        code = (
            "import sys; "
            "import equity_valuation_risk.presentation.charts; "
            "assert 'matplotlib' not in sys.modules, 'matplotlib eagerly imported'"
        )
        src_dir = str(Path(__file__).resolve().parents[2] / "src")
        env = dict(os.environ)
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        assert proc.returncode == 0, proc.stderr

    def test_missing_matplotlib_raises_helpful_import_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        real_import = builtins.__import__

        def _blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "matplotlib" or name.startswith("matplotlib."):
                raise ImportError("No module named 'matplotlib'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _blocked_import)
        with pytest.raises(ImportError, match=r"\[charts\]"):
            plot_accounting_bridge(_sample_verdict_pass(), tmp_path / "bridge.png")
        with pytest.raises(ImportError, match=r"\[charts\]"):
            plot_expectations_margin(_sample_verdict_pass(), tmp_path / "margin.png")

    @pytest.mark.skipif(
        importlib.util.find_spec("matplotlib") is None,
        reason="matplotlib optional extra [charts] not installed",
    )
    def test_plot_accounting_bridge_and_expectations_margin(self, tmp_path: Path) -> None:
        bridge_path = plot_accounting_bridge(
            _StubVerdictObject(_sample_verdict_pass()),
            tmp_path / "charts" / "accounting_bridge.png",
        )
        assert bridge_path.exists()
        assert bridge_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"

        empty_bridge = plot_accounting_bridge(
            _sample_verdict_veto(),
            tmp_path / "charts" / "empty_bridge.png",
        )
        assert empty_bridge.exists()
        assert empty_bridge.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"

        margin_path = plot_expectations_margin(
            _sample_verdict_pass(),
            tmp_path / "charts" / "expectations_margin.png",
        )
        assert margin_path.exists()
        assert margin_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


class TestFpeRestrictionsExporter:
    def test_export_contract_and_deterministic_hash(self) -> None:
        v1 = _StubVerdictObject(_sample_verdict_pass())
        v2 = _sample_verdict_veto()

        res_a = export_fpe_trading_restrictions([v1, v2], as_of="2026-12-14")
        res_b = export_fpe_trading_restrictions([v2, v1], as_of="2026-12-14")

        assert res_a["schema_version"] == SCHEMA_VERSION == "fpe_trading_restrictions/1.0"
        assert res_a["as_of"] == "2026-12-14"
        assert res_a["generated_at"].endswith("Z")
        assert res_a["blacklist"] == ["CN_A:000999.SZ"]
        assert res_a["max_weight_caps"] == {
            "CN_A:000999.SZ": 0.0,
            "CN_A:600519.SH": 0.05,
        }
        # Veto gets 100.0 haircut; Moutai (1520 vs 1350 EPV) gets ~11.18% haircut
        assert res_a["valuation_haircuts_pct"]["CN_A:000999.SZ"] == 100.0
        assert res_a["valuation_haircuts_pct"]["CN_A:600519.SH"] == pytest.approx(11.18, abs=0.01)

        assert len(res_a["restrictions"]) == 2
        first, second = res_a["restrictions"]
        assert first["instrument_id"] == "CN_A:000999.SZ"
        assert first["gate_action"] == "VETO"
        assert first["quant_only_action"] == "WATCH"
        assert first["is_blacklisted"] is True
        assert first["max_weight_cap"] == 0.0
        assert first["regime_label"] == "SPECULATIVE_BUBBLE"
        assert first["veto_reasons"] == ["AUDIT_QUALIFICATION", "PLEDGE_RATIO_EXTREME"]
        assert first["verdict_hash"] == "deadbeef99990002"

        assert second["instrument_id"] == "CN_A:600519.SH"
        assert second["gate_action"] == "CAP"
        assert second["quant_only_action"] == "PASS"
        assert second["is_blacklisted"] is False
        assert second["max_weight_cap"] == 0.05
        assert second["verdict_hash"] == "a1b2c3d4e5f60001"

        # Deterministic hash is order-independent and 64-char SHA-256 hex
        assert len(res_a["deterministic_hash"]) == 64
        assert res_a["deterministic_hash"] == res_b["deterministic_hash"]

    def test_write_fpe_restrictions_json(self, tmp_path: Path) -> None:
        out = write_fpe_restrictions_json(
            [_sample_verdict_pass(), _sample_verdict_veto()],
            tmp_path / "out" / "fpe_restrictions.json",
            as_of="2026-12-14",
        )
        assert out.exists()
        loaded = json.loads(out.read_text(encoding="utf-8"))
        assert loaded["schema_version"] == "fpe_trading_restrictions/1.0"
        assert loaded["blacklist"] == ["CN_A:000999.SZ"]
        assert len(loaded["deterministic_hash"]) == 64

    def test_write_fpe_restrictions_table_csv(self, tmp_path: Path) -> None:
        out = write_fpe_restrictions_table(
            [_sample_verdict_pass(), _sample_verdict_veto()],
            tmp_path / "fpe_restrictions.csv",
            as_of="2026-12-14",
        )
        assert out.exists()
        assert out.suffix == ".csv"
        with out.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 2
        assert rows[0]["instrument_id"] == "CN_A:000999.SZ"
        assert rows[0]["is_blacklisted"] == "True"
        assert "AUDIT_QUALIFICATION; PLEDGE_RATIO_EXTREME" == rows[0]["veto_reasons"]
        assert rows[1]["instrument_id"] == "CN_A:600519.SH"
        assert rows[1]["gate_action"] == "CAP"

    @pytest.mark.skipif(
        importlib.util.find_spec("pyarrow") is None
        and importlib.util.find_spec("fastparquet") is None,
        reason="No parquet engine installed",
    )
    def test_write_fpe_restrictions_table_parquet(self, tmp_path: Path) -> None:
        import pandas as pd

        out = write_fpe_restrictions_table(
            [_sample_verdict_pass(), _sample_verdict_veto()],
            tmp_path / "fpe_restrictions.parquet",
            as_of="2026-12-14",
        )
        assert out.exists()
        assert out.suffix == ".parquet"
        df = pd.read_parquet(out)
        assert len(df) == 2
        assert list(df["instrument_id"]) == ["CN_A:000999.SZ", "CN_A:600519.SH"]
        assert bool(df.loc[0, "is_blacklisted"]) is True

    def test_write_fpe_restrictions_table_parquet_fallback_to_csv(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(fpe_mod, "_has_parquet_engine", lambda: False)
        out = write_fpe_restrictions_table(
            [_sample_verdict_pass(), _sample_verdict_veto()],
            tmp_path / "fpe_restrictions.parquet",
            as_of="2026-12-14",
        )
        assert out.exists()
        assert out.suffix == ".csv"
        with out.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 2

    def test_export_fpe_trading_restrictions_v2_contract_and_cli(self, tmp_path: Path) -> None:
        import subprocess
        import sys
        from datetime import datetime

        from equity_valuation_risk.exporters.fpe_restrictions import (
            FPE_V2_SCHEMA_VERSION,
            export_fpe_trading_restrictions_v2,
            write_fpe_restrictions_v2_json,
        )

        verdicts = [
            _sample_verdict_pass(),
            _sample_verdict_veto(),
            {"symbol": "000001.SZ", "instrument_id": "CN_A:000001.SZ"},  # missing gate -> fail-closed
        ]
        payload = export_fpe_trading_restrictions_v2(
            verdicts,
            as_of="2026-12-14",
            known_at="2026-12-14T16:00:00+08:00",
        )
        json.dumps(payload, allow_nan=False)
        assert payload["schema_version"] == FPE_V2_SCHEMA_VERSION == "trading_restrictions/2.0"
        assert datetime.fromisoformat(payload["as_of"].replace("Z", "+00:00")).tzinfo is not None
        assert datetime.fromisoformat(payload["known_at"].replace("Z", "+00:00")).tzinfo is not None

        by_sym = {row["symbol"]: row for row in payload["per_symbol"]}
        assert by_sym["000999.SZ"]["no_buy"] is True
        assert by_sym["000999.SZ"]["no_sell"] is False
        assert by_sym["000001.SZ"]["no_buy"] is True  # fail-closed NOT_EVALUATED
        assert by_sym["600519.SH"]["no_buy"] is False
        assert payload["extensions"]["evr_schema_version"] == "fpe_trading_restrictions/1.0"
        assert len(payload["extensions"]["deterministic_hash"]) == 64

        out_path = tmp_path / "restrictions_v2.json"
        write_fpe_restrictions_v2_json(verdicts, out_path, as_of="2026-12-14")
        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        assert loaded["schema_version"] == "trading_restrictions/2.0"

        in_path = tmp_path / "verdicts.json"
        in_path.write_text(json.dumps(verdicts, ensure_ascii=False), encoding="utf-8")
        cli_out = tmp_path / "cli_v2.json"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "equity_valuation_risk.cli",
                "export-fpe",
                "--input",
                str(in_path),
                "--out",
                str(cli_out),
                "--format",
                "fpe_v2",
                "--as-of",
                "2026-12-14",
                "--known-at",
                "2026-12-14T16:30:00+08:00",
            ],
            check=True,
        )
        cli_loaded = json.loads(cli_out.read_text(encoding="utf-8"))
        assert cli_loaded["schema_version"] == "trading_restrictions/2.0"
        assert cli_loaded["known_at"] == "2026-12-14T16:30:00+08:00"

