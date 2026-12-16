"""Verified Lixinger field dictionary, audit opinion mapping, and PIT-safe metric builder.

Covers core 3-statement and P1 restoration fields verified against Lixinger's
``/cn/company/fs/non_financial`` endpoint, all 8 ``auditOpinionType`` enum values,
and Point-in-Time (PIT) validation for ``metricsList`` construction.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

VALID_GRANULARITIES = frozenset({"q", "y", "hy"})
VALID_CALC_TYPES = frozenset({"t", "t_r", "c", "c_r", "ttm"})

_FLOW_BASIS_RULES: tuple[str, ...] = ("FY", "YTD", "SQ")
_POINT_IN_TIME_BASIS_RULES: tuple[str, ...] = ("POINT_IN_TIME",)


@dataclass(frozen=True)
class FieldSpec:
    """Metadata specification for a single Lixinger financial statement metric."""

    internal_metric: str
    lixinger_field: str
    table: str
    statement_type: str
    default_unit: str
    basis_rules: tuple[str, ...]
    is_balance_sheet: bool
    description: str


LIXINGER_NON_FINANCIAL_FIELDS: dict[str, FieldSpec] = {
    # Income statement (ps.*) — core & P1 restoration fields
    "revenue": FieldSpec(
        "revenue", "ps.oi", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Operating revenue"
    ),
    "total_revenue": FieldSpec(
        "total_revenue", "ps.toi", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Total operating revenue"
    ),
    "operating_cost": FieldSpec(
        "operating_cost", "ps.oc", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Operating cost"
    ),
    "operating_profit": FieldSpec(
        "operating_profit", "ps.op", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Operating profit"
    ),
    "core_profit": FieldSpec(
        "core_profit", "ps.cp", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Core operating profit"
    ),
    "net_profit": FieldSpec(
        "net_profit", "ps.np", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Total net profit"
    ),
    "net_profit_parent": FieldSpec(
        "net_profit_parent",
        "ps.npatoshopc",
        "ps",
        "income_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "Net profit attributable to parent shareholders",
    ),
    "deducted_net_profit_parent": FieldSpec(
        "deducted_net_profit_parent",
        "ps.npadnrpatoshaopc",
        "ps",
        "income_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "Net profit attributable to parent excluding non-recurring items",
    ),
    "rd_expense": FieldSpec(
        "rd_expense", "ps.rade", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Expensed R&D"
    ),
    "rd_capitalized": FieldSpec(
        "rd_capitalized", "ps.crade", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Capitalized R&D"
    ),
    "credit_impairment": FieldSpec(
        "credit_impairment", "ps.cilor", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Credit impairment"
    ),
    "asset_impairment": FieldSpec(
        "asset_impairment", "ps.ailor", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Asset impairment"
    ),
    "fv_change_income": FieldSpec(
        "fv_change_income",
        "ps.ciofv",
        "ps",
        "income_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "Fair value change income/loss",
    ),
    "asset_disposal_income": FieldSpec(
        "asset_disposal_income",
        "ps.adi",
        "ps",
        "income_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "Asset disposal gain/loss",
    ),
    "domestic_revenue": FieldSpec(
        "domestic_revenue", "ps.d_oi", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Domestic revenue"
    ),
    "overseas_revenue": FieldSpec(
        "overseas_revenue", "ps.o_oi", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Overseas revenue"
    ),
    "domestic_gross_margin": FieldSpec(
        "domestic_gross_margin",
        "ps.d_gp_m",
        "ps",
        "income_statement",
        "ratio",
        _FLOW_BASIS_RULES,
        False,
        "Domestic gross profit margin",
    ),
    "overseas_gross_margin": FieldSpec(
        "overseas_gross_margin",
        "ps.o_gp_m",
        "ps",
        "income_statement",
        "ratio",
        _FLOW_BASIS_RULES,
        False,
        "Overseas gross profit margin",
    ),
    "interest_expense": FieldSpec(
        "interest_expense", "ps.ieife", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "Interest expense"
    ),
    "income_tax_expense": FieldSpec(
        "income_tax_expense",
        "ps.ite",
        "ps",
        "income_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "Income tax expense",
    ),
    "ebit": FieldSpec("ebit", "ps.ebit", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "EBIT"),
    "ebitda": FieldSpec("ebitda", "ps.ebitda", "ps", "income_statement", "CNY", _FLOW_BASIS_RULES, False, "EBITDA"),
    "dividend_amount_a": FieldSpec(
        "dividend_amount_a",
        "ps.da_om",
        "ps",
        "income_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "A-share cash dividend amount",
    ),
    "financing_amount_a": FieldSpec(
        "financing_amount_a",
        "ps.fa_om",
        "ps",
        "income_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "A-share equity financing amount",
    ),
    # Balance sheet (bs.*)
    "monetary_funds": FieldSpec(
        "monetary_funds", "bs.c_and_ce", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Monetary funds"
    ),
    "short_term_debt": FieldSpec(
        "short_term_debt", "bs.st_b", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Short-term debt"
    ),
    "noncurrent_liab_1y": FieldSpec(
        "noncurrent_liab_1y",
        "bs.ncl_w1y",
        "bs",
        "balance_sheet",
        "CNY",
        _POINT_IN_TIME_BASIS_RULES,
        True,
        "Non-current liabilities due within 1 year",
    ),
    "long_term_debt": FieldSpec(
        "long_term_debt", "bs.lt_b", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Long-term debt"
    ),
    "bonds_payable": FieldSpec(
        "bonds_payable", "bs.bp", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Bonds payable"
    ),
    "lease_liabilities": FieldSpec(
        "lease_liabilities", "bs.ll", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Lease liabilities"
    ),
    "total_assets": FieldSpec(
        "total_assets", "bs.ta", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Total assets"
    ),
    "total_liabilities": FieldSpec(
        "total_liabilities", "bs.tl", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Total liabilities"
    ),
    "total_equity": FieldSpec(
        "total_equity", "bs.te", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Total equity"
    ),
    "parent_equity": FieldSpec(
        "parent_equity",
        "bs.teatoshopc",
        "bs",
        "balance_sheet",
        "CNY",
        _POINT_IN_TIME_BASIS_RULES,
        True,
        "Parent shareholders equity",
    ),
    "accounts_receivable": FieldSpec(
        "accounts_receivable",
        "bs.ar",
        "bs",
        "balance_sheet",
        "CNY",
        _POINT_IN_TIME_BASIS_RULES,
        True,
        "Accounts receivable",
    ),
    "other_receivables": FieldSpec(
        "other_receivables",
        "bs.o_r",
        "bs",
        "balance_sheet",
        "CNY",
        _POINT_IN_TIME_BASIS_RULES,
        True,
        "Other receivables",
    ),
    "inventory": FieldSpec(
        "inventory", "bs.inv", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Inventories"
    ),
    "goodwill": FieldSpec(
        "goodwill", "bs.gw", "bs", "balance_sheet", "CNY", _POINT_IN_TIME_BASIS_RULES, True, "Goodwill"
    ),
    # Cash flow statement (cfs.*)
    "operating_cash_flow": FieldSpec(
        "operating_cash_flow",
        "cfs.ncffoa",
        "cfs",
        "cash_flow_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "Net cash flow from operating activities",
    ),
    "capex": FieldSpec(
        "capex",
        "cfs.cpfpfiaaolta",
        "cfs",
        "cash_flow_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "Cash paid for fixed/intangible/other long-term assets",
    ),
    "depreciation_and_amortization": FieldSpec(
        "depreciation_and_amortization",
        "cfs.da",
        "cfs",
        "cash_flow_statement",
        "CNY",
        _FLOW_BASIS_RULES,
        False,
        "Depreciation and amortization",
    ),
}


@dataclass(frozen=True)
class AuditOpinionInfo:
    """Canonical audit opinion classification."""

    code: str
    label_zh: str
    is_abnormal: bool
    severity: str


AUDIT_OPINION_MAP: dict[str, AuditOpinionInfo] = {
    "unqualified_opinion": AuditOpinionInfo("unqualified_opinion", "无保留意见", False, "normal"),
    "qualified_opinion": AuditOpinionInfo("qualified_opinion", "保留意见", True, "high"),
    "qualified_opinion_with_explanatory_notes": AuditOpinionInfo(
        "qualified_opinion_with_explanatory_notes", "保留意见与解释性说明", True, "high"
    ),
    "adverse_opinion": AuditOpinionInfo("adverse_opinion", "否定意见", True, "critical"),
    "disclaimer_of_opinion": AuditOpinionInfo("disclaimer_of_opinion", "拒绝表示意见", True, "critical"),
    "explanatory_statement": AuditOpinionInfo("explanatory_statement", "解释性说明", True, "medium"),
    "unable_to_express_an_opinion": AuditOpinionInfo(
        "unable_to_express_an_opinion", "无法表示意见", True, "critical"
    ),
    "unqualified_opinion_with_highlighted_matter_paragraph": AuditOpinionInfo(
        "unqualified_opinion_with_highlighted_matter_paragraph", "带强调事项段的无保留意见", True, "medium"
    ),
}


def classify_audit_opinion(opinion_type: str | None) -> AuditOpinionInfo | None:
    """Look up canonical audit opinion metadata; returns None if undisclosed."""
    if not opinion_type or not isinstance(opinion_type, str):
        return None
    key = opinion_type.strip()
    if not key:
        return None
    return AUDIT_OPINION_MAP.get(
        key,
        AuditOpinionInfo(key, f"未知审计意见({key})", True, "high"),
    )


def build_metrics_list(
    internal_metrics: Iterable[str],
    granularity: str,
    calc_type: str,
    *,
    allow_restated_tr: bool = False,
) -> list[str]:
    """Construct a PIT-safe Lixinger ``metricsList`` for a single granularity and calc type."""
    gran = granularity.strip().lower()
    calc = calc_type.strip().lower()
    if gran not in VALID_GRANULARITIES:
        raise ValueError(f"Unsupported granularity {granularity!r}; expected one of {sorted(VALID_GRANULARITIES)}")
    if calc not in VALID_CALC_TYPES:
        raise ValueError(f"Unsupported calc_type {calc_type!r}; expected one of {sorted(VALID_CALC_TYPES)}")
    if calc.endswith("_r") and not allow_restated_tr:
        raise ValueError(
            f"Restated calc_type {calc!r} is forbidden in strict PIT mode unless allow_restated_tr=True"
        )

    metrics_list: list[str] = []
    seen: set[str] = set()
    for metric_name in internal_metrics:
        if "." in metric_name:
            raise ValueError(
                f"Do not pass raw prefixed metric {metric_name!r}; pass canonical internal metric names only"
            )
        spec = LIXINGER_NON_FINANCIAL_FIELDS.get(metric_name)
        if spec is None:
            raise KeyError(f"Unknown internal metric {metric_name!r} in Lixinger field dictionary")
        if spec.is_balance_sheet and calc == "ttm":
            raise ValueError(f"Balance sheet metric {metric_name!r} cannot use calc_type='ttm'")
        formatted = f"{gran}.{spec.lixinger_field}.{calc}"
        if formatted not in seen:
            seen.add(formatted)
            metrics_list.append(formatted)
    if not metrics_list:
        raise ValueError("internal_metrics must contain at least one metric")
    return metrics_list


__all__ = [
    "AUDIT_OPINION_MAP",
    "LIXINGER_NON_FINANCIAL_FIELDS",
    "AuditOpinionInfo",
    "FieldSpec",
    "build_metrics_list",
    "classify_audit_opinion",
]
