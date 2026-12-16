"""Unit tests for standalone multi-source provider doctor tool."""

from __future__ import annotations

import json

import pytest

from equity_valuation_risk.providers.doctor import main, run_provider_doctor


def test_doctor_offline_makes_zero_network_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIXINGER_TOKEN", "dummy_token")
    called: list[str] = []

    def _probe(name: str) -> tuple[bool, str]:
        called.append(name)
        return (True, "ok")

    report = run_provider_doctor(check_network=False, probe_fn=_probe)
    assert called == []
    assert report.primary_ready is True
    md = report.format_markdown()
    assert "| lixinger |" in md
    json.dumps(report.to_dict(), allow_nan=False)


def test_doctor_with_mocked_probe_and_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LIXINGER_TOKEN", "dummy_token")

    def _probe(name: str) -> tuple[bool, str]:
        if name == "lixinger":
            return (True, "latency=42ms")
        return (False, "timeout")

    report = run_provider_doctor(check_network=True, probe_fn=_probe)
    by_name = {p.name: p for p in report.providers}
    assert by_name["lixinger"].probe_checked is True
    assert by_name["lixinger"].probe_ok is True

    exit_code = main(["--json"])
    assert exit_code == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["primary_ready"] is True
