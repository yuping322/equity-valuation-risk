from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from enum import Enum
from typing import Any


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _safe_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def parse_pit_timestamp(value: str, *, end_of_day_if_date_only: bool = False) -> datetime:
    """Parse an ISO-8601 date or datetime string and normalize to UTC.

    - Date-only strings (``YYYY-MM-DD``) normalize to ``00:00:00+00:00`` by default,
      or ``23:59:59.999999+00:00`` when ``end_of_day_if_date_only=True``.
    - Timezone-aware timestamps (e.g. ``+08:00`` or ``Z``) are converted to UTC
      so cross-timezone comparisons are exact.
    - Naive timestamps with a time component are treated as UTC.
    """
    text = str(value).strip()
    if not text:
        raise ValueError("Empty PIT timestamp")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        dt = datetime.fromisoformat(text)
        if end_of_day_if_date_only:
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        return dt.replace(tzinfo=UTC)
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def is_pit_available(known_at: str, decision_at: str) -> bool:
    """Return True iff ``known_at <= decision_at`` in UTC-normalized PIT time."""
    if not known_at or not decision_at:
        return False
    try:
        known_dt = parse_pit_timestamp(known_at, end_of_day_if_date_only=False)
        decision_dt = parse_pit_timestamp(decision_at, end_of_day_if_date_only=True)
        return known_dt <= decision_dt
    except ValueError:
        return str(known_at).strip() <= str(decision_at).strip()


class AccountingArchetype(str, Enum):
    INDUSTRIAL = "INDUSTRIAL"
    FINANCIAL = "FINANCIAL"
    REAL_ESTATE = "REAL_ESTATE"
    CONTRACT_HEAVY = "CONTRACT_HEAVY"
    DEFENSE_SEASONAL = "DEFENSE_SEASONAL"


class AuditOpinionType(str, Enum):
    STANDARD_UNQUALIFIED = "STANDARD_UNQUALIFIED"
    UNQUALIFIED_WITH_EMPHASIS = "UNQUALIFIED_WITH_EMPHASIS"
    QUALIFIED = "QUALIFIED"
    ADVERSE = "ADVERSE"
    DISCLAIMER = "DISCLAIMER"
    UNKNOWN = "UNKNOWN"


def _coerce_enum(value: Any, enum_cls: type[Enum], default: Enum) -> Any:
    if value is None:
        return default
    if isinstance(value, enum_cls):
        return value
    return enum_cls(str(value))


@dataclass
class FinancialPeriod:
    report_period: str
    published_date: str
    known_at: str
    revenue: float = 0.0
    operating_profit: float = 0.0
    net_profit_parent: float = 0.0
    deducted_net_profit: float = 0.0
    ocf: float = 0.0
    capex: float = 0.0
    da: float = 0.0
    monetary_funds: float = 0.0
    cash_and_equivalents_end: float = 0.0
    interest_income: float = 0.0
    interest_expense: float = 0.0
    short_term_debt: float = 0.0
    noncurrent_liab_1y: float = 0.0
    long_term_debt: float = 0.0
    bonds_payable: float = 0.0
    lease_liabilities: float = 0.0
    perpetual_bonds: float = 0.0
    accounts_receivable: float = 0.0
    contract_assets: float = 0.0
    other_receivables: float = 0.0
    prepayments: float = 0.0
    inventory: float = 0.0
    goodwill: float = 0.0
    total_assets: float = 0.0
    total_liabilities: float = 0.0
    parent_equity: float = 0.0
    capitalized_rd: float = 0.0
    total_rd: float = 0.0
    fair_value_change_gain: float = 0.0
    non_recurring_gain: float = 0.0
    top5_customer_ratio: float | None = None
    top5_supplier_ratio: float | None = None
    audit_opinion: AuditOpinionType = AuditOpinionType.STANDARD_UNQUALIFIED
    restatement_net_profit_diff: float = 0.0
    restatement_equity_diff: float = 0.0
    restatement_reason: str = ""

    def __post_init__(self) -> None:
        self.report_period = "" if self.report_period is None else str(self.report_period)
        self.published_date = "" if self.published_date is None else str(self.published_date)
        self.known_at = "" if self.known_at is None else str(self.known_at)
        self.restatement_reason = "" if self.restatement_reason is None else str(self.restatement_reason)
        self.audit_opinion = _coerce_enum(
            self.audit_opinion,
            AuditOpinionType,
            AuditOpinionType.STANDARD_UNQUALIFIED,
        )
        optional_float_fields = {"top5_customer_ratio", "top5_supplier_ratio"}
        non_float_fields = {
            "report_period",
            "published_date",
            "known_at",
            "audit_opinion",
            "restatement_reason",
            *optional_float_fields,
        }
        for f in fields(self):
            if f.name in optional_float_fields:
                setattr(self, f.name, _safe_optional_float(getattr(self, f.name)))
            elif f.name not in non_float_fields:
                setattr(self, f.name, _safe_float(getattr(self, f.name), 0.0))

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for f in fields(self):
            val = getattr(self, f.name)
            if isinstance(val, Enum):
                result[f.name] = val.value
            else:
                result[f.name] = val
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FinancialPeriod:
        valid_fields = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in valid_fields}
        if "audit_opinion" in kwargs:
            kwargs["audit_opinion"] = _coerce_enum(
                kwargs["audit_opinion"],
                AuditOpinionType,
                AuditOpinionType.STANDARD_UNQUALIFIED,
            )
        return cls(**kwargs)


