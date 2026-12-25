"""V3 Dual Guardrails extracted from the 8-year strict PIT validation study.

Pure, zero-I/O deterministic rules shared across subjective screening and core gates:
1. 2-Year Consecutive Stability: prior-year same-period annualized ROE >= 8.0% and OCFPS > 0.
2. Deep-Cyclical Valuation Guardrail: 15 core deep-cyclical industries (plus Shenwan
   broad labels) require finite ``0 < PB <= 2.0`` and ``PE_TTM >= 6.0`` to avoid peak-cycle
   "low PE / high PB" value traps.
"""

from __future__ import annotations

from dataclasses import dataclass

from equity_valuation_risk.common.numerics import finite_float

V3_STABILITY_MIN_PREV_ROE_PCT = 8.0
V3_CYCLICAL_MAX_PB = 2.0
V3_CYCLICAL_MIN_PE = 6.0

# 15 canonical deep-cyclical industries verified in the 8Y strict PIT study
V3_CYCLICAL_CORE_INDUSTRIES: tuple[str, ...] = (
    "煤炭开采",
    "普钢",
    "特种钢",
    "化工原料",
    "农药化肥",
    "铝",
    "铜",
    "小金属",
    "水运",
    "水泥",
    "石油开采",
    "造纸",
    "染料涂料",
    "铅锌",
    "橡胶",
)

# Superset matching both the 15 canonical labels and Shenwan broad sector names
DEEP_CYCLICAL_INDUSTRIES: tuple[str, ...] = (
    *V3_CYCLICAL_CORE_INDUSTRIES,
    "煤炭",
    "钢铁",
    "特钢",
    "有色金属",
    "工业金属",
    "黄金",
    "石油石化",
    "油气开采",
    "基础化工",
    "化学原料",
    "化学制品",
    "化纤",
    "建筑材料",
    "玻璃玻纤",
    "航运港口",
)


@dataclass(frozen=True)
class V3GuardrailResult:
    """Combined outcome of the V3 dual guardrails."""

    passed: bool
    stability_pass: bool
    stability_note: str
    cyclical_pass: bool
    cyclical_note: str
    summary: str


def is_deep_cyclical_industry(industry: str | None) -> bool:
    """Return True if ``industry`` matches a deep-cyclical commodity sector."""
    text = str(industry or "").strip()
    if not text:
        return False
    return any(token in text for token in DEEP_CYCLICAL_INDUSTRIES)


def check_cyclical_v3_guardrail(
    industry: str | None,
    pe_ttm: float | None,
    pb: float | None,
    *,
    max_pb: float = V3_CYCLICAL_MAX_PB,
    min_pe: float = V3_CYCLICAL_MIN_PE,
    require_present: bool = False,
) -> tuple[bool, str]:
    """V3 cyclical peak-earnings guardrail: deep cyclicals require 0 < PB <= max_pb and PE_TTM >= min_pe."""
    if not is_deep_cyclical_industry(industry):
        return True, "非强周期行业"

    reasons: list[str] = []
    pb_val = finite_float(pb)
    pe_val = finite_float(pe_ttm)

    if pb_val is None:
        if require_present:
            reasons.append("强周期缺少有效PB")
    elif pb_val <= 0.0:
        reasons.append("强周期PB<=0(净资产为负/无效)")
    elif pb_val > max_pb:
        reasons.append(f"强周期PB={pb_val:.2f}>{max_pb:.1f}")

    if pe_val is None:
        if require_present:
            reasons.append("强周期缺少有效PE_TTM")
    elif 0.0 < pe_val < min_pe:
        reasons.append(f"强周期PE={pe_val:.2f}<{min_pe:.1f}(景气高点陷阱)")
    elif require_present and pe_val <= 0.0:
        reasons.append("强周期PE<=0(亏损/无效)")

    if reasons:
        return False, "；".join(reasons)
    return True, "通过V3强周期护栏"


def check_v3_stability_guardrail(
    prev_roe_ann_pct: float | None,
    prev_ocfps: float | None,
    *,
    min_prev_roe_pct: float = V3_STABILITY_MIN_PREV_ROE_PCT,
    missing_passes: bool = True,
) -> tuple[bool, str]:
    """V3 2-year consecutive stability filter on prior-year same-period ROE & OCFPS."""
    if prev_roe_ann_pct is None and prev_ocfps is None:
        if missing_passes:
            return True, "未提供上年同期数据（跳过2年稳定滤波）"
        return False, "缺少上年同期ROE/OCFPS数据"

    reasons: list[str] = []
    roe_val = finite_float(prev_roe_ann_pct)
    ocf_val = finite_float(prev_ocfps)

    if roe_val is None:
        reasons.append("上年同期年化ROE缺失或无效")
    elif roe_val < min_prev_roe_pct:
        reasons.append(f"上年同期年化ROE={roe_val:.1f}%<{min_prev_roe_pct:.1f}%")

    if ocf_val is None:
        reasons.append("上年同期OCFPS缺失或无效")
    elif ocf_val <= 0.0:
        reasons.append(f"上年同期OCFPS={ocf_val:.2f}<=0")

    if reasons:
        return False, "；".join(reasons)
    return True, "通过V3连续2年稳定滤波"


def evaluate_v3_dual_guardrail(
    industry: str | None,
    pe_ttm: float | None,
    pb: float | None,
    *,
    prev_roe_ann_pct: float | None = None,
    prev_ocfps: float | None = None,
    require_2y_stable: bool = True,
    require_cyc_guard: bool = True,
    missing_stability_passes: bool = True,
    max_pb: float = V3_CYCLICAL_MAX_PB,
    min_pe: float = V3_CYCLICAL_MIN_PE,
    min_prev_roe_pct: float = V3_STABILITY_MIN_PREV_ROE_PCT,
    require_cyclical_present: bool = False,
) -> V3GuardrailResult:
    """Evaluate both V3 guardrails and return a structured result."""
    stab_ok, stab_note = check_v3_stability_guardrail(
        prev_roe_ann_pct,
        prev_ocfps,
        min_prev_roe_pct=min_prev_roe_pct,
        missing_passes=missing_stability_passes,
    )
    cyc_ok, cyc_note = check_cyclical_v3_guardrail(
        industry,
        pe_ttm,
        pb,
        max_pb=max_pb,
        min_pe=min_pe,
        require_present=require_cyclical_present,
    )

    passed = True
    failed_notes: list[str] = []
    if require_2y_stable and not stab_ok:
        passed = False
        failed_notes.append(stab_note)
    if require_cyc_guard and not cyc_ok:
        passed = False
        failed_notes.append(cyc_note)

    summary = "通过V3双重护栏" if passed else "；".join(failed_notes)
    return V3GuardrailResult(
        passed=passed,
        stability_pass=stab_ok,
        stability_note=stab_note,
        cyclical_pass=cyc_ok,
        cyclical_note=cyc_note,
        summary=summary,
    )


__all__ = [
    "DEEP_CYCLICAL_INDUSTRIES",
    "V3_CYCLICAL_CORE_INDUSTRIES",
    "V3_CYCLICAL_MAX_PB",
    "V3_CYCLICAL_MIN_PE",
    "V3_STABILITY_MIN_PREV_ROE_PCT",
    "V3GuardrailResult",
    "check_cyclical_v3_guardrail",
    "check_v3_stability_guardrail",
    "evaluate_v3_dual_guardrail",
    "is_deep_cyclical_industry",
]
