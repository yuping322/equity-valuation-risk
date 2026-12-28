from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from enum import Enum
from typing import Any




_LEDGER_PERIOD_LABEL_RE = re.compile(r"^(\d{4})[-_/]?(Q[1-4]|H1|HY|9M|FY)$", re.IGNORECASE)
_LEDGER_SUFFIX_TO_MD: dict[str, str] = {
    "Q1": "03-31",
    "Q2": "06-30",
    "H1": "06-30",
    "HY": "06-30",
    "Q3": "09-30",
    "9M": "09-30",
    "Q4": "12-31",
    "FY": "12-31",
}
_LEDGER_INTERIM_SUFFIXES: dict[str, str] = {
    "Q1": "Q1",
    "Q2": "H1",
    "H1": "H1",
    "HY": "H1",
    "Q3": "Q3",
    "9M": "Q3",
}


def period_sort_key(report_period: Any) -> str:
    """Return a chronologically sortable YYYY-MM-DD key for any report period label."""
    raw = str(report_period or "").strip()
    if not raw:
        return ""
    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        return raw[:10]
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    if len(raw) == 4 and raw.isdigit():
        return f"{raw}-12-31"
    m = _LEDGER_PERIOD_LABEL_RE.match(raw)
    if m:
        md = _LEDGER_SUFFIX_TO_MD.get(m.group(2).upper())
        if md:
            return f"{m.group(1)}-{md}"
    return raw


