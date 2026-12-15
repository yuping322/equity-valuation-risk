from __future__ import annotations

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

        # 0. 预告归母净利润亏损无条件拦截（即使未披露扣非金额，减亏但仍亏损的标的也不应进入通过池）
        if ev.forecast_np_mid is not None and ev.forecast_np_mid <= 0:
            hard_vetoed = True
            action = GateAction.HARD_VETO
            reasons.append(f"业绩亏损: 预告归母净利润({ev.forecast_np_mid:.1f}万)")
            risk_tags.append("negative_profit")

        # 1. 扣非质量校验：
        #    优先使用【扣非金额 / 归母金额】占比（免疫低基数扭亏导致的同比百分比失真），
        #    缺失扣非金额时回退至【扣非同比 vs 归母同比】双重剪刀差校验。
        if not hard_vetoed and ev.forecast_deducted_np_mid is not None and ev.forecast_np_mid is not None:
            if ev.forecast_np_mid <= 0 or ev.forecast_deducted_np_mid <= 0:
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
            elif ev.forecast_deducted_np_yoy is not None and ev.forecast_deducted_np_yoy <= 0 and ev.forecast_np_yoy <= 0:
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
        elif not hard_vetoed and ev.forecast_deducted_np_yoy is not None:
            scissors = ev.forecast_np_yoy - ev.forecast_deducted_np_yoy
            is_negative_core = ev.forecast_deducted_np_yoy <= 0
            is_oneoff_scissors = (
                ev.forecast_np_yoy > 0
                and scissors > 0.30
                and ev.forecast_deducted_np_yoy < ev.forecast_np_yoy * 0.60
            )
            if is_negative_core and ev.forecast_np_yoy <= 0:
                hard_vetoed = True
                action = GateAction.HARD_VETO
                reasons.append(
                    f"业绩负增长: 归母增速({ev.forecast_np_yoy:.1%}) "
                    f"vs 扣非增速({ev.forecast_deducted_np_yoy:.1%})"
                )
                risk_tags.append("negative_growth")
            elif is_negative_core or is_oneoff_scissors:
                hard_vetoed = True
                action = GateAction.HARD_VETO
                reasons.append(
                    f"非经常性损益伪超预期: 归母增速({ev.forecast_np_yoy:.1%}) "
                    f"vs 扣非增速({ev.forecast_deducted_np_yoy:.1%})"
                )
                risk_tags.append("oneoff_gain")
            elif scissors < 0.05 or (ev.forecast_np_yoy > 0 and ev.forecast_deducted_np_yoy >= ev.forecast_np_yoy * 0.90):
                health_score += 10.0  # 主业驱动加分

        elif not hard_vetoed:
            risk_tags.append("missing_deducted_np")

        # 2. 现金流背离降权
        if (
            ev.ttm_ocf_to_np is not None
            and ev.ttm_ocf_to_np < 0.50
            and (ev.ar_yoy_minus_rev_yoy or 0.0) > 0.15
        ):
            if not hard_vetoed:
                action = GateAction.SOFT_DOWNGRADE
                multiplier *= 0.70
            health_score -= 25.0
            reasons.append(f"现金流背离: OCF/NP={ev.ttm_ocf_to_np:.2f}")
            risk_tags.append(f"现金流背离(OCF/NP={ev.ttm_ocf_to_np:.2f})")

        # 3. 商誉/存货地雷标红与权重限制
        if ev.goodwill_to_equity is not None and ev.goodwill_to_equity > 0.30:
            risk_tags.append(f"高商誉({ev.goodwill_to_equity:.1%})")
            health_score -= 15.0
            weight_cap = min(weight_cap, 0.05)

        if ev.inventory_days_yoy is not None and ev.inventory_days_yoy > 0.20:
            risk_tags.append(f"存货周转恶化(+{ev.inventory_days_yoy:.1%})")
            health_score -= 10.0
            weight_cap = min(weight_cap, 0.05)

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