@dataclass
class GovernanceSnapshot:
    pledge_ratio_pct: float = 0.0
    pledge_near_liquidation_pct: float = 0.0
    lockup_unlock_30d_pct: float = 0.0
    lockup_unlock_90d_pct: float = 0.0
    lockup_unlock_adv_multiple: float = 0.0
    major_holder_reduction_pct: float = 0.0
    inquiry_letters: list[dict[str, Any]] = field(default_factory=list)
    regulatory_measures: list[dict[str, Any]] = field(default_factory=list)
    auditor_changed_recently: bool = False
    is_st: bool = False
    delist_risk_flags: list[str] = field(default_factory=list)
    price_drawdown_60d_pct: float = 0.0

    def __post_init__(self) -> None:
        self.pledge_ratio_pct = _safe_float(self.pledge_ratio_pct, 0.0)
        self.pledge_near_liquidation_pct = _safe_float(self.pledge_near_liquidation_pct, 0.0)
        self.lockup_unlock_30d_pct = _safe_float(self.lockup_unlock_30d_pct, 0.0)
        self.lockup_unlock_90d_pct = _safe_float(self.lockup_unlock_90d_pct, 0.0)
        self.lockup_unlock_adv_multiple = _safe_float(self.lockup_unlock_adv_multiple, 0.0)
        self.major_holder_reduction_pct = _safe_float(self.major_holder_reduction_pct, 0.0)
        self.price_drawdown_60d_pct = _safe_float(self.price_drawdown_60d_pct, 0.0)
        self.inquiry_letters = list(self.inquiry_letters) if self.inquiry_letters else []
        self.regulatory_measures = list(self.regulatory_measures) if self.regulatory_measures else []
        self.delist_risk_flags = list(self.delist_risk_flags) if self.delist_risk_flags else []
        self.auditor_changed_recently = bool(self.auditor_changed_recently)
        self.is_st = bool(self.is_st)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pledge_ratio_pct": self.pledge_ratio_pct,
            "pledge_near_liquidation_pct": self.pledge_near_liquidation_pct,
            "lockup_unlock_30d_pct": self.lockup_unlock_30d_pct,
            "lockup_unlock_90d_pct": self.lockup_unlock_90d_pct,
            "lockup_unlock_adv_multiple": self.lockup_unlock_adv_multiple,
            "major_holder_reduction_pct": self.major_holder_reduction_pct,
            "inquiry_letters": [dict(item) for item in self.inquiry_letters],
            "regulatory_measures": [dict(item) for item in self.regulatory_measures],
            "auditor_changed_recently": self.auditor_changed_recently,
            "is_st": self.is_st,
            "delist_risk_flags": list(self.delist_risk_flags),
            "price_drawdown_60d_pct": self.price_drawdown_60d_pct,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GovernanceSnapshot:
        valid_fields = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in valid_fields}
        if "inquiry_letters" in kwargs and kwargs["inquiry_letters"] is not None:
            kwargs["inquiry_letters"] = [dict(item) for item in kwargs["inquiry_letters"]]
        if "regulatory_measures" in kwargs and kwargs["regulatory_measures"] is not None:
            kwargs["regulatory_measures"] = [dict(item) for item in kwargs["regulatory_measures"]]
        if "delist_risk_flags" in kwargs and kwargs["delist_risk_flags"] is not None:
            kwargs["delist_risk_flags"] = list(kwargs["delist_risk_flags"])
        return cls(**kwargs)


