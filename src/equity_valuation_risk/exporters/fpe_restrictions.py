"""Factor-Portfolio-Engine (FPE) TradingRestrictions exporter.

Transforms one or more ``FundamentalVerdict`` payloads (or their ``.to_dict()``
representations) into the ``fpe_trading_restrictions/1.0`` contract, JSON files,
and Parquet/CSV tables. Completely decoupled from ``core/`` internals.
"""

from __future__ import annotations

import csv
import io
import dataclasses
import hashlib
import importlib.util
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from equity_valuation_risk.common.numerics import atomic_write_json, atomic_write_text

SCHEMA_VERSION = "fpe_trading_restrictions/1.0"

_BLACKLIST_ACTIONS = frozenset(
    {"VETO", "HARD_VETO", "BLACKLIST", "REJECT", "BLOCK", "EXCLUDE"}
)

_TABLE_COLUMNS = [
    "instrument_id",
    "symbol",
    "as_of",
    "gate_action",
    "quant_only_action",
    "max_weight_cap",
    "is_blacklisted",
    "valuation_haircut_pct",
    "regime_label",
    "veto_reasons",
    "verdict_hash",
    "export_deterministic_hash",
]


def _to_mapping(obj: dict[str, Any] | Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        if isinstance(result, dict):
            return result
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise TypeError(
        f"Expected a dict, dataclass, or object with .to_dict(); got {type(obj).__name__}"
    )


def _as_dict_or_empty(val: Any) -> dict[str, Any]:
    if val is None:
        return {}
    if isinstance(val, dict):
        return val
    try:
        return _to_mapping(val)
    except TypeError:
        return {}


def _first_present(
    sources: list[dict[str, Any]], keys: tuple[str, ...], default: Any = None
) -> Any:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in keys:
            if key in src and src[key] is not None:
                return src[key]
    return default


def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val] if val.strip() else []
    if isinstance(val, (list, tuple, set)):
        return [str(item) for item in val if item is not None and str(item).strip()]
    return [str(val)]


_ACTION_SEVERITY: dict[str, int] = {
    "PASS": 0,
    "KEEP": 0,
    "OK": 0,
    "WATCH": 1,
    "WARNING": 1,
    "DEGRADED": 1,
    "NOT_EVALUATED": 1,
    "UNKNOWN": 1,
    "CAP": 2,
    "REDUCE": 2,
    "VETO": 3,
    "HARD_VETO": 3,
    "BLACKLIST": 3,
    "REJECT": 3,
    "BLOCK": 3,
    "EXCLUDE": 3,
}

_FAIL_CLOSED_ZERO_CAP_ACTIONS = frozenset(
    {"NOT_EVALUATED", "DEGRADED", "UNKNOWN", "ERROR", "FAILED", "UNVERIFIED"}
)


def _stricter_action(a: str, b: str) -> str:
    ra = _ACTION_SEVERITY.get(a, 1)
    rb = _ACTION_SEVERITY.get(b, 1)
    return a if ra >= rb else b


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _compute_deterministic_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _infer_as_of(verdict_dicts: list[dict[str, Any]], explicit_as_of: str | None) -> str:
    if explicit_as_of is not None and str(explicit_as_of).strip():
        return str(explicit_as_of).strip()
    candidates = [
        str(val).strip()
        for d in verdict_dicts
        if (val := _first_present([d], ("as_of", "as_of_date"))) is not None
        and str(val).strip()
    ]
    if candidates:
        return max(candidates)
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _extract_haircut_pct(
    data: dict[str, Any],
    gate_sec: dict[str, Any],
    val_sec: dict[str, Any],
    is_blacklisted: bool,
) -> float:
    explicit = _safe_float(
        _first_present(
            [data, val_sec, gate_sec],
            ("valuation_haircut_pct", "haircut_pct", "valuation_haircut"),
        )
    )
    if explicit is not None:
        return round(max(0.0, min(100.0, explicit)), 4)

    if is_blacklisted:
        return 100.0

    current_price = _safe_float(
        _first_present([val_sec, data], ("current_price", "price", "market_price"))
    )
    epv_floor = _safe_float(
        _first_present(
            [val_sec, data],
            ("clean_epv_per_share", "clean_epv_floor", "epv_floor", "epv_mid"),
        )
    )
    if (
        current_price is not None
        and current_price > 0
        and epv_floor is not None
        and current_price > epv_floor
    ):
        gap_pct = ((current_price - epv_floor) / current_price) * 100.0
        return round(max(0.0, min(100.0, gap_pct)), 2)
    return 0.0


