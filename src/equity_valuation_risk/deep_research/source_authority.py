"""Deterministic URL domain authority classifier and source-quality gate for deep research."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any
from urllib.parse import urlparse


class SourceAuthorityTier(str, Enum):
    """Authority tier for research citation URLs."""

    TIER_1_PRIMARY = "T1"
    TIER_2_SECONDARY = "T2"
    TIER_3_LOW_AUTHORITY = "T3"
    UNKNOWN = "UNKNOWN"


# Exchanges, securities regulators, statutory statistical agencies, central banks
TIER_1_ROOT_DOMAINS: frozenset[str] = frozenset(
    {
        "sec.gov",
        "cninfo.com.cn",
        "sse.com.cn",
        "szse.cn",
        "hkexnews.hk",
        "hkex.com.hk",
        "bse.cn",
        "csrc.gov.cn",
        "pbc.gov.cn",
        "mof.gov.cn",
        "stats.gov.cn",
        "customs.gov.cn",
        "ndrc.gov.cn",
        "miit.gov.cn",
        "federalreserve.gov",
        "bls.gov",
        "bea.gov",
        "treasury.gov",
        "edgar-online.com",
        "sedarplus.ca",
        "londonstockexchange.com",
        "euronext.com",
        "jpx.co.jp",
        "imf.org",
        "worldbank.org",
        "bis.org",
    }
)

# Authoritative financial news wires, rating agencies, index providers, institutional research
TIER_2_ROOT_DOMAINS: frozenset[str] = frozenset(
    {
        "reuters.com",
        "bloomberg.com",
        "ft.com",
        "wsj.com",
        "caixin.com",
        "yicai.com",
        "stcn.com",
        "cs.com.cn",
        "cnstock.com",
        "spglobal.com",
        "moodys.com",
        "fitchratings.com",
        "msci.com",
        "morningstar.com",
        "economist.com",
        "barrons.com",
        "cnbc.com",
        "nikkei.com",
        "apnews.com",
        "xinhuanet.com",
        "news.cn",
        "businesswire.com",
        "prnewswire.com",
        "globenewswire.com",
    }
)

# Low-authority aggregators, self-media, retail blogs, portal reposts
TIER_3_ROOT_DOMAINS: frozenset[str] = frozenset(
    {
        "businessquant.com",
        "substack.com",
        "nextgcomm.com",
        "sohu.com",
        "163.com",
        "qq.com",
        "sina.com.cn",
        "xueqiu.com",
        "36kr.com",
        "zhihu.com",
        "toutiao.com",
        "seekingalpha.com",
        "fool.com",
        "tipranks.com",
        "macrotrends.net",
        "stockanalysis.com",
        "gurufocus.com",
        "simplywall.st",
        "medium.com",
        "blogspot.com",
        "wordpress.com",
        "baijiahao.baidu.com",
        "eastmoney.com",
        "10jqka.com.cn",
        "hexun.com",
        "jrj.com.cn",
        "wallstreetcn.com",
        "cls.cn",
        "investing.com",
        "marketbeat.com",
        "zacks.com",
        "benzinga.com",
        "gelonghui.com",
        "futunn.com",
        "aastocks.com",
        "etnet.com.hk",
        "zhitongcaijing.com",
        "jin10.com",
        "cailianpress.com",
        "yahoo.com",
    }
)

_IR_SUBDOMAIN_PREFIXES: tuple[str, ...] = (
    "ir.",
    "investor.",
    "investors.",
    "investorrelations.",
    "ir-",
)

_IR_PATH_HINTS: tuple[str, ...] = (
    "/investor",
    "/investors",
    "/ir/",
    "/annual-report",
    "/sec-filings",
    "/financial-reports",
    "/financial-report",
    "/earnings",
    "/media-releases/",
)

_HIGH_ACTION_RATINGS: frozenset[str] = frozenset(
    {"BUY", "STRONG BUY", "STRONG_BUY", "ACCUMULATE", "OUTPERFORM", "OVERWEIGHT"}
)


_GENERIC_PORTAL_PATHS: frozenset[str] = frozenset(
    {
        "",
        "/",
        "/index.html",
        "/index.htm",
        "/index.shtml",
        "/home/default.aspx",
        "/investors",
        "/investors/",
        "/about/investors",
        "/about/investors/",
        "/search/titlesearch.xhtml",
        "/disclosure/listed/notice/index.html",
        "/new/disclosure/stock",
        "/assortment/stock/list/info/announcement/index.shtml",
    }
)


_SPECIFIC_DOC_QUERY_KEYS: tuple[str, ...] = ("seq=", "announcementid=", "docid=", "rptid=", "accession=")


_SPECIFIC_DOC_PATH_HINTS: tuple[str, ...] = (
    "/news-details/",
    "/press-releases/",
    "/news-releases/",
    "/financial-releases/",
    "/sec-filings-details/",
    "/events-and-presentations/",
)


def _is_generic_portal_url(path: str, query: str) -> bool:
    norm_path = (path or "").strip().lower()
    norm_query = (query or "").strip().lower()
    has_doc_id = any(k in norm_query for k in _SPECIFIC_DOC_QUERY_KEYS)
    if has_doc_id:
        return False
    if norm_path in _GENERIC_PORTAL_PATHS:
        return True
    if any(hint in norm_path for hint in _SPECIFIC_DOC_PATH_HINTS):
        return False
    if norm_path.endswith(("/index.html", "/index.shtml", "/default.aspx")):
        return True
    return "/search/" in norm_path


@dataclass(frozen=True)
class SourceClassification:
    """Classification result for a single citation URL."""

    url: str
    domain: str
    tier: SourceAuthorityTier
    reason: str
    is_generic_portal: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "domain": self.domain,
            "tier": self.tier.value,
            "reason": self.reason,
            "is_generic_portal": self.is_generic_portal,
        }


@dataclass(frozen=True)
class SourceAuditResult:
    """Aggregate source-authority audit result for a research case."""

    total_urls: int
    tier_1_count: int
    tier_2_count: int
    tier_3_count: int
    unknown_count: int
    min_tier_1_required: int
    meets_primary_threshold: bool
    tier_3_urls: tuple[str, ...]
    classifications: tuple[SourceClassification, ...]
    generic_portal_urls: tuple[str, ...] = ()
    tier_1_specific_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_urls": self.total_urls,
            "tier_1_count": self.tier_1_count,
            "tier_1_specific_count": self.tier_1_specific_count,
            "tier_2_count": self.tier_2_count,
            "tier_3_count": self.tier_3_count,
            "unknown_count": self.unknown_count,
            "min_tier_1_required": self.min_tier_1_required,
            "meets_primary_threshold": self.meets_primary_threshold,
            "tier_3_urls": list(self.tier_3_urls),
            "generic_portal_urls": list(self.generic_portal_urls),
            "classifications": [c.to_dict() for c in self.classifications],
        }


def _matches_domain(host: str, domain_set: frozenset[str]) -> str | None:
    for root in domain_set:
        if host == root or host.endswith(f".{root}"):
            return root
    return None


def classify_source_url(url: str) -> SourceClassification:
    """Classify a citation URL into Tier 1 (Primary), Tier 2 (Secondary), Tier 3 (Low-Authority), or UNKNOWN."""
    raw = str(url or "").strip()
    if not raw:
        return SourceClassification(
            url="",
            domain="",
            tier=SourceAuthorityTier.UNKNOWN,
            reason="Empty URL",
        )

    parsed = urlparse(raw)
    host = (parsed.hostname or "").strip().lower()
    host = host.removeprefix("www.")
    path = (parsed.path or "").strip().lower()
    is_portal = _is_generic_portal_url(path, parsed.query or "")

    if not host:
        return SourceClassification(
            url=raw,
            domain="",
            tier=SourceAuthorityTier.UNKNOWN,
            reason="Missing hostname in URL",
        )

    matched_t1 = _matches_domain(host, TIER_1_ROOT_DOMAINS)
    if matched_t1 is not None:
        return SourceClassification(
            url=raw,
            domain=host,
            tier=SourceAuthorityTier.TIER_1_PRIMARY,
            reason=f"Official exchange/regulator/statutory domain ({matched_t1})",
            is_generic_portal=is_portal,
        )

    matched_t3 = _matches_domain(host, TIER_3_ROOT_DOMAINS)
    if matched_t3 is not None:
        # Special case: official CNInfo/HKEX PDF mirrors are not on T3, so T3 stays T3.
        return SourceClassification(
            url=raw,
            domain=host,
            tier=SourceAuthorityTier.TIER_3_LOW_AUTHORITY,
            reason=f"Low-authority aggregator, blog, or portal domain ({matched_t3})",
        )

    matched_t2 = _matches_domain(host, TIER_2_ROOT_DOMAINS)
    if matched_t2 is not None:
        return SourceClassification(
            url=raw,
            domain=host,
            tier=SourceAuthorityTier.TIER_2_SECONDARY,
            reason=f"Authoritative financial media/institutional domain ({matched_t2})",
        )

    if any(host.startswith(prefix) for prefix in _IR_SUBDOMAIN_PREFIXES):
        return SourceClassification(
            url=raw,
            domain=host,
            tier=SourceAuthorityTier.TIER_1_PRIMARY,
            reason="Official company investor-relations subdomain",
            is_generic_portal=is_portal,
        )

    if any(hint in path for hint in _IR_PATH_HINTS):
        return SourceClassification(
            url=raw,
            domain=host,
            tier=SourceAuthorityTier.TIER_1_PRIMARY,
            reason="Official company investor-relations path",
            is_generic_portal=is_portal,
        )

    if host.endswith((".gov", ".gov.cn", ".gov.hk")):
        return SourceClassification(
            url=raw,
            domain=host,
            tier=SourceAuthorityTier.TIER_1_PRIMARY,
            reason="Official government domain",
            is_generic_portal=is_portal,
        )

    return SourceClassification(
        url=raw,
        domain=host,
        tier=SourceAuthorityTier.UNKNOWN,
        reason="Unclassified domain; verify primary provenance before relying on quantitative claims",
    )


def extract_urls_from_sources(sources: Any) -> list[str]:
    """Extract URL strings from a list of URLs, dicts (`url`/`source_url`/`href`), or strings."""
    urls: list[str] = []
    if not isinstance(sources, list):
        return urls
    for item in sources:
        if isinstance(item, str):
            text = item.strip()
            if text.startswith(("http://", "https://")):
                urls.append(text)
        elif isinstance(item, dict):
            for key in ("url", "source_url", "href", "link"):
                val = item.get(key)
                if isinstance(val, str) and val.strip().startswith(("http://", "https://")):
                    urls.append(val.strip())
                    break
    return urls


def audit_case_sources(
    urls: Sequence[str],
    *,
    action_rating: str = "",
) -> SourceAuditResult:
    """Audit a collection of citation URLs against institutional primary-source thresholds."""
    classifications = tuple(classify_source_url(u) for u in urls if str(u or "").strip())
    t1 = sum(1 for c in classifications if c.tier == SourceAuthorityTier.TIER_1_PRIMARY)
    t1_specific = sum(
        1
        for c in classifications
        if c.tier == SourceAuthorityTier.TIER_1_PRIMARY and not c.is_generic_portal
    )
    t2 = sum(1 for c in classifications if c.tier == SourceAuthorityTier.TIER_2_SECONDARY)
    t3 = sum(1 for c in classifications if c.tier == SourceAuthorityTier.TIER_3_LOW_AUTHORITY)
    unk = sum(1 for c in classifications if c.tier == SourceAuthorityTier.UNKNOWN)
    t3_urls = tuple(c.url for c in classifications if c.tier == SourceAuthorityTier.TIER_3_LOW_AUTHORITY)
    portal_urls = tuple(
        c.url
        for c in classifications
        if c.tier == SourceAuthorityTier.TIER_1_PRIMARY and c.is_generic_portal
    )

    norm_rating = str(action_rating or "").strip().upper()
    min_t1 = 2 if norm_rating in _HIGH_ACTION_RATINGS else (1 if classifications else 0)
    meets_threshold = t1_specific >= min_t1

    return SourceAuditResult(
        total_urls=len(classifications),
        tier_1_count=t1,
        tier_1_specific_count=t1_specific,
        tier_2_count=t2,
        tier_3_count=t3,
        unknown_count=unk,
        min_tier_1_required=min_t1,
        meets_primary_threshold=meets_threshold,
        tier_3_urls=t3_urls,
        generic_portal_urls=portal_urls,
        classifications=classifications,
    )