@dataclass
class MarketSnapshot:
    as_of: str
    price: float
    shares_outstanding: float
    market_cap: float
    float_market_cap: float = 0.0
    pe_ttm: float | None = None
    pb: float | None = None
    ps_ttm: float | None = None
    adv_20d: float = 0.0
    risk_free_rate_10y: float = 0.022
    sw_l3_industry: str = ""
    sw_l3_code: str = ""

    def __post_init__(self) -> None:
        self.as_of = "" if self.as_of is None else str(self.as_of)
        self.price = _safe_float(self.price, 0.0)
        self.shares_outstanding = _safe_float(self.shares_outstanding, 0.0)
        self.market_cap = _safe_float(self.market_cap, 0.0)
        self.float_market_cap = _safe_float(self.float_market_cap, 0.0)
        self.pe_ttm = _safe_optional_float(self.pe_ttm)
        self.pb = _safe_optional_float(self.pb)
        self.ps_ttm = _safe_optional_float(self.ps_ttm)
        self.adv_20d = _safe_float(self.adv_20d, 0.0)
        self.risk_free_rate_10y = _safe_float(self.risk_free_rate_10y, 0.022)
        self.sw_l3_industry = "" if self.sw_l3_industry is None else str(self.sw_l3_industry)
        self.sw_l3_code = "" if self.sw_l3_code is None else str(self.sw_l3_code)

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MarketSnapshot:
        valid_fields = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**kwargs)


@dataclass
class CanonicalFinancialLedger:
    instrument_id: str
    symbol: str
    name: str
    market: str = "CN"
    as_of: str = ""
    archetype: AccountingArchetype = AccountingArchetype.INDUSTRIAL
    periods: list[FinancialPeriod] = field(default_factory=list)
    governance: GovernanceSnapshot = field(default_factory=GovernanceSnapshot)
    market_data: MarketSnapshot | None = None
    data_sources: list[str] = field(default_factory=list)

    def pit_periods(self, as_of: str | None = None) -> list[FinancialPeriod]:
        effective_as_of = as_of if as_of is not None else self.as_of
        if not effective_as_of:
            return []
        eligible = [
            p for p in self.periods
            if p.known_at and is_pit_available(p.known_at, effective_as_of)
        ]
        return sorted(eligible, key=lambda p: p.report_period)

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "symbol": self.symbol,
            "name": self.name,
            "market": self.market,
            "as_of": self.as_of,
            "archetype": self.archetype.value if isinstance(self.archetype, Enum) else str(self.archetype),
            "periods": [p.to_dict() for p in self.periods],
            "governance": self.governance.to_dict(),
            "market_data": self.market_data.to_dict() if self.market_data is not None else None,
            "data_sources": list(self.data_sources),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CanonicalFinancialLedger:
        archetype = _coerce_enum(
            data.get("archetype"),
            AccountingArchetype,
            AccountingArchetype.INDUSTRIAL,
        )
        raw_periods = data.get("periods") or []
        periods = [
            p if isinstance(p, FinancialPeriod) else FinancialPeriod.from_dict(p)
            for p in raw_periods
        ]
        raw_gov = data.get("governance")
        if raw_gov is None:
            governance = GovernanceSnapshot()
        elif isinstance(raw_gov, GovernanceSnapshot):
            governance = raw_gov
        else:
            governance = GovernanceSnapshot.from_dict(raw_gov)

        raw_market = data.get("market_data")
        if raw_market is None:
            market_data = None
        elif isinstance(raw_market, MarketSnapshot):
            market_data = raw_market
        else:
            market_data = MarketSnapshot.from_dict(raw_market)

        return cls(
            instrument_id=data["instrument_id"],
            symbol=data["symbol"],
            name=data["name"],
            market=data.get("market", "CN"),
            as_of=data.get("as_of", ""),
            archetype=archetype,
            periods=periods,
            governance=governance,
            market_data=market_data,
            data_sources=list(data.get("data_sources") or []),
        )
