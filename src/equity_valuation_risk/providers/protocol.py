"""Unified DataProvider protocol, offline CorpusProvider, and QDataProvider placeholder."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from equity_valuation_risk.core.ledger import is_pit_available


def normalize_cn_symbol(raw: str) -> tuple[str, str, str]:
    """Normalize an A-share symbol into ``(6-digit code, SECUCODE, EM code)``.

    Examples:
        ``"600519"`` -> ``("600519", "600519.SH", "SH600519")``
        ``"000002.SZ"`` -> ``("000002", "000002.SZ", "SZ000002")``
        ``"BJ830799"`` -> ``("830799", "830799.BJ", "BJ830799")``
    """
    s = str(raw).strip().upper()
    if s.startswith("CN:"):
        s = s[3:].strip()
    if not s:
        raise ValueError(f"Invalid empty A-share symbol: {raw!r}")
    if "." in s:
        raw_code = s.split(".")[0].strip()
    elif s.startswith(("SH", "SZ", "BJ")) and len(s) >= 8:
        raw_code = s[2:].strip()
    else:
        raw_code = s
    if not raw_code or not raw_code.isdigit() or len(raw_code) > 6:
        raise ValueError(f"Invalid A-share symbol: {raw!r}")
    code = raw_code.zfill(6)
    if code.startswith(("4", "8", "92")):
        exchange = "BJ"
    elif code.startswith(("6", "9")):
        exchange = "SH"
    else:
        exchange = "SZ"
    return code, f"{code}.{exchange}", f"{exchange}{code}"


def format_report_period(period_end: str) -> str:
    """Convert ``YYYY-MM-DD`` period end date into compact label (e.g. ``2025FY``, ``2026Q1``)."""
    dt = str(period_end or "")[:10]
    if len(dt) < 10:
        return dt
    year, md = dt[:4], dt[5:10]
    mapping = {"03-31": "Q1", "06-30": "H1", "09-30": "Q3", "12-31": "FY"}
    return f"{year}{mapping.get(md, '')}"


def normalize_audit_opinion(raw: Any) -> str:
    """Map Lixinger/EastMoney audit opinion strings to ``AuditOpinionType`` enum values."""
    if raw is None:
        return "UNKNOWN"
    s = str(raw).strip()
    if not s:
        return "UNKNOWN"
    upper = s.upper()
    valid = {
        "STANDARD_UNQUALIFIED",
        "UNQUALIFIED_WITH_EMPHASIS",
        "QUALIFIED",
        "ADVERSE",
        "DISCLAIMER",
        "UNKNOWN",
    }
    if upper in valid:
        return upper
    if (
        "无法表示" in s
        or "拒绝表示" in s
        or "DISCLAIMER" in upper
        or "UNABLE_TO_EXPRESS" in upper
    ):
        return "DISCLAIMER"
    if "否定" in s or "ADVERSE" in upper:
        return "ADVERSE"
    if "保留" in s and "无保留" not in s:
        return "QUALIFIED"
    if "QUALIFIED" in upper and "UNQUALIFIED" not in upper:
        return "QUALIFIED"
    if (
        "强调" in s
        or "持续经营" in s
        or "解释性说明" in s
        or "EMPHASIS" in upper
        or "HIGHLIGHTED_MATTER" in upper
        or "EXPLANATORY_STATEMENT" in upper
    ):
        return "UNQUALIFIED_WITH_EMPHASIS"
    if "无保留" in s or "UNQUALIFIED" in upper:
        return "STANDARD_UNQUALIFIED"
    return "UNKNOWN"


def infer_archetype(fs_type: str, industry_name: str, name: str = "") -> str:
    """Infer ``AccountingArchetype`` enum string from fs_type and industry name."""
    if fs_type in ("bank", "insurance", "securities", "other_financial"):
        return "FINANCIAL"
    text = f"{industry_name} {name}"
    if any(k in text for k in ("银行", "保险", "证券", "多元金融")):
        return "FINANCIAL"
    if any(k in text for k in ("房地产", "地产开发")):
        return "REAL_ESTATE"
    if any(k in text for k in ("建筑", "基建", "装饰", "工程")):
        return "CONTRACT_HEAVY"
    if any(k in text for k in ("军工", "国防", "航空装备", "航天")):
        return "DEFENSE_SEASONAL"
    if any(
        k in text
        for k in (
            "煤炭", "钢铁", "有色", "工业金属", "贵金属", "能源金属", "铝", "铜", "锌", "铅", "黄金", "小金属", "稀有金属",
            "石油", "原油", "油气", "采掘", "化工", "化学原料", "化学制品", "化纤",
            "化肥", "农药", "水泥", "玻璃", "航运", "港口", "远洋", "造纸",
        )
    ):
        return "CYCLICAL_COMMODITY"
    if any(
        k in text
        for k in (
            "软件", "云计算", "SaaS", "互联网", "游戏", "IT服务", "计算机应用", "数字媒体",
        )
    ):
        return "SAAS_CLOUD"
    return "INDUSTRIAL"


@runtime_checkable
class DataProvider(Protocol):
    """Unified interface for fetching PIT-safe canonical financial ledgers."""

    def fetch_ledger(
        self,
        symbol: str,
        as_of: str,
        lookback_years: int = 5,
    ) -> dict[str, Any]:
        """Fetch a canonical financial ledger dict matching ``CanonicalFinancialLedger.from_dict``."""
        ...


def _pit_slice_ledger(ledger: dict[str, Any], as_of: str) -> dict[str, Any]:
    """Apply conservative Point-in-Time slicing to a loaded corpus ledger."""
    cutoff = str(as_of)[:10]
    out = dict(ledger)
    out["as_of"] = cutoff

    def _keep(rec: dict[str, Any]) -> bool:
        pit_dt = (
            rec.get("known_at")
            or rec.get("published_date")
            or rec.get("report_date")
            or rec.get("reportDate")
            or rec.get("announcementDate")
            or rec.get("declarationDate")
            or rec.get("NOTICE_DATE")
            or rec.get("period_end")
            or rec.get("report_period")
            or rec.get("date")
            or ""
        )
        pit_s = str(pit_dt).strip()
        return (not pit_s) or is_pit_available(pit_s, str(as_of))

    for key in ("periods", "inquiries", "measures", "pledges", "candlesticks", "fundamental_history"):
        if isinstance(out.get(key), list):
            out[key] = [r for r in out[key] if isinstance(r, dict) and _keep(r)]

    gov = out.get("governance")
    if isinstance(gov, dict):
        gov_copy = dict(gov)
        for gkey in ("inquiry_letters", "regulatory_measures"):
            if isinstance(gov_copy.get(gkey), list):
                gov_copy[gkey] = [r for r in gov_copy[gkey] if isinstance(r, dict) and _keep(r)]
        out["governance"] = gov_copy

    return out


class CorpusProvider:
    """Offline data provider loading frozen JSON or Parquet corpus snapshots.

    Supports both per-snapshot files (``{code}_{as_of}.json`` / ``{symbol}_{as_of}.parquet``)
    and symbol-level multi-period files (``{code}.json`` / ``{symbol}.parquet``) with
    automatic Point-in-Time slicing to ``as_of``.
    """

    def __init__(self, corpus_dir: str | Path) -> None:
        self.corpus_dir = Path(corpus_dir)

    @property
    def is_available(self) -> bool:
        return self.corpus_dir.exists() and self.corpus_dir.is_dir()

    def _candidate_paths(self, symbol: str, as_of: str) -> list[Path]:
        code, secucode, _ = normalize_cn_symbol(symbol)
        cutoff = str(as_of)[:10]
        stems = [
            f"{secucode}_{cutoff}",
            f"{code}_{cutoff}",
            f"{secucode}/{cutoff}",
            f"{code}/{cutoff}",
            secucode,
            code,
        ]
        paths: list[Path] = []
        for stem in stems:
            paths.append(self.corpus_dir / f"{stem}.json")
            paths.append(self.corpus_dir / f"{stem}.parquet")
        return paths

    def _ensure_canonical_defaults(
        self,
        raw: dict[str, Any],
        symbol: str,
        as_of: str,
        source_file: str,
    ) -> dict[str, Any]:
        code, secucode, _ = normalize_cn_symbol(symbol)
        cutoff = str(as_of)[:10]
        out = dict(raw)
        out.setdefault("instrument_id", f"CN:{code}")
        out.setdefault("symbol", secucode)
        out.setdefault("code", code)
        out.setdefault("name", code)
        out.setdefault("market", "CN")
        out.setdefault("as_of", cutoff)
        out.setdefault("archetype", "INDUSTRIAL")
        out.setdefault("provider", "corpus")
        out.setdefault("governance", {})
        out.setdefault("data_sources", [f"corpus:{source_file}"])
        prov = dict(out.get("provenance") or {})
        prov.setdefault("provider", "corpus")
        prov.setdefault("source_file", source_file)
        prov["as_of"] = cutoff
        prov["pit_enforced"] = True
        out["provenance"] = prov
        return out

    def _load_parquet(self, path: Path, symbol: str, as_of: str) -> dict[str, Any]:
        import pandas as pd

        df = pd.read_parquet(path)
        records = df.to_dict(orient="records")
        if len(records) == 1 and isinstance(records[0].get("periods"), (list, str)):
            row = dict(records[0])
            if isinstance(row["periods"], str):
                row["periods"] = json.loads(row["periods"])
            return _pit_slice_ledger(
                self._ensure_canonical_defaults(row, symbol, as_of, path.name),
                as_of,
            )

        ledger = self._ensure_canonical_defaults(
            {
                "name": str(records[0].get("name", "")) if records else "",
                "periods": records,
            },
            symbol,
            as_of,
            path.name,
        )
        return _pit_slice_ledger(ledger, as_of)

    def fetch_ledger(
        self,
        symbol: str,
        as_of: str,
        lookback_years: int = 5,
    ) -> dict[str, Any]:
        del lookback_years
        for candidate in self._candidate_paths(symbol, as_of):
            if candidate.exists() and candidate.is_file():
                if candidate.suffix == ".json":
                    raw = json.loads(candidate.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError(f"Corpus JSON must be a dict: {candidate}")
                    normalized = self._ensure_canonical_defaults(raw, symbol, as_of, candidate.name)
                    return _pit_slice_ledger(normalized, as_of)
                if candidate.suffix == ".parquet":
                    return self._load_parquet(candidate, symbol, as_of)
        raise FileNotFoundError(
            f"No frozen corpus file found for symbol={symbol!r}, as_of={as_of!r} in {self.corpus_dir}"
        )


class QDataProvider:
    """Placeholder adapter for future ``quant-data-platform`` point-in-time snapshots."""

    def __init__(
        self,
        snapshot_dir: str | Path | None = None,
        dsn: str | None = None,
    ) -> None:
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir is not None else None
        self.dsn = dsn

    @property
    def is_available(self) -> bool:
        return False

    def fetch_ledger(
        self,
        symbol: str,
        as_of: str,
        lookback_years: int = 5,
    ) -> dict[str, Any]:
        raise NotImplementedError(
            f"QDataProvider is a placeholder for future quant-data-platform snapshots "
            f"(requested symbol={symbol!r}, as_of={as_of!r}, lookback_years={lookback_years})."
        )
