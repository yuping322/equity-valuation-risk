"""Standalone multi-source fundamental data provider catalog and health check tool."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from equity_valuation_risk.common.lixinger_client import resolve_lixinger_token

ProbeFn = Callable[[str], tuple[bool, str]]


@dataclass(frozen=True)
class ProviderSpec:
    """Catalog metadata for a supported fundamental data provider."""

    name: str
    role: str
    markets: tuple[str, ...]
    env_var: str | None
    required_package: str | None
    is_primary: bool = False


PROVIDER_CATALOG: tuple[ProviderSpec, ...] = (
    ProviderSpec("qdata", "Local PIT snapshot store (quant-data-platform read-only)", ("CN",), "QDATA_ROOT", None, False),
    ProviderSpec("tushare", "A-share fundamentals, audit, valuation, dividends, pledges, buybacks, segments", ("CN",), "TUSHARE_TOKEN", "requests", True),
    ProviderSpec("lixinger", "A/HK/US fundamentals, segments, governance, announcements", ("CN", "HK", "US"), "LIXINGER_TOKEN", "requests", True),
    ProviderSpec("eastmoney", "A-share free fallback financial statements, inquiries, lockup unlocks", ("CN",), None, "requests", False),
    ProviderSpec("akshare", "Optional A-share supplementary data", ("CN",), None, "akshare", False),
    ProviderSpec("fmp", "Optional US financial statements", ("US",), "FMP_API_KEY", "requests", False),
    ProviderSpec("eodhd", "Optional global fundamental statements", ("US", "HK", "GLOBAL"), "EODHD_API_KEY", "requests", False),
    ProviderSpec("tavily", "Optional web-grounded evidence search for CPE", ("GLOBAL",), "TAVILY_API_KEY", "requests", False),
)


@dataclass(frozen=True)
class ProviderStatus:
    """Health check result for a single provider."""

    name: str
    role: str
    markets: tuple[str, ...]
    configured: bool
    package_installed: bool
    probe_checked: bool
    probe_ok: bool | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role,
            "markets": list(self.markets),
            "configured": self.configured,
            "package_installed": self.package_installed,
            "probe_checked": self.probe_checked,
            "probe_ok": self.probe_ok,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DoctorReport:
    """Aggregated provider health report."""

    check_network: bool
    providers: tuple[ProviderStatus, ...]

    @property
    def primary_ready(self) -> bool:
        primary_names = {spec.name for spec in PROVIDER_CATALOG if spec.is_primary}
        return any(
            p.configured and p.package_installed and (p.probe_ok is not False)
            for p in self.providers
            if p.name in primary_names
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_network": self.check_network,
            "primary_ready": self.primary_ready,
            "providers": [p.to_dict() for p in self.providers],
        }

    def format_markdown(self) -> str:
        lines = [
            "# Provider Doctor Report",
            "",
            "| Provider | Markets | Configured | Package | Probe | Detail |",
            "|---|---|---|---|---|---|",
        ]
        for p in self.providers:
            probe_str = "skipped" if not p.probe_checked else ("ok" if p.probe_ok else "failed")
            lines.append(
                f"| {p.name} | {','.join(p.markets)} | {p.configured} | {p.package_installed} | {probe_str} | {p.detail} |"
            )
        return "\n".join(lines)


def _is_package_installed(pkg: str | None) -> bool:
    if pkg is None:
        return True
    return importlib.util.find_spec(pkg) is not None


def _is_provider_configured(spec: ProviderSpec) -> bool:
    if spec.name == "qdata":
        from equity_valuation_risk.providers.factory import resolve_qdata_snapshot_dir

        return resolve_qdata_snapshot_dir() is not None
    if spec.name == "lixinger":
        return bool(resolve_lixinger_token())
    if spec.env_var is None:
        return True
    return bool(os.getenv(spec.env_var, "").strip())


def _default_probe_fn(provider_name: str) -> tuple[bool, str]:
    """Perform a lightweight live connectivity probe for a named provider."""
    if provider_name == "tushare":
        from equity_valuation_risk.providers.tushare_provider import TushareProvider

        tp = TushareProvider(timeout=8.0, retries=1)
        rows = tp.query_table(
            "trade_cal",
            {"exchange": "SSE", "start_date": "20260101", "end_date": "20260107", "limit": 1},
            fields="cal_date,is_open",
        )
        return (len(rows) > 0, f"ok ({len(rows)} rows)" if rows else "empty trade_cal response")

    if provider_name == "eastmoney":
        import requests

        url = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get"
            "?reportName=RPT_LICO_FN_CPD&columns=SECURITY_CODE&pageNumber=1&pageSize=1&source=WEB&client=WEB"
        )
        resp = requests.get(url, timeout=8.0)
        resp.raise_for_status()
        payload = resp.json()
        ok = bool((payload.get("result") or {}).get("data"))
        return (ok, "ok" if ok else "empty response")

    if provider_name == "akshare":
        import akshare as ak  # type: ignore[import-untyped]

        ver = getattr(ak, "__version__", "unknown")
        return (True, f"installed (akshare {ver})")

    if provider_name == "lixinger":
        from equity_valuation_risk.common.lixinger_client import query_json

        lx_resp = query_json("cn/company", {"stockCodes": ["600519"]}, timeout=8.0)
        data = lx_resp.get("data") if isinstance(lx_resp, dict) else None
        ok = isinstance(data, list) and len(data) > 0
        return (ok, "ok" if ok else "empty response")

    return (False, f"no built-in probe for {provider_name}")


def run_provider_doctor(
    *,
    check_network: bool = False,
    probe_fn: ProbeFn | None = None,
) -> DoctorReport:
    """Inspect local configuration, packages, and optional live probes for all providers."""
    eff_probe_fn = probe_fn if probe_fn is not None else (_default_probe_fn if check_network else None)
    statuses: list[ProviderStatus] = []
    for spec in PROVIDER_CATALOG:
        configured = _is_provider_configured(spec)
        pkg_ok = _is_package_installed(spec.required_package)
        probe_checked = False
        probe_ok: bool | None = None
        detail = "ready" if (configured and pkg_ok) else "missing_config_or_package"

        if check_network and eff_probe_fn is not None and configured and pkg_ok:
            probe_checked = True
            try:
                ok, msg = eff_probe_fn(spec.name)
                probe_ok = bool(ok)
                detail = msg
            except Exception as exc:  # noqa: BLE001
                probe_ok = False
                detail = f"probe_error: {exc}"

        statuses.append(
            ProviderStatus(
                name=spec.name,
                role=spec.role,
                markets=spec.markets,
                configured=configured,
                package_installed=pkg_ok,
                probe_checked=probe_checked,
                probe_ok=probe_ok,
                detail=detail,
            )
        )
    return DoctorReport(check_network=check_network, providers=tuple(statuses))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fundamental data provider diagnostics")
    parser.add_argument("--network", action="store_true", help="Enable live network connectivity probes")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    report = run_provider_doctor(check_network=args.network)
    if args.as_json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(report.format_markdown())
    return 0 if report.primary_ready else 1


__all__ = [
    "PROVIDER_CATALOG",
    "DoctorReport",
    "ProviderSpec",
    "ProviderStatus",
    "main",
    "run_provider_doctor",
]
