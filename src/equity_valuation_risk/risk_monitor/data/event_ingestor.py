#!/usr/bin/env python3
"""Event ingestion & classification for incremental post-trade event-update runs."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .lixinger_adapter import LixingerAdapter

from equity_valuation_risk.common.paths import risk_monitor_templates_dir

TAXONOMY_PATH = risk_monitor_templates_dir() / "event-source-taxonomy.json"

# Keyword classifiers for A-share announcement titles -> canonical event_types
ANNOUNCEMENT_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("pledge_update", ("质押", "补充质押", "平仓", "违约处置", "质权")),
    ("unlock_notice", ("限售股", "解禁", "上市流通")),
    ("reduction_plan", ("减持计划", "预披露减持", "拟减持", "大宗交易减持")),
    ("equity_freeze", ("司法冻结", "轮候冻结", "强制执行", "股权查封")),
    ("auditor_change", ("变更会计师事务所", "改聘会计师", "辞任审计")),
    ("regulatory_action", ("立案调查", "行政处罚", "问询函", "监管函", "警示函", "风险警示", "退市风险")),
    ("financial_report", ("年度报告", "半年度报告", "季度报告", "业绩预告", "商誉减值")),
    ("governance_alert", ("独立董事辞职", "辞去独立董事", "反对票", "弃权票", "控制权变更")),
]


@dataclass
class NormalizedEvent:
    security_id: str
    source: str        # announcement | news | market_anomaly | filing_update | manual
    event_type: str    # e.g. pledge_update, unlock_notice, limit_up_down_chain
    title: str
    event_date: str
    event_flags: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


def load_event_taxonomy() -> dict[str, Any]:
    if not TAXONOMY_PATH.exists():
        return {}
    return json.loads(TAXONOMY_PATH.read_text(encoding="utf-8"))


def normalize_event_sources(
    sources: list[str], taxonomy: dict[str, Any] | None = None
) -> tuple[list[str], list[str]]:
    """Normalize command-layer sources and expand to rule-layer compatible sources."""
    tax = taxonomy if taxonomy is not None else load_event_taxonomy()
    alias_map: dict[str, str] = {}
    cmd_to_rule: dict[str, list[str]] = {}

    for src in tax.get("standard_sources", []):
        canonical = src.get("name")
        if not canonical:
            continue
        alias_map[canonical] = canonical
        for al in src.get("aliases", []):
            alias_map[al] = canonical

    compat = tax.get("compatibility_mapping", {})
    alias_map.update(compat.get("command_input_normalization", {}))
    cmd_to_rule.update(compat.get("command_to_rule_sources", {}))

    normalized: list[str] = []
    for s in sources:
        c = alias_map.get(s.strip(), s.strip())
        if c and c not in normalized:
            normalized.append(c)

    rule_sources: list[str] = []
    for s in normalized:
        for mapped in cmd_to_rule.get(s, [s]):
            if mapped not in rule_sources:
                rule_sources.append(mapped)

    return normalized, rule_sources


class EventIngestor:
    """Fetches and classifies 24h/3d announcements and market anomalies for watchlist securities."""

    def __init__(self, lixinger: LixingerAdapter | None = None) -> None:
        self.lixinger = lixinger or LixingerAdapter()

    def ingest(
        self,
        codes_to_symbol: dict[str, str],
        as_of_date: str,
        event_window: str = "24h",
        allowed_sources: list[str] | None = None,
    ) -> list[NormalizedEvent]:
        lookback_days = 1 if event_window == "24h" else 3
        sources_set = set(allowed_sources or ["announcement", "news", "market_anomaly", "filing_update"])
        events: list[NormalizedEvent] = []
        self.last_errors: list[str] = []

        for code, symbol in codes_to_symbol.items():
            if "announcement" in sources_set or "filing_update" in sources_set:
                try:
                    anns = self.lixinger.fetch_announcements(code, as_of_date, lookback_days=lookback_days)
                except Exception as exc:
                    self.last_errors.append(f"fetch_announcements({symbol}) failed: {exc}")
                    anns = []
                for ann in anns:
                    title = str(ann.get("linkText") or ann.get("title") or ann.get("name") or "")
                    ev_date = str(ann.get("date") or as_of_date)[:10]
                    raw_types = ann.get("types")
                    ev_type, flags = self._classify_announcement(title, raw_types=raw_types)
                    events.append(
                        NormalizedEvent(
                            security_id=symbol,
                            source="announcement",
                            event_type=ev_type,
                            title=title,
                            event_date=ev_date,
                            event_flags=flags,
                            raw=ann,
                        )
                    )

            if "market_anomaly" in sources_set:
                try:
                    abns = self.lixinger.fetch_trading_abnormal(code, as_of_date, lookback_days=lookback_days)
                except Exception as exc:
                    self.last_errors.append(f"fetch_trading_abnormal({symbol}) failed: {exc}")
                    abns = []
                for abn in abns:
                    title = str(abn.get("reason") or abn.get("title") or "交易异常波动")
                    ev_date = str(abn.get("date") or as_of_date)[:10]
                    ev_type = "limit_up_down_chain" if ("跌停" in title or "涨停" in title) else "volume_spike"
                    events.append(
                        NormalizedEvent(
                            security_id=symbol,
                            source="market_anomaly",
                            event_type=ev_type,
                            title=title,
                            event_date=ev_date,
                            raw=abn,
                        )
                    )

        return events

    @staticmethod
    def _classify_announcement(
        title: str,
        raw_types: list[str] | tuple[str, ...] | None = None,
    ) -> tuple[str, list[str]]:
        flags: list[str] = []
        if "取消减持" in title or "终止减持" in title:
            flags.append("reduction_plan_cancelled")
        if "撤销风险警示" in title or "摘帽" in title:
            flags.append("st_flag_removed_by_exchange_notice")

        for ev_type, keywords in ANNOUNCEMENT_KEYWORDS:
            if any(kw in title for kw in keywords):
                return ev_type, flags

        if raw_types:
            norm_types = {str(t).strip().lower() for t in raw_types if t}
            if norm_types & {"fs", "fsfc"}:
                return "financial_report", flags
            if norm_types & {"i_l", "c_rp"}:
                return "regulatory_action", flags
        return "major_event", flags

    @staticmethod
    def match_rules_for_events(
        rules: list[dict[str, Any]],
        events: list[NormalizedEvent],
        rule_sources: list[str],
    ) -> dict[str, list[tuple[dict[str, Any], str, str | None]]]:
        """Map each affected security_id -> list of (rule, trigger_action, debounce).

        If events are present, only affected securities and matching rules are scheduled.
        """
        by_sec: dict[str, list[NormalizedEvent]] = {}
        for ev in events:
            by_sec.setdefault(ev.security_id, []).append(ev)

        schedule: dict[str, list[tuple[dict[str, Any], str, str | None]]] = {}
        source_set = set(rule_sources)

        for sec, sec_events in by_sec.items():
            ev_pairs = {(e.source, e.event_type) for e in sec_events}
            ev_types = {e.event_type for e in sec_events}
            matched: list[tuple[dict[str, Any], str, str | None]] = []
            for rule in rules:
                for trig in rule.get("event_triggers", []):
                    t_src = trig.get("source")
                    t_type = trig.get("event_type")
                    if (t_src, t_type) in ev_pairs or (t_src in source_set and t_type in ev_types):
                        matched.append(
                            (rule, trig.get("action", "recompute"), trig.get("debounce"))
                        )
                        break
            if matched:
                schedule[sec] = matched
        return schedule