def export_fpe_trading_restrictions(
    verdicts: list[dict[str, Any] | Any],
    as_of: str | None = None,
) -> dict[str, Any]:
    """Export FundamentalVerdict records into the FPE ``TradingRestrictions`` contract.

    The returned ``deterministic_hash`` is computed over the canonical sorted
    representation of ``schema_version``, ``as_of``, ``blacklist``,
    ``max_weight_caps``, ``valuation_haircuts_pct``, and ``restrictions``
    (excluding ``generated_at`` so repeated exports of identical inputs yield
    identical hashes).
    """
    verdict_dicts = [_to_mapping(v) for v in verdicts]
    resolved_as_of = _infer_as_of(verdict_dicts, as_of)
    generated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    rows_by_id: dict[str, dict[str, Any]] = {}
    haircuts_by_id: dict[str, float] = {}

    for data in verdict_dicts:
        gate_sec = _as_dict_or_empty(
            _first_present([data], ("gate", "survival_gate", "governance_gate", "gates"))
        )
        aug_gate_obj = data.get("augmented_gate")
        quant_gate_obj = data.get("quant_only_gate")
        aug_gate_sec = _as_dict_or_empty(aug_gate_obj) if isinstance(aug_gate_obj, dict) else {}
        quant_gate_sec = _as_dict_or_empty(quant_gate_obj) if isinstance(quant_gate_obj, dict) else {}

        val_sec = _as_dict_or_empty(
            _first_present(
                [data],
                ("expectations", "valuation", "floor_valuation", "expectations_valuation"),
            )
        )
        gate_sources = [aug_gate_sec, gate_sec, quant_gate_sec, data]
        val_sources = [val_sec, data]

        symbol = str(_first_present([data], ("symbol", "ticker"), default="UNKNOWN"))
        instrument_id = str(
            _first_present([data], ("instrument_id", "security_id"), default=symbol)
        )

        raw_aug_action = (
            aug_gate_sec.get("action")
            if aug_gate_sec
            else _first_present(
                [gate_sec, data],
                ("augmented_gate", "gate_action", "final_gate", "action"),
                default="NOT_EVALUATED",
            )
        )
        if raw_aug_action is None:
            raw_aug_action = "NOT_EVALUATED"
        gate_action = str(
            raw_aug_action
            if not isinstance(raw_aug_action, dict)
            else raw_aug_action.get("action", "NOT_EVALUATED")
        ).upper()

        raw_quant_action = (
            quant_gate_sec.get("action")
            if quant_gate_sec
            else _first_present(
                [gate_sec, data],
                ("quant_only_gate", "quant_only_action"),
                default=gate_action,
            )
        )
        quant_only_action = str(raw_quant_action if not isinstance(raw_quant_action, dict) else raw_quant_action.get("action", gate_action)).upper()

        raw_cap = _safe_float(_first_present(gate_sources, ("max_weight_cap",)))
        explicit_blacklisted = _first_present(gate_sources, ("is_blacklisted",))
        parsed_bl: bool | None = None
        if isinstance(explicit_blacklisted, bool):
            parsed_bl = explicit_blacklisted
        elif isinstance(explicit_blacklisted, (int, float)) and not isinstance(explicit_blacklisted, bool):
            parsed_bl = bool(explicit_blacklisted)
        elif isinstance(explicit_blacklisted, str):
            _s = explicit_blacklisted.strip().lower()
            if _s in {"true", "1", "yes", "y", "on"}:
                parsed_bl = True
            elif _s in {"false", "0", "no", "n", "off", ""}:
                parsed_bl = False
        if parsed_bl is not None:
            is_blacklisted = parsed_bl
        else:
            is_blacklisted = (gate_action in _BLACKLIST_ACTIONS) or (
                raw_cap is not None and raw_cap <= 0.0
            )

        if raw_cap is None:
            if is_blacklisted or gate_action in _FAIL_CLOSED_ZERO_CAP_ACTIONS:
                max_weight_cap = 0.0
            elif gate_action in {"REDUCE", "CAP"}:
                max_weight_cap = 0.03
            elif gate_action in {"WATCH", "WARNING"}:
                max_weight_cap = 0.05
            elif gate_action in {"PASS", "KEEP", "OK"}:
                max_weight_cap = 1.0
            else:
                max_weight_cap = 0.0
        else:
            max_weight_cap = round(max(0.0, raw_cap), 6)

        if is_blacklisted:
            max_weight_cap = 0.0

        regime_label = str(
            _first_present(
                val_sources, ("regime_label", "valuation_regime"), default="UNKNOWN"
            )
        )
        veto_reasons = _as_str_list(_first_present(gate_sources, ("veto_reasons",)))
        verdict_hash = str(
            _first_present([data], ("deterministic_hash", "verdict_hash"), default="")
        )

        haircut_pct = _extract_haircut_pct(data, gate_sec, val_sec, is_blacklisted)

        existing = rows_by_id.get(instrument_id)
        if existing is None:
            haircuts_by_id[instrument_id] = haircut_pct
            rows_by_id[instrument_id] = {
                "instrument_id": instrument_id,
                "symbol": symbol,
                "gate_action": gate_action,
                "quant_only_action": quant_only_action,
                "max_weight_cap": max_weight_cap,
                "is_blacklisted": is_blacklisted,
                "regime_label": regime_label,
                "veto_reasons": veto_reasons,
                "verdict_hash": verdict_hash,
            }
        else:
            merged_blacklisted = existing["is_blacklisted"] or is_blacklisted
            merged_cap = 0.0 if merged_blacklisted else min(existing["max_weight_cap"], max_weight_cap)
            merged_reasons = list(dict.fromkeys([*existing["veto_reasons"], *veto_reasons]))
            haircuts_by_id[instrument_id] = max(haircuts_by_id[instrument_id], haircut_pct)
            rows_by_id[instrument_id] = {
                "instrument_id": instrument_id,
                "symbol": existing["symbol"] if existing["symbol"] != "UNKNOWN" else symbol,
                "gate_action": _stricter_action(existing["gate_action"], gate_action),
                "quant_only_action": _stricter_action(existing["quant_only_action"], quant_only_action),
                "max_weight_cap": merged_cap,
                "is_blacklisted": merged_blacklisted,
                "regime_label": regime_label if existing["regime_label"] == "UNKNOWN" else existing["regime_label"],
                "veto_reasons": merged_reasons,
                "verdict_hash": min(
                    h for h in (verdict_hash, existing["verdict_hash"]) if h
                ) if (verdict_hash or existing["verdict_hash"]) else "",
            }

    restriction_rows = sorted(
        rows_by_id.values(), key=lambda r: (r["instrument_id"], r["symbol"])
    )

    blacklist = sorted(
        {r["instrument_id"] for r in restriction_rows if r["is_blacklisted"]}
    )
    max_weight_caps = {
        r["instrument_id"]: r["max_weight_cap"] for r in restriction_rows
    }
    valuation_haircuts_pct = {
        r["instrument_id"]: haircuts_by_id[r["instrument_id"]] for r in restriction_rows
    }

    deterministic_core = {
        "schema_version": SCHEMA_VERSION,
        "as_of": resolved_as_of,
        "blacklist": blacklist,
        "max_weight_caps": max_weight_caps,
        "valuation_haircuts_pct": valuation_haircuts_pct,
        "restrictions": restriction_rows,
    }
    det_hash = _compute_deterministic_hash(deterministic_core)

    return {
        "schema_version": SCHEMA_VERSION,
        "as_of": resolved_as_of,
        "generated_at": generated_at,
        "blacklist": blacklist,
        "max_weight_caps": max_weight_caps,
        "valuation_haircuts_pct": valuation_haircuts_pct,
        "restrictions": restriction_rows,
        "deterministic_hash": det_hash,
    }


