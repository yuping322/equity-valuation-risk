"""Tests for P2.3 Red-Team Short-Seller Engine and P2.4 Variant Perception & Catalyst Clock."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.deep_research.red_team import (
    ALLOWED_RED_TEAM_SUBDIRS,
    RedTeamIsolationError,
    adjudicate_red_team,
    assert_red_team_path_allowed,
    scaffold_red_team_memo,
    scaffold_red_team_packet,
)
from equity_valuation_risk.deep_research.variant_perception import (
    build_variant_perception,
    evaluate_catalyst_clock,
)


def _populate_case_with_allowed_and_forbidden_files(case_dir: Path) -> Path:
    """Create files in all 5 allowlisted dirs plus a canary file in competitive_positioning/."""
    for subdir in ALLOWED_RED_TEAM_SUBDIRS:
        target = case_dir / subdir
        target.mkdir(parents=True, exist_ok=True)
        (target / "sample.json").write_text(
            json.dumps({"source": subdir, "ok": True}),
            encoding="utf-8",
        )

    cpe_dir = case_dir / "competitive_positioning"
    cpe_dir.mkdir(parents=True, exist_ok=True)
    canary = cpe_dir / "verdict.json"
    canary.write_text(
        json.dumps({"moat": "CANARY_SECRET_MOAT_DO_NOT_READ", "position": "leader"}),
        encoding="utf-8",
    )
    return canary


# ---------------------------------------------------------------------------
# P2.3 Physical Isolation Tests
# ---------------------------------------------------------------------------


def test_red_team_packet_physical_isolation_never_reads_competitive_positioning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_dir = tmp_path / "case_20261216_600519"
    canary = _populate_case_with_allowed_and_forbidden_files(case_dir)

    real_read_text = Path.read_text
    real_open = Path.open
    opened_paths: list[str] = []

    def guarded_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        opened_paths.append(str(self))
        if "competitive_positioning" in self.parts:
            raise AssertionError(f"Physical isolation breached! Attempted read_text on {self}")
        return real_read_text(self, *args, **kwargs)

    def guarded_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        opened_paths.append(str(self))
        if "competitive_positioning" in self.parts:
            raise AssertionError(f"Physical isolation breached! Attempted open on {self}")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)
    monkeypatch.setattr(Path, "open", guarded_open)

    packet = scaffold_red_team_packet(case_dir)

    assert canary.is_file()
    assert packet["isolation_policy"]["competitive_positioning_excluded"] is True
    assert set(packet["sources"].keys()) == set(ALLOWED_RED_TEAM_SUBDIRS)
    assert len(packet["included_files"]) == len(ALLOWED_RED_TEAM_SUBDIRS)
    for rel_path in packet["included_files"]:
        assert "competitive_positioning" not in rel_path
    assert "CANARY_SECRET_MOAT_DO_NOT_READ" not in json.dumps(packet)
    assert all("competitive_positioning" not in p for p in opened_paths)
    assert (case_dir / "red_team" / "input_packet.json").is_file()


def test_red_team_path_guard_blocks_forbidden_traversal_and_symlinks(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_20261216_000001"
    canary = _populate_case_with_allowed_and_forbidden_files(case_dir)

    # Direct forbidden path
    with pytest.raises(RedTeamIsolationError):
        assert_red_team_path_allowed(case_dir, case_dir / "competitive_positioning" / "verdict.json")

    # Path traversal from an allowed subdir into competitive_positioning/
    with pytest.raises(RedTeamIsolationError):
        assert_red_team_path_allowed(
            case_dir,
            case_dir / "raw" / "evr" / ".." / ".." / "competitive_positioning" / "verdict.json",
        )

    # Non-allowlisted directory (e.g. integrated/)
    with pytest.raises(RedTeamIsolationError):
        assert_red_team_path_allowed(case_dir, case_dir / "integrated" / "ic_memo.md")

    # Symlink placed inside an allowed subdir pointing to competitive_positioning/
    symlink_path = case_dir / "raw" / "evr" / "sneaky_link.json"
    symlink_path.symlink_to(canary)
    with pytest.raises(RedTeamIsolationError):
        scaffold_red_team_packet(case_dir)


# ---------------------------------------------------------------------------
# P2.3 Red-Team Memo Scaffolding & Adjudication Tests
# ---------------------------------------------------------------------------


def test_scaffold_red_team_memo_schema_and_overwrite_guard(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_20261216_600519"
    memo_path = scaffold_red_team_memo(
        case_dir,
        ticker="600519.SH",
        company_name="贵州茅台",
        as_of_date="2026-12-16",
        overwrite=False,
    )
    assert memo_path == case_dir / "red_team" / "memo.json"
    assert memo_path.is_file()

    memo = json.loads(memo_path.read_text(encoding="utf-8"))
    assert memo["subject"]["ticker"] == "600519.SH"
    assert memo["subject"]["as_of_date"] == "2026-12-16"
    assert len(memo["pre_mortem_scenarios"]) >= 3
    for sc in memo["pre_mortem_scenarios"]:
        for key in ("id", "probability_tier", "causal_chain", "estimated_downside_pct", "severity"):
            assert key in sc
    assert memo["market_bear_thesis"]
    assert 3 <= len(memo["kill_criteria"]) <= 5
    assert memo["rebuttals"] == []

    # Verify overwrite=False preserves edits
    memo["market_bear_thesis"]["headline"] = "Custom Bear Headline"
    memo_path.write_text(json.dumps(memo, ensure_ascii=False), encoding="utf-8")
    scaffold_red_team_memo(
        case_dir,
        ticker="600519.SH",
        company_name="贵州茅台",
        as_of_date="2026-12-16",
        overwrite=False,
    )
    reloaded = json.loads(memo_path.read_text(encoding="utf-8"))
    assert reloaded["market_bear_thesis"]["headline"] == "Custom Bear Headline"

    # Verify overwrite=True resets
    scaffold_red_team_memo(
        case_dir,
        ticker="600519.SH",
        company_name="贵州茅台",
        as_of_date="2026-12-16",
        overwrite=True,
    )
    reset_memo = json.loads(memo_path.read_text(encoding="utf-8"))
    assert reset_memo["market_bear_thesis"]["headline"] != "Custom Bear Headline"


def test_adjudicate_red_team_enforces_tier1_tier2_evidence_gate(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_20261216_300750"
    memo_path = scaffold_red_team_memo(
        case_dir,
        ticker="300750.SZ",
        company_name="宁德时代",
        as_of_date="2026-12-16",
    )
    base_memo = json.loads(memo_path.read_text(encoding="utf-8"))

    # 1. Fresh scaffold (unrebutted critical PM-01 and high PM-02) -> AVOID
    res_unrebutted = adjudicate_red_team(base_memo)
    assert res_unrebutted["buy_allowed"] is False
    assert res_unrebutted["recommended_cap_rating"] == "AVOID"
    assert res_unrebutted["unrebutted_critical"] == ["PM-01"]
    assert res_unrebutted["unrebutted_high"] == ["PM-02"]

    # 2. Tier 3 media/rumor rebuttals MUST be rejected by facts_schema.validate_evidence_tier_for_action
    media_memo = json.loads(json.dumps(base_memo))
    media_memo["rebuttals"] = [
        {
            "scenario_id": "PM-01",
            "rebuttal": "Financial press article claims receivables are healthy.",
            "evidence": [{"source_tier": "tier1_financial_media", "summary": "Media commentary"}],
        },
        {
            "scenario_id": "PM-02",
            "rebuttal": "Channel rumor suggests prices stabilized.",
            "evidence": [{"source_tier": "unverified_rumor", "summary": "WeChat channel check"}],
        },
    ]
    res_media = adjudicate_red_team(media_memo)
    assert res_media["buy_allowed"] is False
    assert res_media["recommended_cap_rating"] == "AVOID"
    assert res_media["unrebutted_critical"] == ["PM-01"]
    assert res_media["unrebutted_high"] == ["PM-02"]
    assert any(issue["code"] == "insufficient_evidence_tier" for issue in res_media["issues"])

    # 3. Critical rebutted with official_filing/exchange_disclosure, high still unrebutted -> WATCH
    partial_memo = json.loads(json.dumps(base_memo))
    partial_memo["rebuttals"] = [
        {
            "scenario_id": "PM-01",
            "rebuttal": "Audited 2025 annual report shows OCF/NI at 1.18x with declining DSO.",
            "evidence": [
                {
                    "source_tier": "exchange_disclosure",
                    "source_url": "https://www.szse.cn/disclosure/2025_ar.pdf",
                }
            ],
        }
    ]
    res_partial = adjudicate_red_team(partial_memo)
    assert res_partial["buy_allowed"] is False
    assert res_partial["recommended_cap_rating"] == "WATCH"
    assert res_partial["unrebutted_critical"] == []
    assert res_partial["unrebutted_high"] == ["PM-02"]

    # 4. Both critical and high rebutted with Tier 1 / Tier 2 authoritative evidence -> BUY
    full_memo = json.loads(json.dumps(partial_memo))
    full_memo["rebuttals"].append(
        {
            "scenario_id": "PM-02",
            "rebuttal": "Industry association utilization and ASP data show margin floor holding.",
            "evidence": [
                {
                    "source_tier": "industry_authority",
                    "source_url": "https://www.caam.org.cn/stats/2026_q3",
                }
            ],
        }
    )
    res_full = adjudicate_red_team(full_memo)
    assert res_full["buy_allowed"] is True
    assert res_full["recommended_cap_rating"] == "BUY"
    assert res_full["unrebutted_critical"] == []
    assert res_full["unrebutted_high"] == []
    assert res_full["issues"] == []

    # 5. Isolation breach overrides even fully rebutted memo -> AVOID
    breached_memo = json.loads(json.dumps(full_memo))
    breached_memo["isolation_attestation"]["competitive_positioning_accessed"] = True
    res_breach = adjudicate_red_team(breached_memo)
    assert res_breach["buy_allowed"] is False
    assert res_breach["recommended_cap_rating"] == "AVOID"
    assert any(issue["code"] == "isolation_violation" for issue in res_breach["issues"])


# ---------------------------------------------------------------------------
# P2.4 Variant Perception & 18-Month Catalyst Clock Tests
# ---------------------------------------------------------------------------


def test_variant_perception_blocks_buy_without_actionable_18m_catalyst(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_20261216_600519"
    vp_no_cat = build_variant_perception(
        ticker="600519.SH",
        company_name="贵州茅台",
        as_of_date="2026-12-16",
        priced_in_assumptions={
            "implied_revenue_cagr_pct": 6.0,
            "consensus_narrative": "Market prices in structural slowdown to single-digit growth.",
        },
        variant_view={
            "core_thesis": "Direct-to-consumer mix shift sustains 10% FCF compounding.",
            "why_market_is_wrong": "Consensus extrapolates cyclical inventory destocking.",
        },
        catalysts=[],
        case_dir=case_dir,
    )
    assert (case_dir / "integrated" / "variant_perception.json").is_file()

    eval_no_cat = evaluate_catalyst_clock(vp_no_cat)
    assert eval_no_cat["has_priced_in_assumptions"] is True
    assert eval_no_cat["has_variant_view"] is True
    assert eval_no_cat["has_actionable_catalyst_18m"] is False
    assert eval_no_cat["buy_allowed_by_catalyst"] is False
    assert eval_no_cat["value_trap_warning"] is True
    assert eval_no_cat["recommended_cap_rating"] == "WATCH"


def test_variant_perception_catalyst_window_and_verifiability_checks() -> None:
    base_kwargs: dict[str, Any] = {
        "ticker": "00700.HK",
        "company_name": "腾讯控股",
        "as_of_date": "2026-12-16",
        "priced_in_assumptions": {"implied_revenue_cagr_pct": 8.0, "consensus_narrative": "Slow ads"},
        "variant_view": {"core_thesis": "AI ad targeting lifts eCPM", "why_market_is_wrong": "Lagging sell-side"},
    }

    # Catalyst beyond 18 months + unverifiable catalyst within 18 months -> still blocked
    vp_blocked = build_variant_perception(
        **base_kwargs,
        catalysts=[
            {
                "id": "CAT-FAR",
                "event": "New overseas studio flagship release",
                "expected_date": "2028-12-20",  # > 24 months after 2026-12-16
                "verification_metric": "Official launch announcement & grossing rank",
            },
            {
                "id": "CAT-VAGUE",
                "event": "General market sentiment recovery",
                "expected_months": 6,
                "verifiable": False,
            },
            {
                "id": "CAT-NEG",
                "event": "Potential regulatory fine",
                "expected_months": 4,
                "verification_metric": "Official filing",
                "impact_direction": "negative",
            },
        ],
    )
    res_blocked = evaluate_catalyst_clock(vp_blocked)
    assert res_blocked["has_actionable_catalyst_18m"] is False
    assert res_blocked["buy_allowed_by_catalyst"] is False
    assert len(res_blocked["out_of_window_catalysts"]) == 1
    assert len(res_blocked["unverifiable_catalysts"]) == 1

    # Add a verifiable positive catalyst within 18 months -> BUY allowed
    vp_pass = build_variant_perception(
        **base_kwargs,
        catalysts=[
            {
                "id": "CAT-01",
                "event": "Q2 2027 earnings showing video-account ad margin inflection",
                "expected_date": "2027-08-15",  # ~8 months after 2026-12-16
                "verification_metric": "Online advertising gross margin >= 58% in HKEX interim filing",
            }
        ],
    )
    res_pass = evaluate_catalyst_clock(vp_pass)
    assert res_pass["has_actionable_catalyst_18m"] is True
    assert res_pass["buy_allowed_by_catalyst"] is True
    assert res_pass["value_trap_warning"] is False
    assert res_pass["recommended_cap_rating"] == "BUY"
    assert len(res_pass["actionable_catalysts"]) == 1

    # Missing variant_view still blocks BUY even with a valid 18m catalyst
    vp_missing_view = build_variant_perception(
        ticker="00700.HK",
        as_of_date="2026-12-16",
        priced_in_assumptions={"implied_revenue_cagr_pct": 8.0},
        variant_view={},
        catalysts=vp_pass["catalysts"],
    )
    res_missing_view = evaluate_catalyst_clock(vp_missing_view)
    assert res_missing_view["has_actionable_catalyst_18m"] is True
    assert res_missing_view["has_variant_view"] is False
    assert res_missing_view["buy_allowed_by_catalyst"] is False


def test_red_team_skill_file_enforces_physical_isolation_rule() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    skill_path = repo_root / "agent_skills" / "deep_research" / "skills" / "red-team-short-seller" / "SKILL.md"
    assert skill_path.is_file()
    content = skill_path.read_text(encoding="utf-8")
    assert "competitive_positioning/" in content
    assert "Pre-Mortem" in content
    assert "kill_criteria" in content
