from __future__ import annotations

from dataclasses import dataclass

from .models import EarningsEventSnapshot, GateAction, GateResult


@dataclass
class GateConfig:
    enable_distribution_gate: bool = True         # 高开低走派发
    enable_lhb_gate: bool = True                  # 龙虎榜一日游
    enable_stale_consensus_gate: bool = True      # 一致预期滞后
    enable_overbought_gate: bool = True           # 涨幅透支保护
    enable_valuation_ceiling_gate: bool = True    # 估值天花板保护 (failure_patterns.json)
    enable_st_gate: bool = True                   # ST / 退市风险股拦截
    enable_tiny_profit_gate: bool = True          # 微利低基数噪音降权

    max_open_gap_for_drop: float = 0.05
    min_forecast_np_wan: float = 1000.0           # 低于 1000 万元视为微利低基数
    min_intraday_drop: float = -0.03
    max_upper_shadow: float = 2.0
    max_vol_ratio_on_shadow: float = 2.5
    min_analyst_count: int = 3
    max_consensus_age_days: int = 90
    max_pre_10d_return: float = 0.20
    max_valuation_percentile: float = 0.90

    @classmethod
    def fundamental_only(cls) -> GateConfig:
        """纯主观基本面模式：关闭龙虎榜/上影线/一字板等短线交易门禁，保留一致预期滞后与估值天花板。"""
        return cls(
            enable_distribution_gate=False,
            enable_lhb_gate=False,
            enable_overbought_gate=False,
            enable_stale_consensus_gate=True,
            enable_valuation_ceiling_gate=True,
            enable_st_gate=True,
            enable_tiny_profit_gate=True,
        )


class FailureModeGates:
    def __init__(self, config: GateConfig | None = None):
        self.cfg = config or GateConfig()

    def evaluate(self, ev: EarningsEventSnapshot) -> GateResult:
        reasons: list[str] = []
        risk_tags: list[str] = []
        action = GateAction.PASS
        multiplier = 1.0
        hard_vetoed = False

        # 0. ST / 退市风险股拦截 (Hard Veto)
        if self.cfg.enable_st_gate:
            import re

            raw_name = (ev.stock_name or "").strip()
            name_upper = raw_name.upper().replace(" ", "")
            if (
                re.search(r"(?:^|\s)(?:\*ST|S\*ST|SST|ST(?![A-Z]))", raw_name, re.IGNORECASE)
                or "*ST" in name_upper
                or "退" in name_upper
            ):
                hard_vetoed = True
                reasons.append(f"ST/退市风险股拦截({ev.stock_name})")
                risk_tags.append("st_delist_risk")

        # 1. 涨幅透支保护 (Hard Veto)
        if self.cfg.enable_overbought_gate:
            if ev.t0_is_limit_up_one_word:
                hard_vetoed = True
                reasons.append("T0 一字涨停无法建仓")
                risk_tags.append("limit_up_one_word")
            if ev.pre_10d_return > self.cfg.max_pre_10d_return:
                hard_vetoed = True
                reasons.append(f"公告前10日涨幅透支({ev.pre_10d_return:.1%})")
                risk_tags.append("pre_event_overbought")

        # 2. 高开低走派发 (Hard Veto)
        if self.cfg.enable_distribution_gate:
            cond_gap_drop = (
                ev.t0_open_gap > self.cfg.max_open_gap_for_drop
                and ev.t0_intraday_return < self.cfg.min_intraday_drop
            )
            cond_shadow_vol = (
                ev.t0_upper_shadow_ratio > self.cfg.max_upper_shadow
                and ev.t0_vol_ratio_20d > self.cfg.max_vol_ratio_on_shadow
            )
            if cond_gap_drop or cond_shadow_vol:
                hard_vetoed = True
                reasons.append(
                    f"高开低走派发(gap={ev.t0_open_gap:.1%}, "
                    f"intraday={ev.t0_intraday_return:.1%}, "
                    f"shadow={ev.t0_upper_shadow_ratio:.1f})"
                )
                risk_tags.append("distribution_selloff")

        # 3. 龙虎榜一日游 (Hard Veto)
        if self.cfg.enable_lhb_gate and ev.on_lhb:
            inst_dump = (not ev.lhb_inst_buy_exists) and ev.lhb_inst_sell_exists
            hot_money_net_sell = (not ev.lhb_inst_buy_exists) and (ev.lhb_net_buy_amount < 0)
            if inst_dump or hot_money_net_sell:
                hard_vetoed = True
                reasons.append("龙虎榜一日游(无机构接盘且净卖出/机构派发)")
                risk_tags.append("crowded_lhb")

        # 4. 一致预期滞后 (Soft Downgrade)
        if self.cfg.enable_stale_consensus_gate:
            is_stale = (
                ev.analyst_count < self.cfg.min_analyst_count
                or ev.days_since_consensus_update > self.cfg.max_consensus_age_days
            )
            if is_stale:
                if not hard_vetoed:
                    action = GateAction.SOFT_DOWNGRADE
                    multiplier *= 0.60
                reasons.append(
                    f"一致预期滞后(覆盖={ev.analyst_count}家, 更新={ev.days_since_consensus_update}天前)"
                )
                risk_tags.append("stale_consensus")

        # 5. 估值天花板 (Soft Downgrade，来自 failure_patterns.json)
        if (
            self.cfg.enable_valuation_ceiling_gate
            and ev.valuation_percentile is not None
            and ev.valuation_percentile > self.cfg.max_valuation_percentile
        ):
            if not hard_vetoed:
                action = GateAction.SOFT_DOWNGRADE
                multiplier *= 0.75
            reasons.append(f"估值天花板(历史分位={ev.valuation_percentile:.0%})")
            risk_tags.append("valuation_ceiling")

        # 6. 微利低基数噪音降权 (Soft Downgrade)
        if (
            self.cfg.enable_tiny_profit_gate
            and 0 < ev.forecast_np_mid < self.cfg.min_forecast_np_wan
        ):
            if not hard_vetoed:
                action = GateAction.SOFT_DOWNGRADE
                multiplier *= 0.70
            reasons.append(
                f"微利低基数噪音(预告归母仅{ev.forecast_np_mid:.1f}万 < {self.cfg.min_forecast_np_wan:.0f}万)"
            )
            risk_tags.append("tiny_profit_base")

        # 7. 上年同期极低基数提示（仅标红提示，不否决不降权，便于主观复核）
        anchor = ev.consensus_np if ev.consensus_np is not None else ev.implied_anchor_np
        if anchor is not None and abs(anchor) < 500.0:
            risk_tags.append(f"low_prior_base(锚={anchor:.1f}万)")

        if hard_vetoed:
            return GateResult(
                action=GateAction.HARD_VETO,
                multiplier=0.0,
                reasons=reasons,
                risk_tags=risk_tags,
            )

        return GateResult(
            action=action,
            multiplier=multiplier,
            reasons=reasons,
            risk_tags=risk_tags,
        )
