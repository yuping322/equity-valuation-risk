from __future__ import annotations

import numpy as np

from equity_valuation_risk.common.numerics import finite_float, safe_float

from .forensics_adapter import ForensicsAdapter
from .gates import FailureModeGates, GateConfig
from .models import (
    EarningsEventSnapshot,
    EvaluationOutcome,
    GateAction,
    GateResult,
    RejectedEvent,
    ScoredCandidate,
)


class ExpectationGapScorer:
    """
    业绩预期差评分引擎。
    支持两种模式：
    - mode="full"（默认，兼容历史回测）：超预期幅度 + 未充分交易度 + 财务成色
    - mode="fundamental"（纯主观基本面模式）：超预期幅度 + 财务成色 + 估值安全边际/预期上修，不依赖短线量价
    """

    def __init__(
        self,
        enable_forensics: bool = True,
        gate_config: GateConfig | None = None,
        mode: str = "full",
        min_gap_threshold: float = 0.05,
    ):
        if mode not in ("full", "fundamental"):
            raise ValueError(f"Unsupported mode: {mode}. Use 'full' or 'fundamental'.")
        self.enable_forensics = enable_forensics
        self.mode = mode
        self.min_gap_threshold = min_gap_threshold
        self.forensics = ForensicsAdapter()
        if gate_config is None and mode == "fundamental":
            gate_config = GateConfig.fundamental_only()
        self.gates = FailureModeGates(gate_config)

    @staticmethod
    def _calc_gap_uncapped(ev: EarningsEventSnapshot) -> float:
        anchor = finite_float(ev.consensus_np if ev.consensus_np is not None else ev.implied_anchor_np)
        mid = finite_float(ev.forecast_np_mid)
        if anchor is None or mid is None or abs(anchor) < 1e-6:
            return 0.0
        gap = (mid - anchor) / abs(anchor)
        if not np.isfinite(gap):
            return 0.0
        return float(gap)

    @classmethod
    def _calc_gap_magnitude(cls, ev: EarningsEventSnapshot) -> float:
        return float(np.clip(cls._calc_gap_uncapped(ev), -1.0, 3.0))

    @staticmethod
    def _calc_under_traded_score(ev: EarningsEventSnapshot) -> float:
        ret = finite_float(ev.t0_close_return)
        vol = finite_float(ev.t0_vol_ratio_20d)
        ret_score = 0.0 if ret is None else max(0.0, 1.0 - abs(ret - 0.045) / 0.075)
        vol_score = 0.0 if vol is None else max(0.0, 1.0 - abs(vol - 1.7) / 1.5)
        return 0.6 * ret_score + 0.4 * vol_score

    @staticmethod
    def _calc_valuation_margin_score(ev: EarningsEventSnapshot) -> float:
        """基本面模式下使用估值分位与上修扩散度刻画安全边际，缺失时返回中性值 0.5。"""
        val_pct = finite_float(ev.valuation_percentile)
        rev_diff = finite_float(ev.revision_up_diffusion)
        val_score = 0.5 if val_pct is None else float(np.clip(1.0 - val_pct, 0.0, 1.0))
        rev_score = 0.5 if rev_diff is None else float(np.clip(rev_diff, 0.0, 1.0))
        return 0.65 * val_score + 0.35 * rev_score

    @staticmethod
    def _calc_absolute_base_score(
        gap_raw: float,
        aux_raw: float,
        f_score: float,
        mode: str,
    ) -> float:
        """
        绝对锚定打分 [10, 100]，用于单标的或极小截面（<=2 只）时避免 z-score 退化为全 50 分。
        - gap_raw: 0.05 -> ~0.10, 0.50 -> ~0.85, >=1.0 -> 1.0
        - f_score: [0, 100] -> [0, 1]
        - aux_raw: [0, 1]（full 模式为 under_traded，fundamental 模式为估值/上修边际）
        """
        gap_norm = float(np.clip(safe_float(gap_raw, 0.0) / 0.60, 0.0, 1.0))
        for_norm = float(np.clip(safe_float(f_score, 0.0) / 100.0, 0.0, 1.0))
        aux_norm = float(np.clip(safe_float(aux_raw, 0.0), 0.0, 1.0))

        if mode == "fundamental":
            composite = 0.50 * gap_norm + 0.30 * for_norm + 0.20 * aux_norm
        else:
            composite = 0.45 * gap_norm + 0.35 * aux_norm + 0.20 * for_norm

        return float(np.clip(20.0 + 80.0 * composite, 10.0, 100.0))

    @staticmethod
    def _zscore(values: list[float]) -> list[float]:
        arr = np.array(values, dtype=float)
        finite_mask = np.isfinite(arr)
        finite_vals = arr[finite_mask]
        if len(finite_vals) <= 1:
            return [0.0] * len(arr)
        std = float(np.std(finite_vals))
        if not np.isfinite(std) or std < 1e-8:
            return [0.0] * len(arr)
        mean = float(np.mean(finite_vals))
        out = np.zeros(len(arr), dtype=float)
        out[finite_mask] = (finite_vals - mean) / std
        return out.tolist()

    def evaluate_all(self, events: list[EarningsEventSnapshot]) -> EvaluationOutcome:
        """全量评估：保留通过榜、被门禁拦截清单、以及未达超预期阈值清单。"""
        passed_items = []
        vetoed: list[RejectedEvent] = []
        below_threshold: list[RejectedEvent] = []

        for ev in events:
            gap_raw = self._calc_gap_magnitude(ev)

            if self.enable_forensics:
                f_gate, f_score, w_cap = self.forensics.evaluate(ev)
                if f_gate.action == GateAction.HARD_VETO:
                    vetoed.append(
                        RejectedEvent(
                            snapshot=ev,
                            stage="forensics_veto",
                            gap_magnitude_raw=gap_raw,
                            forensics_score=f_score,
                            gate_result=f_gate,
                        )
                    )
                    continue
            else:
                f_gate, f_score, w_cap = GateResult(GateAction.PASS), 50.0, 0.10

            m_gate = self.gates.evaluate(ev)
            if m_gate.action == GateAction.HARD_VETO:
                combined_veto = GateResult(
                    action=GateAction.HARD_VETO,
                    multiplier=0.0,
                    reasons=f_gate.reasons + m_gate.reasons,
                    risk_tags=f_gate.risk_tags + m_gate.risk_tags,
                )
                vetoed.append(
                    RejectedEvent(
                        snapshot=ev,
                        stage="gate_veto",
                        gap_magnitude_raw=gap_raw,
                        forensics_score=f_score,
                        gate_result=combined_veto,
                    )
                )
                continue

            combined_gate = GateResult(
                action=(
                    GateAction.SOFT_DOWNGRADE
                    if (f_gate.action == GateAction.SOFT_DOWNGRADE or m_gate.action == GateAction.SOFT_DOWNGRADE)
                    else GateAction.PASS
                ),
                multiplier=f_gate.multiplier * m_gate.multiplier,
                reasons=f_gate.reasons + m_gate.reasons,
                risk_tags=f_gate.risk_tags + m_gate.risk_tags,
            )

            if gap_raw <= self.min_gap_threshold:
                below_threshold.append(
                    RejectedEvent(
                        snapshot=ev,
                        stage="below_threshold",
                        gap_magnitude_raw=gap_raw,
                        forensics_score=f_score,
                        gate_result=combined_gate,
                    )
                )
                continue

            ut_raw = (
                self._calc_valuation_margin_score(ev)
                if self.mode == "fundamental"
                else self._calc_under_traded_score(ev)
            )
            passed_items.append((ev, combined_gate, f_score, w_cap, gap_raw, ut_raw))

        if not passed_items:
            return EvaluationOutcome(passed=[], vetoed=vetoed, below_threshold=below_threshold)

        use_cross_section = len(passed_items) >= 3
        if use_cross_section and self.mode == "fundamental":
            # 基本面模式下使用 log1p 压缩极端增速，既防异常值主导，又避免 >=300% 标的分数完全并列
            gap_signal = [float(np.log1p(max(0.0, min(self._calc_gap_uncapped(x[0]), 50.0)))) for x in passed_items]
            z_gap = self._zscore(gap_signal)
        else:
            z_gap = self._zscore([x[4] for x in passed_items]) if use_cross_section else [0.0] * len(passed_items)
        z_ut = self._zscore([x[5] for x in passed_items]) if use_cross_section else [0.0] * len(passed_items)
        z_for = self._zscore([x[2] for x in passed_items]) if use_cross_section else [0.0] * len(passed_items)

        candidates: list[ScoredCandidate] = []
        for idx, (ev, gate, f_score, w_cap, gap_raw, ut_raw) in enumerate(passed_items):
            if use_cross_section:
                if self.mode == "fundamental":
                    raw_z = 0.50 * z_gap[idx] + 0.30 * z_for[idx] + 0.20 * z_ut[idx]
                else:
                    raw_z = 0.45 * z_gap[idx] + 0.35 * z_ut[idx] + 0.20 * z_for[idx]
                base_score = float(np.clip(50.0 + 15.0 * raw_z, 10.0, 100.0))
                scoring_method = "cross_section_zscore"
            else:
                base_score = self._calc_absolute_base_score(gap_raw, ut_raw, f_score, self.mode)
                scoring_method = "absolute_anchor"

            final_score = base_score * gate.multiplier

            candidates.append(
                ScoredCandidate(
                    snapshot=ev,
                    gate_result=gate,
                    forensics_score=f_score,
                    gap_magnitude_raw=gap_raw,
                    under_traded_raw=ut_raw,
                    final_score=round(final_score, 4),
                    weight_cap=w_cap,
                    details={
                        "mode": self.mode,
                        "scoring_method": scoring_method,
                        "z_gap": round(z_gap[idx], 3),
                        "z_under_traded": round(z_ut[idx], 3),
                        "z_forensics": round(z_for[idx], 3),
                        "base_score": round(base_score, 2),
                    },
                )
            )

        candidates.sort(key=self._candidate_sort_key)
        return EvaluationOutcome(passed=candidates, vetoed=vetoed, below_threshold=below_threshold)

    @staticmethod
    def _candidate_sort_key(c: ScoredCandidate) -> tuple[float, int, float, float, str]:
        """
        确定性多级排序键（升序）：
        1. final_score 降序
        2. 非极低基数（无 low_prior_base 标签）优先于极低基数扭亏
        3. 预告归母净利润绝对体量（万元）降序
        4. 财务成色 forensics_score 降序
        5. stock_code 升序
        """
        has_low_prior_base = any(
            t.startswith("low_prior_base") for t in c.gate_result.risk_tags
        )
        np_mid = c.snapshot.forecast_np_mid
        profit_scale = float(np_mid) if np_mid is not None and np.isfinite(np_mid) else -float("inf")
        final_s = float(c.final_score) if np.isfinite(c.final_score) else -float("inf")
        forensics_s = float(c.forensics_score) if np.isfinite(c.forensics_score) else -float("inf")
        return (
            -final_s,
            1 if has_low_prior_base else 0,
            -profit_scale,
            -forensics_s,
            c.snapshot.stock_code,
        )

    def rank(self, events: list[EarningsEventSnapshot]) -> list[ScoredCandidate]:
        """兼容历史接口：仅返回通过门禁的排序候选列表。"""
        return self.evaluate_all(events).passed
