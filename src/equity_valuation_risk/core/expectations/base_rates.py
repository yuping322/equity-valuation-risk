"""Survivorship-adjusted A-share 5-year FCF/earnings CAGR base-rate distributions.

Pure stdlib module (zero external dependencies) providing empirical base-rate
survival probabilities P(g >= g_implied) by sector and supporting registration
of custom historical cross-section distributions.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field


@dataclass(frozen=True)
class BaseRateDistribution:
    """Empirical CDF representation of 5-year annualized growth (CAGR).

    Attributes:
        sector_key: Canonical lowercase identifier (e.g., "consumer_liquor").
        display_name: Human-readable sector name.
        sample_size: Number of firm-window observations in the survivorship-adjusted sample.
        cdf_points: Strictly ascending (cagr, cdf) breakpoints with cdf in [0.0, 1.0].
        aliases: Substring/exact matching keywords (Chinese and English, case-insensitive).
        survivorship_adjusted: Whether delisted/ST firms are included in the left tail.
        source_note: Provenance or calibration note.
    """

    sector_key: str
    display_name: str
    sample_size: int
    cdf_points: tuple[tuple[float, float], ...]
    aliases: tuple[str, ...] = ()
    survivorship_adjusted: bool = True
    source_note: str = "Survivorship-adjusted A-share 5Y rolling FCF/earnings CAGR prior"

    def __post_init__(self) -> None:
        if self.sample_size <= 0:
            raise ValueError(f"sample_size must be positive, got {self.sample_size}")
        if len(self.cdf_points) < 2:
            raise ValueError("cdf_points must contain at least 2 (cagr, cdf) points")
        prev_x: float | None = None
        prev_y: float = -1.0
        for x, y in self.cdf_points:
            if prev_x is not None and x <= prev_x:
                raise ValueError(f"cdf_points must have strictly ascending cagr values: {self.cdf_points}")
            if not (0.0 <= y <= 1.0):
                raise ValueError(f"cdf values must be in [0.0, 1.0], got {y}")
            if y < prev_y:
                raise ValueError(f"cdf values must be non-decreasing: {self.cdf_points}")
            prev_x = x
            prev_y = y

    def cdf(self, cagr: float) -> float:
        """Return empirical CDF P(g <= cagr) via piecewise-linear interpolation."""
        if isinstance(cagr, bool) or not math.isfinite(cagr):
            return float("nan")
        pts = self.cdf_points
        if cagr <= pts[0][0]:
            return pts[0][1]
        if cagr >= pts[-1][0]:
            return pts[-1][1]
        for idx in range(len(pts) - 1):
            x0, y0 = pts[idx]
            x1, y1 = pts[idx + 1]
            if x0 <= cagr <= x1:
                weight = (cagr - x0) / (x1 - x0)
                return y0 + weight * (y1 - y0)
        return pts[-1][1]

    def survival_probability(self, implied_cagr: float) -> float:
        """Return P(g >= implied_cagr) = 1 - CDF(implied_cagr), clamped to [0.0, 1.0]."""
        prob = 1.0 - self.cdf(implied_cagr)
        if not math.isfinite(prob):
            return 0.0
        return max(0.0, min(1.0, prob))

    @classmethod
    def from_samples(
        cls,
        sector_key: str,
        display_name: str,
        samples: Sequence[float],
        aliases: Iterable[str] = (),
        survivorship_adjusted: bool = True,
        source_note: str = "Custom historical cross-section empirical distribution",
    ) -> BaseRateDistribution:
        """Build a BaseRateDistribution directly from historical 5Y CAGR observations."""
        cleaned = sorted(float(x) for x in samples if math.isfinite(float(x)))
        n = len(cleaned)
        if n < 2:
            raise ValueError("At least 2 historical samples are required to build a distribution")

        # Group duplicate values and compute empirical CDF at unique values.
        unique_points: list[tuple[float, float]] = []
        i = 0
        while i < n:
            val = cleaned[i]
            j = i
            while j < n and cleaned[j] == val:
                j += 1
            # Empirical CDF using midpoint / Blom-like continuity on interior, exact bounds at ends.
            # Using (j / n) gives standard empirical CDF; prepend a small left anchor if needed.
            unique_points.append((val, j / n))
            i = j

        if len(unique_points) < 2:
            val = unique_points[0][0]
            unique_points = [(val - 1e-6, 0.0), (val + 1e-6, 1.0)]
        else:
            # Ensure left tail starts at 0.0 slightly below minimum observation
            min_val = unique_points[0][0]
            span = max(1e-4, unique_points[-1][0] - min_val)
            left_anchor = min_val - 0.01 * span
            unique_points.insert(0, (left_anchor, 0.0))

        return cls(
            sector_key=sector_key.strip().lower(),
            display_name=display_name,
            sample_size=n,
            cdf_points=tuple(unique_points),
            aliases=tuple(a.strip().lower() for a in aliases if a.strip()),
            survivorship_adjusted=survivorship_adjusted,
            source_note=source_note,
        )


def _default_distributions() -> dict[str, BaseRateDistribution]:
    """Construct default survivorship-adjusted A-share sector distributions."""
    specs = [
        BaseRateDistribution(
            sector_key="consumer_liquor",
            display_name="Consumer & Liquor",
            sample_size=340,
            cdf_points=(
                (-0.25, 0.00),
                (-0.12, 0.06),
                (-0.03, 0.16),
                (0.03, 0.30),
                (0.08, 0.50),
                (0.14, 0.70),
                (0.22, 0.85),
                (0.32, 0.94),
                (0.45, 0.99),
                (0.60, 1.00),
            ),
            aliases=(
                "consumer",
                "liquor",
                "food",
                "beverage",
                "staples",
                "白酒",
                "食品",
                "饮料",
                "消费",
                "酿酒",
                "乳品",
                "调味品",
                "啤酒",
                "零食",
                "软饮料",
                "社会服务",
                "商贸零售",
                "美容护理",
            ),
        ),
        BaseRateDistribution(
            sector_key="tech_semiconductor",
            display_name="Tech & Semiconductor",
            sample_size=520,
            cdf_points=(
                (-0.40, 0.00),
                (-0.25, 0.10),
                (-0.12, 0.22),
                (-0.02, 0.35),
                (0.07, 0.50),
                (0.16, 0.66),
                (0.26, 0.80),
                (0.38, 0.90),
                (0.55, 0.97),
                (0.75, 1.00),
            ),
            aliases=(
                "tech",
                "technology",
                "semiconductor",
                "software",
                "electronics",
                "telecom",
                "internet",
                "it",
                "半导体",
                "芯片",
                "集成电路",
                "电子",
                "计算机",
                "软件",
                "通信",
                "消费电子",
                "光学光电子",
                "元件",
                "传媒",
            ),
        ),
        BaseRateDistribution(
            sector_key="pharma_healthcare",
            display_name="Pharma & Healthcare",
            sample_size=380,
            cdf_points=(
                (-0.30, 0.00),
                (-0.16, 0.08),
                (-0.06, 0.18),
                (0.01, 0.32),
                (0.07, 0.50),
                (0.14, 0.68),
                (0.22, 0.83),
                (0.33, 0.93),
                (0.48, 0.985),
                (0.65, 1.00),
            ),
            aliases=(
                "pharma",
                "healthcare",
                "biotech",
                "medical",
                "medicine",
                "医药",
                "生物",
                "医疗",
                "制药",
                "化学制药",
                "中药",
                "医疗器械",
                "医疗服务",
                "cxo",
            ),
        ),
        BaseRateDistribution(
            sector_key="manufacturing_industrial",
            display_name="Manufacturing & Industrial",
            sample_size=890,
            cdf_points=(
                (-0.35, 0.00),
                (-0.20, 0.09),
                (-0.10, 0.19),
                (-0.02, 0.33),
                (0.05, 0.50),
                (0.12, 0.69),
                (0.20, 0.83),
                (0.30, 0.93),
                (0.45, 0.985),
                (0.60, 1.00),
            ),
            aliases=(
                "manufacturing",
                "industrial",
                "machinery",
                "auto",
                "automotive",
                "equipment",
                "defense",
                "appliance",
                "制造",
                "机械",
                "汽车",
                "电气",
                "电力设备",
                "军工",
                "国防军工",
                "工业",
                "设备",
                "家电",
                "家用电器",
                "轻工制造",
                "纺织服饰",
                "建筑装饰",
                "通用设备",
                "专用设备",
                "光伏",
                "电池",
            ),
        ),
        BaseRateDistribution(
            sector_key="energy_materials",
            display_name="Energy & Materials",
            sample_size=440,
            cdf_points=(
                (-0.40, 0.00),
                (-0.25, 0.12),
                (-0.13, 0.24),
                (-0.04, 0.37),
                (0.03, 0.50),
                (0.10, 0.68),
                (0.18, 0.82),
                (0.28, 0.92),
                (0.42, 0.98),
                (0.60, 1.00),
            ),
            aliases=(
                "energy",
                "materials",
                "chemicals",
                "mining",
                "steel",
                "oil",
                "coal",
                "metals",
                "能源",
                "煤炭",
                "石油",
                "石油石化",
                "化工",
                "基础化工",
                "钢铁",
                "有色",
                "有色金属",
                "建材",
                "建筑材料",
                "采掘",
                "贵金属",
                "农林牧渔",
            ),
        ),
        BaseRateDistribution(
            sector_key="utilities",
            display_name="Utilities",
            sample_size=180,
            cdf_points=(
                (-0.20, 0.00),
                (-0.10, 0.06),
                (-0.04, 0.16),
                (0.00, 0.30),
                (0.04, 0.50),
                (0.08, 0.72),
                (0.13, 0.87),
                (0.20, 0.95),
                (0.30, 0.99),
                (0.40, 1.00),
            ),
            aliases=(
                "utilities",
                "utility",
                "power",
                "water",
                "gas",
                "electric",
                "infrastructure",
                "公用事业",
                "电力",
                "水务",
                "燃气",
                "环保",
                "交通运输",
                "交运",
                "公路",
                "港口",
                "铁路",
                "航运",
            ),
        ),
        BaseRateDistribution(
            sector_key="default",
            display_name="A-Share All-Market",
            sample_size=2850,
            cdf_points=(
                (-0.35, 0.00),
                (-0.20, 0.08),
                (-0.10, 0.18),
                (-0.02, 0.32),
                (0.05, 0.50),
                (0.12, 0.68),
                (0.20, 0.82),
                (0.30, 0.92),
                (0.45, 0.98),
                (0.65, 1.00),
            ),
            aliases=(
                "default",
                "all_market",
                "all-market",
                "a_share",
                "a-share",
                "全市场",
                "综合",
            ),
        ),
    ]
    return {dist.sector_key: dist for dist in specs}


@dataclass
class BaseRateTable:
    """Registry and lookup table for sector 5-year growth base-rate distributions."""

    distributions: dict[str, BaseRateDistribution] = field(default_factory=_default_distributions)
    default_key: str = "default"

    def register(self, distribution: BaseRateDistribution) -> None:
        """Register or override a sector BaseRateDistribution."""
        self.distributions[distribution.sector_key.strip().lower()] = distribution

    def register_samples(
        self,
        sector_key: str,
        display_name: str,
        samples: Sequence[float],
        aliases: Iterable[str] = (),
        survivorship_adjusted: bool = True,
        source_note: str = "Custom historical cross-section empirical distribution",
    ) -> BaseRateDistribution:
        """Construct from raw historical CAGR samples and register in the table."""
        dist = BaseRateDistribution.from_samples(
            sector_key=sector_key,
            display_name=display_name,
            samples=samples,
            aliases=aliases,
            survivorship_adjusted=survivorship_adjusted,
            source_note=source_note,
        )
        self.register(dist)
        return dist

    def resolve_distribution(self, industry: str | None) -> BaseRateDistribution:
        """Resolve an industry label (Shenwan L1/L2/L3 or English) to a BaseRateDistribution."""
        if industry:
            normalized = industry.strip().lower()
            if normalized in self.distributions:
                return self.distributions[normalized]

            # Exact alias match first
            for key, dist in self.distributions.items():
                if key == self.default_key:
                    continue
                if normalized == dist.display_name.lower() or normalized in dist.aliases:
                    return dist

            # Substring alias match (longest alias wins for specificity)
            best_match: tuple[int, BaseRateDistribution] | None = None
            for key, dist in self.distributions.items():
                if key == self.default_key:
                    continue
                for alias in dist.aliases:
                    if not alias:
                        continue
                    if alias.isascii() and len(alias) <= 2:
                        matched = bool(re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", normalized))
                    else:
                        matched = alias in normalized or normalized in alias
                    if matched:
                        score = len(alias)
                        if best_match is None or score > best_match[0]:
                            best_match = (score, dist)
            if best_match is not None:
                return best_match[1]

        if self.default_key in self.distributions:
            return self.distributions[self.default_key]
        return next(iter(self.distributions.values()))

    def feasibility_probability(
        self,
        implied_cagr: float,
        industry: str | None = None,
    ) -> tuple[float, int]:
        """Return (P(g >= implied_cagr), sample_size) for the resolved sector distribution."""
        dist = self.resolve_distribution(industry)
        return (dist.survival_probability(implied_cagr), dist.sample_size)

    def as_mapping(self) -> Mapping[str, BaseRateDistribution]:
        """Return a read-only view of registered distributions."""
        return dict(self.distributions)

    def to_dict(self, metadata: Mapping[str, object] | None = None) -> dict[str, object]:
        """Serialize the BaseRateTable into a reproducible ``evr.base_rates/1.0`` JSON payload."""
        dists_payload: dict[str, dict[str, object]] = {}
        for key in sorted(self.distributions):
            dist = self.distributions[key]
            dists_payload[key] = {
                "sector_key": dist.sector_key,
                "display_name": dist.display_name,
                "sample_size": dist.sample_size,
                "cdf_points": [[float(x), float(y)] for x, y in dist.cdf_points],
                "aliases": list(dist.aliases),
                "survivorship_adjusted": dist.survivorship_adjusted,
                "source_note": dist.source_note,
            }
        payload: dict[str, object] = {
            "schema_version": "evr.base_rates/1.0",
            "default_key": self.default_key,
            "distributions": dists_payload,
        }
        if metadata is not None:
            payload["metadata"] = dict(metadata)
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> BaseRateTable:
        """Reconstruct a ``BaseRateTable`` from a serialized ``evr.base_rates/1.0`` dict."""
        raw_dists = payload.get("distributions")
        if not isinstance(raw_dists, Mapping) or not raw_dists:
            raise ValueError("Serialized BaseRateTable must contain a non-empty 'distributions' mapping.")
        parsed: dict[str, BaseRateDistribution] = {}
        for key, raw in raw_dists.items():
            if not isinstance(raw, Mapping):
                continue
            pts_raw = raw.get("cdf_points")
            if not isinstance(pts_raw, Sequence) or isinstance(pts_raw, (str, bytes)):
                raise ValueError(f"Invalid cdf_points for sector {key!r}")
            parsed_pts: list[tuple[float, float]] = []
            for pt in pts_raw:
                if not isinstance(pt, Sequence) or isinstance(pt, (str, bytes)) or len(pt) != 2:
                    raise ValueError(f"Invalid cdf_point {pt!r} for sector {key!r}")
                px, py = pt[0], pt[1]
                if (
                    isinstance(px, bool)
                    or isinstance(py, bool)
                    or not isinstance(px, (int, float))
                    or not isinstance(py, (int, float))
                ):
                    raise ValueError(f"Non-numeric cdf_point {pt!r} for sector {key!r}")
                fx, fy = float(px), float(py)
                if not (math.isfinite(fx) and math.isfinite(fy)):
                    raise ValueError(f"Non-finite cdf_point {pt!r} for sector {key!r}")
                parsed_pts.append((fx, fy))
            cdf_points = tuple(parsed_pts)
            aliases_raw = raw.get("aliases") or ()
            aliases = (
                tuple(str(a) for a in aliases_raw)
                if isinstance(aliases_raw, Sequence) and not isinstance(aliases_raw, (str, bytes))
                else ()
            )
            sample_size_raw = raw.get("sample_size")
            if (
                not isinstance(sample_size_raw, (int, float))
                or isinstance(sample_size_raw, bool)
                or not math.isfinite(float(sample_size_raw))
                or sample_size_raw < 0
            ):
                raise ValueError(f"Invalid sample_size for sector {key!r}")
            dist = BaseRateDistribution(
                sector_key=str(raw.get("sector_key") or key).strip().lower(),
                display_name=str(raw.get("display_name") or key),
                sample_size=int(sample_size_raw),
                cdf_points=cdf_points,
                aliases=aliases,
                survivorship_adjusted=bool(raw.get("survivorship_adjusted", True)),
                source_note=str(raw.get("source_note") or "Calibrated empirical distribution"),
            )
            parsed[dist.sector_key] = dist
        default_key = str(payload.get("default_key") or "default").strip().lower()
        return cls(distributions=parsed, default_key=default_key)
