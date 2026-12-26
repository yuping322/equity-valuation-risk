from __future__ import annotations

from equity_valuation_risk.common.numerics import finite_float

import math

from .models import EarningsEventSnapshot, GateAction, GateResult


class ForensicsAdapter:
    """对接仓内 fundamental-forensics 的排雷适配层"""

    def evaluate(self, ev: EarningsEventSnapshot) -> tuple[GateResult, float, float]:
        """
        返回: (GateResult, forensics_health_score[0-100], weight_cap)
        即使触发 HARD_VETO，仍完整收集全部风险标签，便于主观研究员复盘所有雷点。
        """
        reasons: list[str] = []
        risk_tags: list[str] = []
        action = GateAction.PASS
        multiplier = 1.0
        health_score = 80.0
        weight_cap = 0.10
        hard_vetoed = False

        # 0. 预告归母净利润亏损或非有限值无条件拦截（防 NaN 绕过 <= 0 比较）
        if ev.forecast_np_mid is not None and (not math.isfinite(ev.forecast_np_mid) or ev.forecast_np_mid <= 0):
            hard_vetoed = True
            action = GateAction.HARD_VETO
            reasons.append(f"业绩亏损: 预告归母净利润({ev.forecast_np_mid:.1f}万)")
            risk_tags.append("negative_profit")

        # 1. 扣非质量校验：
        #    优先使用【扣非金额 / 归母金额】占比（免疫低基数扭亏导致的同比百分比失真），
        #    缺失扣非金额时回退至【扣非同比 vs 归母同比】双重剪刀差校验。
        if not hard_vetoed and ev.forecast_deducted_np_mid is not None and ev.forecast_np_mid is not None:
            if not math.isfinite(ev.forecast_deducted_np_mid) or not math.isfinite(ev.forecast_np_mid):
                hard_vetoed = True
                action = GateAction.HARD_VETO
                reasons.append("业绩预告净利润/扣非数据异常(NaN/Inf)")
                risk_tags.append("invalid_profit_data")
            elif ev.forecast_np_mid <= 0 or ev.forecast_deducted_np_mid <= 0:
                hard_vetoed = True
                action = GateAction.HARD_VETO
                if ev.forecast_np_mid <= 0:
                    reasons.append(f"业绩亏损: 预告归母({ev.forecast_np_mid:.1f}万), 扣非({ev.forecast_deducted_np_mid:.1f}万)")
                    risk_tags.append("negative_profit")
                else:
                    reasons.append(
                        f"非经常性损益伪超预期: 归母盈利({ev.forecast_np_mid:.1f}万) "
                        f"但扣非亏损({ev.forecast_deducted_np_mid:.1f}万)"
                    )
                    risk_tags.append("oneoff_gain")
            elif (
                (_ded_yoy_1 := finite_float(ev.forecast_deducted_np_yoy)) is not None
                and (_np_yoy_1 := finite_float(ev.forecast_np_yoy)) is not None
                and _ded_yoy_1 <= 0
                and _np_yoy_1 <= 0
            ):
                hard_vetoed = True
                action = GateAction.HARD_VETO
                reasons.append(
                    f"业绩负增长: 归母增速({ev.forecast_np_yoy:.1%}) vs 扣非增速({ev.forecast_deducted_np_yoy:.1%})"
                )
                risk_tags.append("negative_growth")
            else:
                core_ratio = ev.forecast_deducted_np_mid / ev.forecast_np_mid
                if core_ratio < 0.65:
                    hard_vetoed = True
                    action = GateAction.HARD_VETO
                    reasons.append(
                        f"非经常性损益伪超预期: 扣非/归母金额占比仅 {core_ratio:.1%} "
                        f"({ev.forecast_deducted_np_mid:.1f}万 / {ev.forecast_np_mid:.1f}万)"
                    )
                    risk_tags.append("oneoff_gain")
                elif core_ratio >= 0.95:
                    health_score += 12.0  # 高纯度主业驱动
                    if core_ratio > 1.50:
                        risk_tags.append(f"large_nonop_loss(扣非/归母={core_ratio:.0%})")
                elif core_ratio >= 0.85:
                    health_score += 8.0   # 较纯主业驱动
                elif core_ratio >= 0.75:
                    health_score += 3.0
                else:
                    health_score -= 5.0
                    risk_tags.append(f"扣非占比偏低({core_ratio:.1%})")
        elif (
            not hard_vetoed
            and (_ded_yoy := finite_float(ev.forecast_deducted_np_yoy)) is not None
            and (_np_yoy := finite_float(ev.forecast_np_yoy)) is not None
        ):
            scissors = _np_yoy - _ded_yoy
            is_negative_core = _ded_yoy <= 0
            is_oneoff_scissors = (
                _np_yoy > 0
                and scissors > 0.30
                and _ded_yoy < _np_yoy * 0.60
            )
            if is_negative_core and _np_yoy <= 0:
                hard_vetoed = True
                action = GateAction.HARD_VETO
                reasons.append(
                    f"业绩负增长: 归母增速({_np_yoy:.1%}) "
                    f"vs 扣非增速({_ded_yoy:.1%})"
                )
                risk_tags.append("negative_growth")
            elif is_negative_core or is_oneoff_scissors:
                hard_vetoed = True
                action = GateAction.HARD_VETO
                reasons.append(
                    f"非经常性损益伪超预期: 归母增速({_np_yoy:.1%}) "
                    f"vs 扣非增速({_ded_yoy:.1%})"
                )
                risk_tags.append("oneoff_gain")
            elif scissors < 0.05 or (_np_yoy > 0 and _ded_yoy >= _np_yoy * 0.90):
                health_score += 10.0  # 主业驱动加分

        elif not hard_vetoed:
            risk_tags.append("missing_deducted_np")

        # 2. 现金流背离降权
        _ocf_np = finite_float(ev.ttm_ocf_to_np)
        _ar_diff = finite_float(ev.ar_yoy_minus_rev_yoy, default=0.0) or 0.0
        if _ocf_np is not None and _ocf_np < 0.50 and _ar_diff > 0.15:
            if not hard_vetoed:
                action = GateAction.SOFT_DOWNGRADE
                multiplier *= 0.70
            health_score -= 25.0
            reasons.append(f"现金流背离: OCF/NP={ev.ttm_ocf_to_np:.2f}")
            risk_tags.append(f"现金流背离(OCF/NP={ev.ttm_ocf_to_np:.2f})")

        # 3. 商誉/存货地雷标红与权重限制
        _gw_eq = finite_float(ev.goodwill_to_equity)
        if _gw_eq is not None and _gw_eq > 0.30:
            risk_tags.append(f"高商誉({_gw_eq:.1%})")
            health_score -= 15.0
            weight_cap = min(0.05, weight_cap)

        _inv_yoy = finite_float(ev.inventory_days_yoy)
        if _inv_yoy is not None and _inv_yoy > 0.20:
            risk_tags.append(f"存货周转恶化(+{_inv_yoy:.1%})")
            health_score -= 10.0
            weight_cap = min(0.05, weight_cap)

        if hard_vetoed:
            return (
                GateResult(
                    action=GateAction.HARD_VETO,
                    multiplier=0.0,
                    reasons=reasons,
                    risk_tags=risk_tags,
                ),
                0.0,
                0.0,
            )

        health_score = max(0.0, min(100.0, health_score))
        return (
            GateResult(
                action=action,
                multiplier=multiplier,
                reasons=reasons,
                risk_tags=risk_tags,
            ),
            health_score,
            weight_cap,
        )