def write_fpe_restrictions_json(
    verdicts: list[dict[str, Any] | Any],
    output_path: Path | str,
    as_of: str | None = None,
) -> Path:
    """Write the FPE ``TradingRestrictions`` contract to a JSON file."""
    payload = export_fpe_trading_restrictions(verdicts, as_of=as_of)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out, payload, sanitize_non_finite=False)
    return out


def _has_parquet_engine() -> bool:
    return (
        importlib.util.find_spec("pyarrow") is not None
        or importlib.util.find_spec("fastparquet") is not None
    )


def _write_rows_csv(rows: list[dict[str, Any]], out: Path) -> Path:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_TABLE_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    atomic_write_text(out, buf.getvalue(), encoding="utf-8")
    return out


def write_fpe_restrictions_table(
    verdicts: list[dict[str, Any] | Any],
    output_path: Path | str,
    as_of: str | None = None,
) -> Path:
    """Write FPE trading restrictions to a Parquet or CSV table.

    - If ``output_path`` has a ``.csv`` suffix, writes CSV directly.
    - Otherwise, writes Parquet if ``pyarrow`` or ``fastparquet`` is installed.
    - If Parquet is requested without an available parquet engine, falls back
      cleanly to writing a ``.csv`` file alongside the requested path and
      returns the written CSV path.
    """
    payload = export_fpe_trading_restrictions(verdicts, as_of=as_of)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    haircuts = payload["valuation_haircuts_pct"]
    rows: list[dict[str, Any]] = []
    for item in payload["restrictions"]:
        inst_id = item["instrument_id"]
        rows.append(
            {
                "instrument_id": inst_id,
                "symbol": item["symbol"],
                "as_of": payload["as_of"],
                "gate_action": item["gate_action"],
                "quant_only_action": item["quant_only_action"],
                "max_weight_cap": item["max_weight_cap"],
                "is_blacklisted": item["is_blacklisted"],
                "valuation_haircut_pct": haircuts.get(inst_id, 0.0),
                "regime_label": item["regime_label"],
                "veto_reasons": "; ".join(item["veto_reasons"]),
                "verdict_hash": item["verdict_hash"],
                "export_deterministic_hash": payload["deterministic_hash"],
            }
        )

    if out.suffix.lower() == ".csv":
        return _write_rows_csv(rows, out)

    if _has_parquet_engine():
        import os
        import tempfile
        import pandas as pd

        out.parent.mkdir(parents=True, exist_ok=True)
        df = pd.DataFrame(rows, columns=_TABLE_COLUMNS)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=str(out.parent))
        os.close(fd)
        try:
            df.to_parquet(tmp_name, index=False)
            os.replace(tmp_name, out)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return out

    fallback_csv = out.with_suffix(".csv")
    return _write_rows_csv(rows, fallback_csv)


