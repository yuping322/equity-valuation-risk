"""Unified DataProvider factory resolving QData, Tushare, EastMoney, and Composite fallback."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .eastmoney_provider import EastMoneyProvider
from .qdata_provider import CompositeProvider, QDataProvider
from .tushare_provider import TushareProvider


def resolve_qdata_snapshot_dir(explicit_dir: str | Path | None = None) -> Path | None:
    """Resolve an existing or configured ``qdata`` snapshot directory path."""
    candidates: list[str | Path] = []
    if explicit_dir is not None and str(explicit_dir).strip():
        candidates.append(explicit_dir)
    for env_key in ("EVR_QDATA_SNAPSHOT_DIR", "QDATA_SNAPSHOT_DIR", "QDATA_ROOT"):
        val = os.getenv(env_key, "").strip()
        if val:
            candidates.append(val)

    for raw in candidates:
        p = Path(raw).expanduser()
        if not str(p):
            continue
        snap_sub = p / "snapshots"
        if snap_sub.is_dir():
            return snap_sub
        if p.exists():
            return p
        return p
    return None


def build_ledger_provider(
    provider: str = "auto",
    *,
    qdata_snapshot_dir: str | Path | None = None,
    qdata_snapshot_id: str = "latest",
    tushare_token: str | None = None,
    strict_next_day_pit: bool = False,
) -> tuple[Any, str]:
    """Instantiate a ledger provider and descriptive label for CLI/watcher callers."""
    mode = str(provider or "auto").strip().lower()
    eff_qdata_dir = resolve_qdata_snapshot_dir(qdata_snapshot_dir)
    eff_token = (
        tushare_token.strip()
        if tushare_token is not None
        else os.getenv("TUSHARE_TOKEN", "").strip()
    )

    if mode == "qdata":
        return (
            QDataProvider(
                snapshot_dir=eff_qdata_dir,
                snapshot_id=qdata_snapshot_id,
                strict_next_day_pit=strict_next_day_pit,
            ),
            "qdata",
        )
    if mode == "tushare":
        return (
            TushareProvider(
                token=eff_token or None,
                strict_next_day_pit=strict_next_day_pit,
            ),
            "tushare",
        )
    if mode == "eastmoney":
        return (
            EastMoneyProvider(strict_next_day_pit=strict_next_day_pit),
            "eastmoney",
        )
    if mode not in {"auto", "composite"}:
        raise ValueError(
            f"Unsupported provider mode {provider!r}; "
            "expected 'auto', 'composite', 'qdata', 'tushare', or 'eastmoney'."
        )

    chain: list[tuple[str, Any]] = []
    if eff_qdata_dir is not None:
        qd = QDataProvider(
            snapshot_dir=eff_qdata_dir,
            snapshot_id=qdata_snapshot_id,
            strict_next_day_pit=strict_next_day_pit,
        )
        if qd.is_available:
            chain.append(("qdata", qd))

    if eff_token:
        ts = TushareProvider(
            token=eff_token,
            strict_next_day_pit=strict_next_day_pit,
        )
        if getattr(ts, "is_available", True):
            chain.append(("tushare", ts))

    em = EastMoneyProvider(strict_next_day_pit=strict_next_day_pit)
    chain.append(("eastmoney", em))

    if len(chain) == 1:
        return chain[0][1], chain[0][0]

    # Nest right-to-left so priority order is preserved: qdata -> tushare -> eastmoney
    acc_name, acc_prov = chain[-1]
    for name, prov in reversed(chain[:-1]):
        acc_prov = CompositeProvider(prov, acc_prov)
        acc_name = f"{name}+{acc_name}"
    return acc_prov, acc_name


__all__ = [
    "build_ledger_provider",
    "resolve_qdata_snapshot_dir",
]
