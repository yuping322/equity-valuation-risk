#!/usr/bin/env python3
"""Unified real-time data-driven orchestrator for risk-monitor (scan / event-update / replay)."""

from __future__ import annotations

import argparse
import json

from equity_valuation_risk.common.numerics import strict_json_dumps
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.paths import (
    default_cache_dir,
    default_state_dir,
    risk_monitor_legacy_dir,
    risk_monitor_rules_dir,
)
from equity_valuation_risk.risk_monitor.data.akshare_adapter import AkShareAdapter
from equity_valuation_risk.risk_monitor.data.cache import TTLCache
from equity_valuation_risk.risk_monitor.data.event_ingestor import (
    EventIngestor,
    NormalizedEvent,
    normalize_event_sources,
)
from equity_valuation_risk.risk_monitor.data.feature_builder import FeatureBuilder, SecurityFeatureBundle
from equity_valuation_risk.risk_monitor.data.lixinger_adapter import LixingerAdapter
from equity_valuation_risk.risk_monitor.engine.evaluator import SEVERITY_RANK, RuleEvalResult, RuleEvaluator
from equity_valuation_risk.risk_monitor.engine.portfolio_agg import PortfolioAggregator, PortfolioHolding
from equity_valuation_risk.risk_monitor.engine.registry import FeatureRegistry
from equity_valuation_risk.risk_monitor.engine.security_normalizer import normalize_security
from equity_valuation_risk.risk_monitor.engine.state_store import AlertStateStore
from equity_valuation_risk.risk_monitor.orchestrator.replay import load_replay_cases, run_pit_replay
from equity_valuation_risk.risk_monitor.orchestrator.report_renderer import render_clearance_markdown

LEGACY_DIR = risk_monitor_legacy_dir()
RULES_DIR = risk_monitor_rules_dir()
DEFAULT_STATE_DB = default_state_dir() / "alerts.sqlite"
DEFAULT_CACHE_DB = default_cache_dir() / "risk_api_cache.sqlite"

ALLOWED_MODES = {"legacy_only", "hybrid", "engine_only"}
ALLOWED_EVENT_WINDOWS = {"24h", "3d"}
ALLOWED_COMMAND_SOURCES = {"announcement", "news", "market_anomaly", "filing_update", "manual"}
ALLOWED_PROFILES = {"full", "fundamental"}
SHORT_TERM_RULE_PREFIXES: tuple[str, ...] = ("LIMIT_", "LIQ_", "MARGIN_")


def filter_rules_by_profile(
    rules: list[dict[str, Any]],
    profile: str = "full",
) -> list[dict[str, Any]]:
    """Filter active rules by profile.

    - ``full``: keeps all active rules (including short-term microstructure rules).
    - ``fundamental``: excludes short-term price/volume microstructure rules
      (``LIMIT_*``, ``LIQ_*``, ``MARGIN_*``) while retaining governance, pledge,
      goodwill, lockup, shareholder, and ST/regulatory rules.
    """
    norm = str(profile or "full").strip().lower()
    if norm not in ALLOWED_PROFILES:
        raise ValueError(f"Unsupported rule profile {profile!r}. Use one of {sorted(ALLOWED_PROFILES)}.")
    if norm == "full":
        return list(rules)
    return [
        r
        for r in rules
        if not str(r.get("rule_id") or "").upper().startswith(SHORT_TERM_RULE_PREFIXES)
    ]


@dataclass
class OrchestratorConfig:
    command: str
    watchlist: list[str]
    as_of_date: str
    mode: str = "engine_only"
    event_window: str = "24h"
    event_sources: list[str] = field(default_factory=lambda: ["announcement", "news", "market_anomaly"])
    portfolio: dict[str, PortfolioHolding] = field(default_factory=dict)
    external_features: dict[str, dict[str, Any]] = field(default_factory=dict)
    state_db: str | Path = ":memory:"
    cache_db: str | Path = ":memory:"
    plan_only: bool = False
    rule_profile: str = "full"


def load_active_rules(rules_dir: Path = RULES_DIR) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    if not rules_dir.exists():
        return rules
    for rf in sorted(rules_dir.glob("*.json")):
        data = json.loads(rf.read_text(encoding="utf-8"))
        if data.get("status") == "active":
            rules.append(data)
    return rules


