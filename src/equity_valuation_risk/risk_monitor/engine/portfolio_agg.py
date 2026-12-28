#!/usr/bin/env python3
"""Portfolio-level risk aggregation, clustering, and action recommendation."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import finite_float, finite_int

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from .evaluator import SEVERITY_RANK, RuleEvalResult
from .registry import FeatureValue


@dataclass
class PortfolioHolding:
    security_id: str
    weight: float          # 0.0 ~ 1.0
    notional_cny: float    # position value in CNY


class PortfolioAggregator:
    """Computes portfolio overlay features (PORT_001), per-stock actions, and risk clusters."""

    def inject_holding_features(
        self,
        holdings: dict[str, PortfolioHolding],
        per_security_features: dict[str, dict[str, FeatureValue]],
        as_of_date: str,
    ) -> None:
        """Populate order_value and size_to_adv on per-security feature maps from portfolio."""
        for sym, h in holdings.items():
            fmap = per_security_features.setdefault(sym, {})
            if "order_value" not in fmap:
                fmap["order_value"] = FeatureValue(
                    value=h.notional_cny,
                    as_of=as_of_date,
                    source="portfolio",
                    quality="ok",
                )
            adv_fv = fmap.get("adv20") or fmap.get("avg_turnover_value_20d")
            adv_val = finite_float(adv_fv.value) if adv_fv else None
            notional_val = finite_float(h.notional_cny)
            if (
                adv_fv is not None
                and adv_val is not None
                and adv_val > 0
                and notional_val is not None
                and notional_val >= 0
                and "size_to_adv" not in fmap
            ):
                fmap["size_to_adv"] = FeatureValue(
                    value=h.notional_cny / float(adv_fv.value),
                    as_of=as_of_date,
                    source="derived:portfolio+adv20",
                    quality=adv_fv.quality,
                )

    def compute_portfolio_features(
        self,
        holdings: dict[str, PortfolioHolding],
        per_security_features: dict[str, dict[str, FeatureValue]],
        as_of_date: str,
        participation_rate: float = 0.10,
    ) -> dict[str, FeatureValue]:
        """Compute the 3 portfolio-level features required by PORT_001."""
        if not holdings:
            return {}

        clean_weights = {
            sym: w
            for sym, h in holdings.items()
            if (w := finite_float(h.weight)) is not None and w > 0.0
        }
        if not clean_weights:
            return {}
        total_w = sum(clean_weights.values())
        eff_part_rate = finite_float(participation_rate)
        if eff_part_rate is None or eff_part_rate <= 0.0:
            eff_part_rate = 0.10
        high_margin_weight = 0.0
        limit_down_weight = 0.0
        weighted_exit_days = 0.0
        covered_exit_w = 0.0

        for sym, w in clean_weights.items():
            h = holdings[sym]
            norm_w = w / total_w
            fmap = per_security_features.get(sym, {})

            margin_fv = fmap.get("margin_balance_to_float_mktcap")
            _m_val = finite_float(margin_fv.value) if margin_fv else None
            if _m_val is not None and _m_val > 0.08:
                high_margin_weight += norm_w

            ld_fv = fmap.get("consecutive_limit_down_days") or fmap.get("down_limit_streak")
            _ld_val = finite_int(ld_fv.value) if ld_fv else None
            if _ld_val is not None and _ld_val >= 1:
                limit_down_weight += norm_w

            adv_fv = fmap.get("adv20") or fmap.get("avg_turnover_value_20d")
            _adv_val = finite_float(adv_fv.value) if adv_fv else None
            _notional = finite_float(h.notional_cny)
            if _adv_val is not None and _adv_val > 0 and _notional is not None and _notional >= 0:
                days_to_exit = _notional / (_adv_val * eff_part_rate)
                weighted_exit_days += norm_w * days_to_exit
                covered_exit_w += norm_w

        exit_days_val = (weighted_exit_days / covered_exit_w) if covered_exit_w > 0 else None

        return {
            "portfolio_exposure_to_high_margin_names": FeatureValue(
                value=round(high_margin_weight, 4),
                as_of=as_of_date,
                source="portfolio_agg",
                quality="ok",
            ),
            "portfolio_liquidity_days_to_exit": FeatureValue(
                value=round(exit_days_val, 2) if exit_days_val is not None else None,
                as_of=as_of_date,
                source="portfolio_agg",
                quality="ok" if exit_days_val is not None else "missing",
            ),
            "portfolio_limit_down_name_ratio": FeatureValue(
                value=round(limit_down_weight, 4),
                as_of=as_of_date,
                source="portfolio_agg",
                quality="ok",
            ),
        }

    @staticmethod
    def recommend_security_action(
        results: list[RuleEvalResult],
        min_coverage_for_keep: float = 0.50,
    ) -> tuple[str, str]:
        """Map triggered rules for one security into (action, highest_severity).

        Actions align with templates/post-selection-risk-clearance-output-template.md:
        - Exclude: any critical alert, or >=2 high alerts, or any triggered cross-dimension rule
        - Reduce: 1 high alert
        - Watch: medium alerts only, or insufficient rule coverage (< min_coverage_for_keep)
        - Keep: no triggered alerts AND sufficient rule coverage
        """
        triggered = [r for r in results if r.triggered]
        if not triggered:
            if not results:
                return "Watch", "low"
            non_degraded = sum(1 for r in results if r.status != "degraded")
            if (non_degraded / len(results)) < min_coverage_for_keep:
                return "Watch", "low"
            return "Keep", "low"

        max_sev = max((r.severity for r in triggered), key=lambda s: SEVERITY_RANK.get(s, 0))
        high_cnt = sum(1 for r in triggered if r.severity == "high")
        has_cross = any(r.rule_type == "cross_dimension" for r in triggered)

        if max_sev == "critical" or high_cnt >= 2 or has_cross:
            return "Exclude", max_sev
        if max_sev == "high":
            return "Reduce", max_sev
        if max_sev == "medium":
            return "Watch", max_sev
        return "Keep", max_sev

    @staticmethod
    def build_risk_clusters(all_results: list[RuleEvalResult]) -> list[dict[str, Any]]:
        """Group triggered alerts by risk dimension to expose portfolio-level risk clusters."""
        clusters: dict[str, set[str]] = defaultdict(set)
        sev_map: dict[str, str] = {}

        for r in all_results:
            if not r.triggered:
                continue
            for dim in r.risk_dimensions:
                clusters[dim].add(r.security_id)
                prev = sev_map.get(dim, "info")
                if SEVERITY_RANK.get(r.severity, 0) > SEVERITY_RANK.get(prev, 0):
                    sev_map[dim] = r.severity

        ranked = sorted(
            clusters.items(),
            key=lambda kv: (len(kv[1]), SEVERITY_RANK.get(sev_map.get(kv[0], "info"), 0)),
            reverse=True,
        )
        return [
            {
                "risk_dimension": dim,
                "members": sorted(members),
                "count": len(members),
                "max_severity": sev_map.get(dim, "medium"),
            }
            for dim, members in ranked
        ]
