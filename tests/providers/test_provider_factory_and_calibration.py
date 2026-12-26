"""Tests for unified provider factory, doctor qdata entry, Tushare hardening, and base-rate calibration."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.core.expectations.base_rates import BaseRateTable
from equity_valuation_risk.providers.doctor import run_provider_doctor
from equity_valuation_risk.providers.factory import (
    build_ledger_provider,
    resolve_qdata_snapshot_dir,
)
from equity_valuation_risk.providers.qdata_provider import CompositeProvider, QDataProvider
from equity_valuation_risk.providers.tushare_provider import TushareProvider


def test_provider_factory_modes_and_doctor_qdata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    snap_root = tmp_path / "qdata_root"
    (snap_root / "snapshots").mkdir(parents=True)
    monkeypatch.delenv("EVR_QDATA_SNAPSHOT_DIR", raising=False)
    monkeypatch.delenv("QDATA_SNAPSHOT_DIR", raising=False)
    monkeypatch.setenv("QDATA_ROOT", str(snap_root))
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)

    assert resolve_qdata_snapshot_dir() == snap_root

    qd, qd_name = build_ledger_provider("qdata")
    assert isinstance(qd, QDataProvider)
    assert qd_name == "qdata"
    assert qd.snapshot_dir == snap_root

    ts, ts_name = build_ledger_provider("tushare", tushare_token="tok")
    assert isinstance(ts, TushareProvider)
    assert ts_name == "tushare"

    em, em_name = build_ledger_provider("eastmoney")
    assert em_name == "eastmoney"
    assert em is not None

    monkeypatch.setattr(QDataProvider, "is_available", property(lambda self: True))
    comp, comp_name = build_ledger_provider("auto", tushare_token="tok")
    assert isinstance(comp, CompositeProvider)
    assert comp_name == "qdata+tushare+eastmoney"

    doc = run_provider_doctor(check_network=False)
    by_name = {p.name: p for p in doc.providers}
    assert by_name["qdata"].configured is True


def test_qdata_root_precedence_and_legacy_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A lake can itself be named snapshots.
    root = tmp_path / "snapshots"
    manifests = root / "snapshots"
    manifests.mkdir(parents=True)
    monkeypatch.setenv("QDATA_ROOT", str(tmp_path / "other"))
    monkeypatch.setenv("QDATA_SNAPSHOT_DIR", str(manifests))
    monkeypatch.delenv("EVR_QDATA_SNAPSHOT_DIR", raising=False)
    assert resolve_qdata_snapshot_dir() == root
    monkeypatch.setenv("EVR_QDATA_SNAPSHOT_DIR", str(tmp_path / "evr"))
    assert resolve_qdata_snapshot_dir() == tmp_path / "evr"
    for supplied in (root, manifests):
        assert resolve_qdata_snapshot_dir(supplied) == root
        provider, _ = build_ledger_provider("qdata", qdata_snapshot_dir=supplied)
        assert provider.snapshot_dir == root
        assert QDataProvider(snapshot_dir=supplied).snapshot_dir == root


def test_tushare_provider_extracts_perpetual_bonds_cash_gap_and_unverified_gov_flag() -> None:
    def _post(_url: str, payload: dict[str, Any]) -> dict[str, Any]:
        api = payload["api_name"]
        if api == "stock_basic":
            return {
                "code": 0,
                "data": {"fields": ["ts_code", "name", "industry"], "items": [["600519.SH", "贵州茅台", "白酒"]]},
            }
        if api == "income":
            return {
                "code": 0,
                "data": {
                    "fields": ["end_date", "ann_date", "f_ann_date", "revenue", "operate_profit", "n_income_attr_p", "update_flag"],
                    "items": [["20251231", "20260401", "20260401", 1000.0, 400.0, 300.0, "0"]],
                },
            }
        if api == "balancesheet":
            return {
                "code": 0,
                "data": {
                    "fields": ["end_date", "ann_date", "f_ann_date", "money_cap", "oth_eqt_tools_p_shr", "total_assets", "total_liab", "total_hldr_eqy_exc_min_int", "update_flag"],
                    "items": [["20251231", "20260401", "20260401", 500.0, 80.0, 1200.0, 300.0, 900.0, "0"]],
                },
            }
        if api == "cashflow":
            return {
                "code": 0,
                "data": {
                    "fields": ["end_date", "ann_date", "f_ann_date", "n_cashflow_act", "c_cash_equ_end_period", "update_flag"],
                    "items": [["20251231", "20260401", "20260401", 320.0, 420.0, "0"]],
                },
            }
        return {"code": 0, "data": {"fields": [], "items": []}}

    tp = TushareProvider(token="dummy", post_json_fn=_post)
    ledger = tp.fetch_ledger("600519.SH", as_of="2026-04-15", lookback_years=2)
    p = ledger["periods"][0]
    assert p["perpetual_bonds"] == 80.0
    assert p["restricted_cash_gap"] == 80.0
    assert p["restricted_cash_ratio"] == pytest.approx(0.16, abs=1e-6)
    assert ledger["governance"]["inquiry_data_verified"] is False
    assert "inquiry_letters" in ledger["provenance"]["unverified_governance_fields"]


def test_base_rate_table_round_trip_and_calibration_script(tmp_path: Path) -> None:
    table = BaseRateTable()
    serialized = table.to_dict(metadata={"window_start": 2015, "window_end": 2025})
    json.dumps(serialized, allow_nan=False)
    rebuilt = BaseRateTable.from_dict(serialized)
    assert rebuilt.feasibility_probability(0.10, "白酒") == pytest.approx(
        table.feasibility_probability(0.10, "白酒"),
        rel=1e-9,
    )

    led_dir = tmp_path / "ledgers"
    led_dir.mkdir()
    for idx, growth in enumerate((1.0, 1.3, 1.6, 0.8)):
        is_st = idx == 3
        periods = [
            {
                "report_period": f"{yr}-12-31",
                "period_type": "FY",
                "ocf": 100.0 * (growth if yr >= 2023 else 1.0),
                "capex": 20.0,
                "net_profit_parent": 80.0 * (growth if yr >= 2023 else 1.0),
            }
            for yr in (2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025)
        ]
        (led_dir / f"co_{idx}.json").write_text(
            json.dumps(
                {
                    "symbol": f"60000{idx}.SH",
                    "name": "*ST样本" if is_st else f"样本{idx}",
                    "industry": "化学原料",
                    "governance": {"is_st": is_st},
                    "periods": periods,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    out_json = tmp_path / "calibrated_base_rates.json"
    subprocess.run(
        [
            sys.executable,
            "scripts/calibrate_base_rates.py",
            "--ledgers-dir",
            str(led_dir),
            "--horizon-years",
            "5",
            "--out",
            str(out_json),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert loaded["schema_version"] == "evr.base_rates/1.0"
    assert loaded["metadata"]["delisted_or_st_included"] is True
    assert loaded["metadata"]["total_firms"] == 4
    rebuilt_cal = BaseRateTable.from_dict(loaded)
    prob, n = rebuilt_cal.feasibility_probability(0.05, "化学原料")
    assert 0.0 <= prob <= 1.0
    assert n >= 2