def parse_watchlist(raw: str) -> list[str]:
    raw = raw.strip()
    if not raw:
        raise ValueError("watchlist 不能为空")
    if raw.startswith("["):
        parsed = json.loads(raw)
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise ValueError("watchlist JSON 必须是 string 数组")
        items = [x.strip() for x in parsed if x.strip()]
    else:
        items = [x.strip() for x in raw.split(",") if x.strip()]
    if not items:
        raise ValueError("watchlist 至少需要 1 个股票代码")
    return items


def parse_portfolio(raw: str | None) -> dict[str, PortfolioHolding]:
    if not raw:
        return {}
    p = Path(raw)
    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else json.loads(raw)
    holdings: dict[str, PortfolioHolding] = {}
    items = data.get("holdings", data) if isinstance(data, dict) else data
    if isinstance(items, list):
        for item in items:
            sec = normalize_security(str(item["security_id"]))
            from equity_valuation_risk.common.numerics import finite_float

            w = finite_float(item.get("weight", 0.0))
            n = finite_float(item.get("notional_cny", 0.0))
            if w is None or n is None or w < 0 or n < 0:
                raise ValueError(f"组合权重与金额不能为负且必须为有限数: {sec.symbol} (weight={item.get('weight')}, notional={item.get('notional_cny')})")
            prev_h = holdings.get(sec.symbol)
            if prev_h is not None:
                holdings[sec.symbol] = PortfolioHolding(
                    security_id=sec.symbol,
                    weight=prev_h.weight + w,
                    notional_cny=prev_h.notional_cny + n,
                )
            else:
                holdings[sec.symbol] = PortfolioHolding(
                    security_id=sec.symbol,
                    weight=w,
                    notional_cny=n,
                )
    elif isinstance(items, dict):
        for k, v in items.items():
            sec = normalize_security(str(k))
            from equity_valuation_risk.common.numerics import finite_float

            if isinstance(v, dict):
                w = finite_float(v.get("weight", 0.0))
                n = finite_float(v.get("notional_cny", 0.0))
            else:
                w = finite_float(v)
                n = 0.0
            if w is None or n is None or w < 0 or n < 0:
                raise ValueError(f"组合权重与金额不能为负且必须为有限数: {sec.symbol} (weight={w}, notional={n})")
            prev_h = holdings.get(sec.symbol)
            if prev_h is not None:
                holdings[sec.symbol] = PortfolioHolding(
                    security_id=sec.symbol,
                    weight=prev_h.weight + w,
                    notional_cny=prev_h.notional_cny + n,
                )
            else:
                holdings[sec.symbol] = PortfolioHolding(
                    security_id=sec.symbol,
                    weight=w,
                    notional_cny=n,
                )
    return holdings


