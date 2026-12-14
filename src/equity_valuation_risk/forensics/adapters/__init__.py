"""Data adapters for Fundamental Forensics v2.0 (Lixinger OpenAPI + AkShare/EastMoney)."""

from .financial_fetcher import (
    ForensicsFinancialFetcher,
    assemble_forensics_input,
    merge_risk_monitor_signals,
    normalize_cn_symbol,
)

__all__ = [
    "ForensicsFinancialFetcher",
    "assemble_forensics_input",
    "merge_risk_monitor_signals",
    "normalize_cn_symbol",
]
