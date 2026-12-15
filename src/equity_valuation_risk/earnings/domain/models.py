from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any


class GateAction(StrEnum):
    PASS = "PASS"
    SOFT_DOWNGRADE = "SOFT_DOWNGRADE"
    HARD_VETO = "HARD_VETO"


@dataclass(frozen=True)
class EarningsEventSnapshot:
    """单标的业绩预告/财报事件 PIT 快照"""
    stock_code: str
    stock_name: str
    notice_datetime: datetime          # 精确公告时间
    t0_trade_date: date                # 映射后的 T0 交易日（盘前归当日，盘中/盘后归次日）
    report_period: str                 # 如 "2026Q4" / "20251231"

    # 预告数据（单位：万元，增速为小数如 0.35 表示 +35%）
    forecast_np_mid: float             # 预告归母净利润中枢
    forecast_np_yoy: float             # 预告归母净利润同比增速
    forecast_deducted_np_yoy: float | None = None  # 预告扣非净利润同比增速
    forecast_deducted_np_mid: float | None = None  # 预告扣非净利润中枢（万元，用于低基数金额占比校验）

    # 一致预期元数据
    consensus_np: float | None = None              # 一致预期净利润
    analyst_count: int = 0                            # 覆盖机构家数
    days_since_consensus_update: int = 999            # 最近更新距公告日天数
    implied_anchor_np: float | None = None         # 无机构覆盖时的隐含预期锚
    revision_up_diffusion: float | None = None     # 一致预期上修扩散度 [0, 1]

    # 估值水位（供主观基本面估值天花板门禁使用）
    valuation_percentile: float | None = None      # 历史估值分位 [0, 1]

    # T0 行情与微观结构（可选，仅 full 模式使用）
    pre_10d_return: float = 0.0        # 公告前 10 个交易日累计涨幅
    t0_open_gap: float = 0.0           # T0 开盘跳空幅度
    t0_intraday_return: float = 0.0    # T0 日内涨跌幅 (close / open - 1)
    t0_close_return: float = 0.0       # T0 收盘涨跌幅
    t0_upper_shadow_ratio: float = 0.0 # 上影线 / 实体长度
    t0_vol_ratio_20d: float = 1.0      # T0 成交额 / 20日均额
    t0_is_limit_up_one_word: bool = False  # 是否一字涨停

    # 龙虎榜明细 (T0/T+1，可选，仅 full 模式使用)
    on_lhb: bool = False
    lhb_inst_buy_exists: bool = False  # 买方前五是否有机构/北向
    lhb_inst_sell_exists: bool = False # 卖方前五是否有机构卖出
    lhb_net_buy_amount: float = 0.0    # 龙虎榜净买入额（万元）

    # 财务排雷基础字段（供 forensics_adapter 使用）
    ttm_ocf_to_np: float | None = None        # TTM 经营现金流 / 净利润
    ar_yoy_minus_rev_yoy: float | None = None # 应收增速 - 营收增速
    goodwill_to_equity: float | None = None   # 商誉 / 净资产
    inventory_days_yoy: float | None = None   # 存货周转天数同比变化


@dataclass
class GateResult:
    action: GateAction
    multiplier: float = 1.0            # 降权系数（如 0.6 / 0.7）
    reasons: list[str] = field(default_factory=list)
    risk_tags: list[str] = field(default_factory=list)


@dataclass
class ScoredCandidate:
    snapshot: EarningsEventSnapshot
    gate_result: GateResult
    forensics_score: float             # 0 ~ 100 基本面成色分
    gap_magnitude_raw: float           # 原始预期差幅度
    under_traded_raw: float            # 原始未充分交易度
    final_score: float                 # 最终综合得分
    weight_cap: float = 0.10           # 单票权重上限
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class RejectedEvent:
    """被门禁拦截或未达超预期阈值的事件记录（便于主观研究复盘）"""
    snapshot: EarningsEventSnapshot
    stage: str                         # "forensics_veto" | "gate_veto" | "below_threshold"
    gap_magnitude_raw: float
    forensics_score: float
    gate_result: GateResult


@dataclass
class EvaluationOutcome:
    """全量评估结果：同时保留通过榜、拦截清单与未达阈值清单"""
    passed: list[ScoredCandidate] = field(default_factory=list)
    vetoed: list[RejectedEvent] = field(default_factory=list)
    below_threshold: list[RejectedEvent] = field(default_factory=list)