class RiskMonitorOrchestrator:
    """End-to-end risk monitor orchestrator wiring data adapters, evaluator, and state store."""

    def __init__(
        self,
        lixinger: LixingerAdapter | None = None,
        akshare: AkShareAdapter | None = None,
        state_store: AlertStateStore | None = None,
        registry: FeatureRegistry | None = None,
    ) -> None:
        self.registry = registry or FeatureRegistry()
        self.lixinger = lixinger or LixingerAdapter()
        self.akshare = akshare or AkShareAdapter()
        self.feature_builder = FeatureBuilder(
            lixinger=self.lixinger, akshare=self.akshare, registry=self.registry
        )
        self.event_ingestor = EventIngestor(lixinger=self.lixinger)
        self.evaluator = RuleEvaluator(registry=self.registry)
        self.portfolio_agg = PortfolioAggregator()
        self._injected_state_store = state_store

    def run(self, cfg: OrchestratorConfig) -> dict[str, Any]:
        normalized_sources, rule_sources = normalize_event_sources(cfg.event_sources)
        rules = filter_rules_by_profile(load_active_rules(), cfg.rule_profile)

        if cfg.plan_only:
            return self._build_execution_plan(cfg, rules, normalized_sources, rule_sources)

        state_store = self._injected_state_store or AlertStateStore(cfg.state_db)
        owns_store = self._injected_state_store is None
        try:
            return self._execute(cfg, rules, normalized_sources, rule_sources, state_store)
        finally:
            if owns_store:
                state_store.close()

    def _build_execution_plan(
        self,
        cfg: OrchestratorConfig,
        rules: list[dict[str, Any]],
        normalized_sources: list[str],
        rule_sources: list[str],
    ) -> dict[str, Any]:
        legacy_skills = sorted(p.name for p in LEGACY_DIR.iterdir() if p.is_dir()) if LEGACY_DIR.exists() else []
        matched_rules = [
            r["rule_id"]
            for r in rules
            if not rule_sources
            or any(t.get("source") in rule_sources for t in r.get("event_triggers", []))
        ]
        return {
            "status": "plan_generated",
            "command": cfg.command,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "inputs": {
                "watchlist": cfg.watchlist,
                "as_of_date": cfg.as_of_date,
                "mode": cfg.mode,
                "event_window": cfg.event_window,
                "event_sources_normalized": normalized_sources,
                "event_sources_for_rule_match": rule_sources,
            },
            "execution_plan": {
                "legacy_skills": legacy_skills if cfg.mode in {"legacy_only", "hybrid"} else [],
                "engine_rules": matched_rules if cfg.mode in {"engine_only", "hybrid"} else [],
            },
        }

    def _execute(
        self,
        cfg: OrchestratorConfig,
        rules: list[dict[str, Any]],
        normalized_sources: list[str],
        rule_sources: list[str],
        state_store: AlertStateStore,
    ) -> dict[str, Any]:
        # 1. Build multi-source features for watchlist
        bundles: dict[str, SecurityFeatureBundle] = self.feature_builder.build_batch(
            watchlist=cfg.watchlist,
            as_of_date=cfg.as_of_date,
            external_features=cfg.external_features,
        )
        per_sec_features = {sym: b.features for sym, b in bundles.items()}
        if cfg.portfolio:
            self.portfolio_agg.inject_holding_features(cfg.portfolio, per_sec_features, cfg.as_of_date)

        # 2. Event ingestion (for event-update or event-driven delta tracking)
        codes_to_symbol = {b.security.code: sym for sym, b in bundles.items()}
        events: list[NormalizedEvent] = []
        event_flags_by_sec: dict[str, set[str]] = {}
        if cfg.command == "event-update":
            events = self.event_ingestor.ingest(
                codes_to_symbol=codes_to_symbol,
                as_of_date=cfg.as_of_date,
                event_window=cfg.event_window,
                allowed_sources=rule_sources,
            )
            for ev in events:
                event_flags_by_sec.setdefault(ev.security_id, set()).update(ev.event_flags)

        # Split rules into Stage 1 (single/event), Stage 2 (cross), Stage 3 (portfolio)
        stage1_rules = [r for r in rules if r.get("rule_type") in {"single_dimension", "event_only"}]
        stage2_rules = [r for r in rules if r.get("rule_type") == "cross_dimension"]
        stage3_rules = [r for r in rules if r.get("rule_type") == "portfolio_overlay"]

        # Schedule rules: full set for scan; event-matched subset for event-update (if events found)
        event_schedule = (
            self.event_ingestor.match_rules_for_events(stage1_rules + stage2_rules, events, rule_sources)
            if (cfg.command == "event-update" and events)
            else {}
        )

        all_results: list[RuleEvalResult] = []
        alerts_out: list[dict[str, Any]] = []
        security_assessments: list[dict[str, Any]] = []
        missing_fields_global: set[str] = set()
        warnings: list[str] = []
        degraded_count = 0
        event_delta: dict[str, Any] = {
            "new_events_count": len(events),
            "recomputed_securities": (
                sorted(event_schedule.keys())
                if cfg.command == "event-update"
                else sorted(bundles.keys())
            ),
            "new_alerts": 0,
            "escalated_alerts": 0,
            "debounced_alerts": 0,
            "resolved_alerts": 0,
        }

        if cfg.mode in {"engine_only", "hybrid"}:
            for sym, bundle in bundles.items():
                if bundle.suspended:
                    warnings.append(f"{sym} 处于停牌状态（成交量为0），部分行情指标可能降级")
                for err in bundle.errors:
                    warnings.append(f"{sym}: {err}")

                if cfg.command == "event-update":
                    scheduled = event_schedule.get(sym, [])
                else:
                    scheduled = [(r, "recompute", self._first_debounce(r)) for r in (stage1_rules + stage2_rules)]

                sec_results: list[RuleEvalResult] = []
                sec_triggered_dicts: list[dict[str, Any]] = []
                expanded_features = self.registry.expand_feature_map(bundle.features)

                with state_store.transaction():
                  for rule, trig_action, debounce in scheduled:
                    try:
                        eval_res = self.evaluator.evaluate_rule(
                            rule=rule,
                            security_id=sym,
                            as_of_date=cfg.as_of_date,
                            raw_features=expanded_features,
                            event_flags=event_flags_by_sec.get(sym, set()),
                            sustain_checker=state_store.record_sustain_check,
                            pre_expanded=True,
                        )
                    except Exception as exc:
                        _rid = str(rule.get("rule_id") or rule.get("id") or "UNKNOWN")
                        _sev_raw = rule.get("severity")
                        _sev = (
                            str(_sev_raw.get("default_level", "medium"))
                            if isinstance(_sev_raw, dict)
                            else str(_sev_raw or "medium")
                        )
                        _logic_raw = rule.get("logic")
                        _logic: dict[str, Any] = _logic_raw if isinstance(_logic_raw, dict) else {}
                        warnings.append(f"rule {_rid} failed on {sym}: {exc}")
                        eval_res = RuleEvalResult(
                            rule_id=_rid,
                            security_id=sym,
                            as_of_date=cfg.as_of_date,
                            risk_dimensions=list(rule.get("risk_dimensions") or []),
                            rule_type=str(rule.get("rule_type", "single_dimension")),
                            status="degraded",
                            triggered=False,
                            severity=_sev,
                            confidence=0.0,
                            thesis=str(_logic.get("explain_template") or rule.get("thesis") or ""),
                            trigger_logic=str(_logic.get("expression") or rule.get("trigger_logic") or ""),
                            degraded_reason=f"规则求值异常已降级隔离: {exc}",
                        )
                    sec_results.append(eval_res)
                    all_results.append(eval_res)

                    if eval_res.status == "degraded":
                        degraded_count += 1
                        missing_fields_global.update(eval_res.missing_fields)
                        continue

                    transition = state_store.apply_evaluation(
                        eval_result=eval_res,
                        trigger_action=trig_action,
                        debounce=debounce,
                    )
                    if transition.new_state == "NEW":
                        event_delta["new_alerts"] += 1
                    elif transition.new_state == "ESCALATED":
                        event_delta["escalated_alerts"] += 1
                    elif transition.new_state == "RESOLVED":
                        event_delta["resolved_alerts"] += 1
                    if transition.debounced:
                        event_delta["debounced_alerts"] += 1

                    if eval_res.triggered or transition.new_state in {"WATCHING", "RESOLVED"}:
                        ad = eval_res.to_alert_dict()
                        ad["state_transition"] = {
                            "prev_state": transition.prev_state,
                            "new_state": transition.new_state,
                            "should_notify": transition.should_notify,
                            "debounced": transition.debounced,
                            "reason": transition.reason,
                        }
                        alerts_out.append(ad)
                        if eval_res.triggered:
                            sec_triggered_dicts.append(ad)

                action, max_sev = self.portfolio_agg.recommend_security_action(sec_results)
                sec_non_degraded = sum(1 for r in sec_results if r.status != "degraded")
                sec_cov = round(sec_non_degraded / len(sec_results), 4) if sec_results else 0.0
                if sec_results and sec_cov < 0.50 and not sec_triggered_dicts:
                    warnings.append(
                        f"{sym} 规则覆盖率仅 {sec_cov * 100:.1f}%（<50%），数据不足已归入 Watch 复核"
                    )
                security_assessments.append(
                    {
                        "security_id": sym,
                        "name": bundle.security.name,
                        "board": bundle.security.board,
                        "action": action,
                        "max_severity": max_sev,
                        "coverage_rate": sec_cov,
                        "triggered_count": len(sec_triggered_dicts),
                        "triggered_alerts": sec_triggered_dicts,
                    }
                )

        # Stage 3: Portfolio overlay rules (PORT_001)
        portfolio_alerts: list[dict[str, Any]] = []
        if cfg.mode in {"engine_only", "hybrid"} and cfg.portfolio:
            port_features = self.portfolio_agg.compute_portfolio_features(
                holdings=cfg.portfolio,
                per_security_features=per_sec_features,
                as_of_date=cfg.as_of_date,
            )
            with state_store.transaction():
              for prule in stage3_rules:
                try:
                    pres = self.evaluator.evaluate_rule(
                        rule=prule,
                        security_id="PORTFOLIO",
                        as_of_date=cfg.as_of_date,
                        raw_features=port_features,
                        sustain_checker=state_store.record_sustain_check,
                    )
                except Exception as exc:
                    _prid = prule.get("rule_id") or prule.get("id") or "?"
                    warnings.append(f"portfolio rule {_prid} failed: {exc}")
                    degraded_count += 1
                    continue
                if pres.status == "degraded":
                    degraded_count += 1
                    missing_fields_global.update(pres.missing_fields)
                    continue
                ptrans = state_store.apply_evaluation(
                    eval_result=pres,
                    trigger_action="recompute",
                )
                if pres.triggered:
                    pad = pres.to_alert_dict()
                    pad["state_transition"] = {
                        "prev_state": ptrans.prev_state,
                        "new_state": ptrans.new_state,
                        "should_notify": ptrans.should_notify,
                        "debounced": ptrans.debounced,
                        "reason": ptrans.reason,
                    }
                    portfolio_alerts.append(pad)
                    alerts_out.append(pad)

        # Optional legacy branch reference summary (for legacy_only / hybrid parity)
        legacy_reference: dict[str, Any] = {}
        if cfg.mode in {"legacy_only", "hybrid"}:
            legacy_skills = sorted(p.name for p in LEGACY_DIR.iterdir() if p.is_dir()) if LEGACY_DIR.exists() else []
            legacy_reference = {
                "skills_loaded": legacy_skills,
                "note": "legacy 分支用于与 engine_only 结果做维度对照，生产实盘建议使用 engine_only 或 hybrid 核验。",
            }

        action_counts = {"Exclude": 0, "Reduce": 0, "Watch": 0, "Keep": 0}
        for sa in security_assessments:
            action_counts[sa["action"]] = action_counts.get(sa["action"], 0) + 1

        clusters = self.portfolio_agg.build_risk_clusters(all_results)
        priority_queue = [
            {
                "security_id": sa["security_id"],
                "action": sa["action"],
                "max_severity": sa["max_severity"],
                "reason": f"触发 {sa['triggered_count']} 条风险规则（最高 {sa['max_severity']}）",
            }
            for sa in sorted(
                [x for x in security_assessments if x["action"] != "Keep"],
                key=lambda x: (SEVERITY_RANK.get(x["max_severity"], 0), x["triggered_count"]),
                reverse=True,
            )
        ]

        avg_cov = (
            round(
                sum(sa["coverage_rate"] for sa in security_assessments) / len(security_assessments),
                4,
            )
            if security_assessments
            else 0.0
        )

        return {
            "status": "completed",
            "command": cfg.command,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "inputs": {
                "watchlist": [b.security.symbol for b in bundles.values()],
                "as_of_date": cfg.as_of_date,
                "mode": cfg.mode,
                "event_window": cfg.event_window,
                "event_sources": normalized_sources,
            },
            "summary": {
                "watchlist_size": len(bundles),
                "rules_evaluated": len(rules),
                "triggered_alerts_count": sum(1 for a in alerts_out if a.get("triggered")),
                "action_counts": action_counts,
            },
            "security_assessments": security_assessments,
            "alerts": alerts_out,
            "portfolio_insights": {
                "risk_clusters": clusters,
                "portfolio_alerts": portfolio_alerts,
                "priority_queue": priority_queue,
            },
            "event_delta": event_delta,
            "data_boundaries": {
                "avg_coverage_rate": avg_cov,
                "degraded_rules_count": degraded_count,
                "missing_fields": sorted(missing_fields_global),
                "warnings": warnings,
            },
            "legacy_reference": legacy_reference,
        }

    @staticmethod
    def _first_debounce(rule: dict[str, Any]) -> str | None:
        for t in rule.get("event_triggers", []):
            if t.get("debounce"):
                return str(t["debounce"])
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Risk Monitor Unified Data-Driven Orchestrator")
    parser.add_argument("command", choices=["scan", "event-update", "replay"])
    parser.add_argument("--watchlist", help="JSON数组或逗号分隔股票代码（scan/event-update必填）")
    parser.add_argument("--portfolio", help="可选：持仓权重/金额 JSON 文件路径或 JSON 字符串")
    parser.add_argument("--features-file", help="可选：离线特征注入 JSON 文件（用于无网测试或自定义覆盖）")
    parser.add_argument("--cases-file", help="replay 模式必填：历史回放样本 JSON 文件路径")
    parser.add_argument(
        "--as-of-date",
        default=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        help="YYYY-MM-DD",
    )
    parser.add_argument("--mode", default="engine_only", choices=sorted(ALLOWED_MODES))
    parser.add_argument(
        "--profile",
        default="full",
        choices=sorted(ALLOWED_PROFILES),
        help="规则预设：full=含全部短线微结构规则（默认），fundamental=仅基本面/治理/风险规则",
    )
    parser.add_argument("--event-window", default="24h", choices=sorted(ALLOWED_EVENT_WINDOWS))
    parser.add_argument("--event-sources", default="announcement,news,market_anomaly")
    parser.add_argument("--state-db", default=str(DEFAULT_STATE_DB), help="SQLite 状态库路径（可传 :memory:）")
    parser.add_argument("--cache-db", default=str(DEFAULT_CACHE_DB), help="SQLite API 缓存路径（可传 :memory:）")
    parser.add_argument("--output-format", default="json", choices=["json", "markdown"])
    parser.add_argument("--plan-only", action="store_true", help="仅生成执行计划，不拉取数据与求值")
    parser.add_argument("--offline", action="store_true", help="离线模式：跳过外部API拉取，仅使用缓存或--features-file注入特征")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        datetime.strptime(args.as_of_date, "%Y-%m-%d")
    except ValueError:
        parser.error("as_of_date 必须是 YYYY-MM-DD")

    cache = TTLCache(args.cache_db)
    orch = RiskMonitorOrchestrator(
        lixinger=LixingerAdapter(cache=cache, enabled=not args.offline),
        akshare=AkShareAdapter(cache=cache, enabled=not args.offline),
    )

    try:
        if args.command == "replay":
            if not args.cases_file:
                parser.error("replay 命令必须提供 --cases-file")
            cases = load_replay_cases(args.cases_file)
            report = run_pit_replay(
                cases,
                scan_fn=lambda watchlist, as_of_date, external_features: orch.run(
                    OrchestratorConfig(
                        command="scan",
                        watchlist=watchlist,
                        as_of_date=as_of_date,
                        mode="engine_only",
                        external_features=external_features,
                        state_db=":memory:",
                        rule_profile=args.profile,
                    )
                ),
            )
            print(strict_json_dumps(report))
            return 0

        if not args.watchlist:
            parser.error(f"{args.command} 命令必须提供 --watchlist")

        watchlist = parse_watchlist(args.watchlist)
        portfolio = parse_portfolio(args.portfolio)
        ext_features = (
            json.loads(Path(args.features_file).read_text(encoding="utf-8"))
            if args.features_file
            else {}
        )
        event_sources = [s.strip() for s in args.event_sources.split(",") if s.strip()]

        cfg = OrchestratorConfig(
            command=args.command,
            watchlist=watchlist,
            as_of_date=args.as_of_date,
            mode=args.mode,
            event_window=args.event_window,
            event_sources=event_sources,
            portfolio=portfolio,
            external_features=ext_features,
            state_db=args.state_db,
            cache_db=args.cache_db,
            plan_only=args.plan_only,
            rule_profile=args.profile,
        )
        result = orch.run(cfg)

        if args.output_format == "markdown" and not args.plan_only:
            print(render_clearance_markdown(result))
        else:
            print(strict_json_dumps(result))
        return 0
    finally:
        cache.close()


if __name__ == "__main__":
    raise SystemExit(main())
