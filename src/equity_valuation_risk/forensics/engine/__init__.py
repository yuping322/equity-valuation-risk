"""Fundamental Forensics v2.0 core engine package."""

from .scoring import (
    PointSignal,
    band,
    classify_sector_profile,
    compute_fragility_score,
    score_cash_debt_paradox,
    score_ocf_ni_quadrant,
)
from .combos import compute_combo_score
from .graph import build_monitor_plan, build_red_flag_graph, build_scorecard
from .gate import build_forensics_gate
from .peer_norm import apply_cross_sectional_peer_normalization, canonical_peer_group

__all__ = [
    "PointSignal",
    "band",
    "classify_sector_profile",
    "compute_fragility_score",
    "score_cash_debt_paradox",
    "score_ocf_ni_quadrant",
    "compute_combo_score",
    "build_red_flag_graph",
    "build_scorecard",
    "build_monitor_plan",
    "build_forensics_gate",
    "apply_cross_sectional_peer_normalization",
    "canonical_peer_group",
]