def _infer_default_period_type(report_period: str, fiscal_year_end_month: int) -> str:
    """Infer Q1/H1/Q3/FY when period_type is omitted or defaulted to FY on an explicit interim tag."""
    rp = str(report_period or "").strip()
    m = _LEDGER_PERIOD_LABEL_RE.match(rp)
    if m:
        suf = m.group(2).upper()
        if suf in _LEDGER_INTERIM_SUFFIXES:
            return _LEDGER_INTERIM_SUFFIXES[suf]
        return "FY"
    norm = period_sort_key(rp)
    if norm.endswith("-03-31") and fiscal_year_end_month != 3:
        return "Q1"
    if norm.endswith("-06-30") and fiscal_year_end_month != 6:
        return "H1"
    if norm.endswith("-09-30") and fiscal_year_end_month != 9:
        return "Q3"
    return "FY"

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


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return int(num) if math.isfinite(num) else default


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
    FINANCIAL_INFRASTRUCTURE = "FINANCIAL_INFRASTRUCTURE"
    CYCLICAL_COMMODITY = "CYCLICAL_COMMODITY"
    SAAS_CLOUD = "SAAS_CLOUD"
    HOMEBUILDER = "HOMEBUILDER"
    BIOTECH_PRE_REVENUE = "BIOTECH_PRE_REVENUE"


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
    period_type: str = "FY"
    fiscal_year_end_month: int = 12
    gross_profit: float | None = None
    cost_of_revenue: float | None = None
    sga_expense: float | None = None
    credit_impairment_loss: float = 0.0
    asset_impairment_loss: float = 0.0
    fx_gain_loss: float = 0.0
    sbc_expense: float = 0.0
    share_repurchase_spend: float = 0.0
    cumulative_treasury_stock: float = 0.0
    clearing_client_deposits: float = 0.0
    restricted_cash: float = 0.0
    non_recourse_abs_debt: float = 0.0
    notes_payable: float = 0.0
    accounts_payable: float = 0.0
    cip: float = 0.0
    fixed_assets: float = 0.0
    contract_liabilities: float = 0.0
    rpo_or_crpo: float | None = None
    minority_equity: float = 0.0
    minority_profit: float = 0.0
    operating_profit_after_tax_ins: float | None = None
    cash_dividend_paid: float = 0.0
    diluted_shares: float | None = None
    effective_tax_rate: float | None = None
    overseas_revenue_ratio: float | None = None

    def __post_init__(self) -> None:
        self.report_period = "" if self.report_period is None else str(self.report_period)
        self.published_date = "" if self.published_date is None else str(self.published_date)
        self.known_at = "" if self.known_at is None else str(self.known_at)
        self.restatement_reason = "" if self.restatement_reason is None else str(self.restatement_reason)
        fye_month = _safe_int(self.fiscal_year_end_month, 12)
        self.fiscal_year_end_month = fye_month if 1 <= fye_month <= 12 else 12
        raw_period_type = "" if self.period_type is None else str(self.period_type).strip()
        if not raw_period_type:
            self.period_type = _infer_default_period_type(self.report_period, self.fiscal_year_end_month)
        elif raw_period_type.upper() == "FY":
            inferred = _infer_default_period_type(self.report_period, self.fiscal_year_end_month)
            self.period_type = inferred if inferred in {"Q1", "H1", "Q3"} else raw_period_type
        else:
            self.period_type = raw_period_type
        self.audit_opinion = _coerce_enum(
            self.audit_opinion,
            AuditOpinionType,
            AuditOpinionType.STANDARD_UNQUALIFIED,
        )
        optional_float_fields = {
            "top5_customer_ratio",
            "top5_supplier_ratio",
            "gross_profit",
            "cost_of_revenue",
            "sga_expense",
            "rpo_or_crpo",
            "operating_profit_after_tax_ins",
            "diluted_shares",
            "effective_tax_rate",
            "overseas_revenue_ratio",
        }
        non_float_fields = {
            "report_period",
            "published_date",
            "known_at",
            "period_type",
            "fiscal_year_end_month",
            "audit_opinion",
            "restatement_reason",
            *optional_float_fields,
        }
        def _is_non_finite_input(val: Any) -> bool:
            if isinstance(val, bool):
                return True
            if isinstance(val, (int, float)):
                return not math.isfinite(float(val))
            if isinstance(val, str):
                s = val.strip()
                if s:
                    try:
                        return not math.isfinite(float(s))
                    except ValueError:
                        return False
            return False

        sanitized_non_finite: list[str] = []
        for f in fields(self):
            raw_val = getattr(self, f.name)
            if f.name in optional_float_fields:
                if _is_non_finite_input(raw_val):
                    sanitized_non_finite.append(f.name)
                setattr(self, f.name, _safe_optional_float(raw_val))
            elif f.name not in non_float_fields:
                if _is_non_finite_input(raw_val):
                    sanitized_non_finite.append(f.name)
                setattr(self, f.name, _safe_float(raw_val, 0.0))
        self._sanitized_non_finite_fields: tuple[str, ...] = tuple(sanitized_non_finite)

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
    cfo_turnover_count_24m: int = 0
    auditor_tier_downgrade: bool = False
    related_party_txn_ratio_pct: float = 0.0
    ma_earnout_expiring_window: bool = False
    rights_issue_or_consolidation_5y: int = 0
    sfc_high_concentration_flag: bool = False
    sec_late_filing_or_icfr_weakness: bool = False
    active_short_seller_report_unrebutted: bool = False
    days_to_next_unlock: int | None = None
    lockup_data_verified: bool = False
    holdertrade_data_verified: bool = False
    reduction_pressure_days: float | None = None
    controller_stability_gap: float | None = None
    top10_holder_turnover_4q: float | None = None
    institutional_holder_ratio_change_4q: float | None = None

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
        self.cfo_turnover_count_24m = _safe_int(self.cfo_turnover_count_24m, 0)
        self.auditor_tier_downgrade = bool(self.auditor_tier_downgrade)
        self.related_party_txn_ratio_pct = _safe_float(self.related_party_txn_ratio_pct, 0.0)
        self.ma_earnout_expiring_window = bool(self.ma_earnout_expiring_window)
        self.rights_issue_or_consolidation_5y = _safe_int(self.rights_issue_or_consolidation_5y, 0)
        self.sfc_high_concentration_flag = bool(self.sfc_high_concentration_flag)
        self.sec_late_filing_or_icfr_weakness = bool(self.sec_late_filing_or_icfr_weakness)
        self.active_short_seller_report_unrebutted = bool(self.active_short_seller_report_unrebutted)
        self.days_to_next_unlock = None if self.days_to_next_unlock is None else _safe_int(self.days_to_next_unlock, 999)
        self.lockup_data_verified = bool(self.lockup_data_verified)
        self.holdertrade_data_verified = bool(self.holdertrade_data_verified)
        self.reduction_pressure_days = _safe_optional_float(self.reduction_pressure_days)
        self.controller_stability_gap = _safe_optional_float(self.controller_stability_gap)
        self.top10_holder_turnover_4q = _safe_optional_float(self.top10_holder_turnover_4q)
        self.institutional_holder_ratio_change_4q = _safe_optional_float(self.institutional_holder_ratio_change_4q)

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
            "cfo_turnover_count_24m": self.cfo_turnover_count_24m,
            "auditor_tier_downgrade": self.auditor_tier_downgrade,
            "related_party_txn_ratio_pct": self.related_party_txn_ratio_pct,
            "ma_earnout_expiring_window": self.ma_earnout_expiring_window,
            "rights_issue_or_consolidation_5y": self.rights_issue_or_consolidation_5y,
            "sfc_high_concentration_flag": self.sfc_high_concentration_flag,
            "sec_late_filing_or_icfr_weakness": self.sec_late_filing_or_icfr_weakness,
            "active_short_seller_report_unrebutted": self.active_short_seller_report_unrebutted,
            "days_to_next_unlock": self.days_to_next_unlock,
            "lockup_data_verified": self.lockup_data_verified,
            "holdertrade_data_verified": self.holdertrade_data_verified,
            "reduction_pressure_days": self.reduction_pressure_days,
            "controller_stability_gap": self.controller_stability_gap,
            "top10_holder_turnover_4q": self.top10_holder_turnover_4q,
            "institutional_holder_ratio_change_4q": self.institutional_holder_ratio_change_4q,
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
    price_return_5d: float | None = None
    risk_free_rate_10y: float = 0.022
    sw_l3_industry: str = ""
    sw_l3_code: str = ""
    guidance_next_fy_rev_growth: float | None = None
    guidance_next_fy_eps_growth: float | None = None
    loe_5y_revenue_at_risk_pct: float | None = None
    hist_pe_p50: float | None = None
    hist_pe_p90: float | None = None
    hist_pb_p50: float | None = None
    hist_pb_p90: float | None = None
    consensus_eps_next_fy: float | None = None
    consensus_target_price: float | None = None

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
        self.price_return_5d = _safe_optional_float(self.price_return_5d)
        self.risk_free_rate_10y = _safe_float(self.risk_free_rate_10y, 0.022)
        self.sw_l3_industry = "" if self.sw_l3_industry is None else str(self.sw_l3_industry)
        self.sw_l3_code = "" if self.sw_l3_code is None else str(self.sw_l3_code)
        self.guidance_next_fy_rev_growth = _safe_optional_float(self.guidance_next_fy_rev_growth)
        self.guidance_next_fy_eps_growth = _safe_optional_float(self.guidance_next_fy_eps_growth)
        self.loe_5y_revenue_at_risk_pct = _safe_optional_float(self.loe_5y_revenue_at_risk_pct)
        self.hist_pe_p50 = _safe_optional_float(self.hist_pe_p50)
        self.hist_pe_p90 = _safe_optional_float(self.hist_pe_p90)
        self.hist_pb_p50 = _safe_optional_float(self.hist_pb_p50)
        self.hist_pb_p90 = _safe_optional_float(self.hist_pb_p90)
        self.consensus_eps_next_fy = _safe_optional_float(self.consensus_eps_next_fy)
        self.consensus_target_price = _safe_optional_float(self.consensus_target_price)

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MarketSnapshot:
        valid_fields = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**kwargs)


MarketDataSnapshot = MarketSnapshot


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
        return sorted(eligible, key=lambda p: period_sort_key(p.report_period))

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