FPE_V2_SCHEMA_VERSION = "trading_restrictions/2.0"

_DEFAULT_FPE_ACCOUNT: dict[str, float] = {
    "max_gross": 1.0,
    "max_net": 1.0,
    "min_cash": 0.0,
    "max_turnover": 2.0,
    "max_participation_rate": 0.1,
    "min_net": 0.0,
}


def _to_tz_iso(raw: str | None, *, default_date_time: str = "T15:00:00+08:00") -> str:
    """Format a date or timestamp string as a timezone-aware ISO-8601 datetime."""
    text = str(raw or "").strip()
    if not text:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return f"{text}{default_date_time}"
    norm = text.replace("Z", "+00:00")
    try:
        dt_obj = datetime.fromisoformat(norm)
    except ValueError:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if dt_obj.tzinfo is None:
        return f"{dt_obj.isoformat()}+08:00"
    return dt_obj.isoformat()


def export_fpe_trading_restrictions_v2(
    verdicts: list[dict[str, Any] | Any],
    *,
    as_of: str | None = None,
    known_at: str | None = None,
    account: dict[str, float] | None = None,
    default_lot_size: float = 100.0,
) -> dict[str, Any]:
    """Export FPE-native ``trading_restrictions/2.0`` payload consumable by ``fpe.live.providers.restrictions``."""
    v1_payload = export_fpe_trading_restrictions(verdicts, as_of=as_of)
    eff_as_of = _to_tz_iso(v1_payload["as_of"], default_date_time="T15:00:00+08:00")
    eff_known_at = _to_tz_iso(known_at or v1_payload["generated_at"], default_date_time="T15:00:00+08:00")

    lot_val = _safe_float(default_lot_size)
    eff_lot = float(lot_val) if (lot_val is not None and lot_val > 0.0) else 100.0

    per_symbol: list[dict[str, Any]] = []
    for item in v1_payload["restrictions"]:
        sym = str(item["symbol"] if item["symbol"] != "UNKNOWN" else item["instrument_id"])
        cap = _safe_float(item.get("max_weight_cap"))
        no_buy = bool(item.get("is_blacklisted")) or (cap is None) or (cap <= 0.0)
        per_symbol.append(
            {
                "symbol": sym,
                "no_buy": no_buy,
                "no_sell": False,
                "halted": False,
                "limit_up": False,
                "limit_down": False,
                "borrow_available_qty": 0.0,
                "short_allowed": False,
                "borrow_rate_annual": 0.0,
                "lot_size": eff_lot,
                "min_trade_notional": 0.0,
            }
        )

    eff_account = dict(_DEFAULT_FPE_ACCOUNT)
    if isinstance(account, dict):
        for key, val in account.items():
            fval = _safe_float(val)
            if fval is not None:
                eff_account[str(key)] = fval

    return {
        "schema_version": FPE_V2_SCHEMA_VERSION,
        "as_of": eff_as_of,
        "known_at": eff_known_at,
        "per_symbol": per_symbol,
        "account": eff_account,
        "extensions": {
            "source": "equity-valuation-risk",
            "evr_schema_version": v1_payload["schema_version"],
            "blacklist": v1_payload["blacklist"],
            "max_weight_caps": v1_payload["max_weight_caps"],
            "valuation_haircuts_pct": v1_payload["valuation_haircuts_pct"],
            "restrictions": v1_payload["restrictions"],
            "deterministic_hash": v1_payload["deterministic_hash"],
        },
    }


def write_fpe_restrictions_v2_json(
    verdicts: list[dict[str, Any] | Any],
    output_path: Path | str,
    *,
    as_of: str | None = None,
    known_at: str | None = None,
    account: dict[str, float] | None = None,
    default_lot_size: float = 100.0,
) -> Path:
    """Write the FPE-native ``trading_restrictions/2.0`` contract to a JSON file."""
    payload = export_fpe_trading_restrictions_v2(
        verdicts,
        as_of=as_of,
        known_at=known_at,
        account=account,
        default_lot_size=default_lot_size,
    )
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out, payload, sanitize_non_finite=False)
    return out
