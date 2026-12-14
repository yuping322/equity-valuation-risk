#!/usr/bin/env python3
"""Markdown report renderer aligned with templates/post-selection-risk-clearance-output-template.md."""

from __future__ import annotations

from typing import Any


def render_clearance_markdown(result: dict[str, Any]) -> str:
    """Render standardized orchestrator JSON output into the problem-discovery Markdown report."""
    inputs = result.get("inputs", {})
    summary = result.get("summary", {})
    sec_cards = result.get("security_assessments", [])
    clusters = result.get("portfolio_insights", {}).get("risk_clusters", [])
    event_delta = result.get("event_delta", {})
    data_bounds = result.get("data_boundaries", {})

    lines: list[str] = [
        "# 选股后排雷与持仓风险监控报告",
        "",
        "## 0) 执行上下文",
        f"- 扫描日期：`{inputs.get('as_of_date', '')}`",
        f"- 执行命令：`{result.get('command', 'scan')}`（模式：`{inputs.get('mode', 'engine_only')}`）",
        f"- 股票池：{len(inputs.get('watchlist', []))} 只（`{', '.join(inputs.get('watchlist', []))}`）",
        f"- 覆盖规则：{summary.get('rules_evaluated', 0)} 条 active 规则",
        f"- 事件触发窗口：`{inputs.get('event_window', '24h')}`（源：`{', '.join(inputs.get('event_sources', []))}`）",
        f"- 平均数据覆盖率：`{data_bounds.get('avg_coverage_rate', 0.0):.1%}`",
        "",
        "## 1) 一页结论",
        "",
        "### 1.1 排雷结论分层",
        f"- **A档：建议剔除（Exclude）**：`{summary.get('action_counts', {}).get('Exclude', 0)}` 只",
        f"- **B档：建议降权（Reduce）**：`{summary.get('action_counts', {}).get('Reduce', 0)}` 只",
        f"- **C档：继续观察（Watch）**：`{summary.get('action_counts', {}).get('Watch', 0)}` 只",
        f"- **D档：暂可保留（Keep）**：`{summary.get('action_counts', {}).get('Keep', 0)}` 只",
        "",
        "### 1.2 本次最关键的内在风险问题",
    ]

    if clusters:
        for idx, c in enumerate(clusters[:3], 1):
            lines.append(
                f"{idx}. **{c['risk_dimension']}**（最高等级：`{c['max_severity']}`，涉及 {c['count']} 只：`{', '.join(c['members'])}`）"
            )
    else:
        lines.append("1. 当前股票池未触发显著系统性风险簇。")

    lines.extend(["", "## 2) 逐票风险卡"])
    risky_cards = [c for c in sec_cards if c.get("action") != "Keep" or c.get("triggered_alerts")]
    if not risky_cards:
        lines.append("- 本轮扫描无入围风险票。")
    else:
        for card in risky_cards:
            sec = card["security_id"]
            name = card.get("name", "")
            header = f"{sec} {name}".strip()
            lines.extend(
                [
                    "",
                    f"### `{header}` — `{card['action']}`",
                    f"- **建议动作**：`{card['action']}` | **最高风险等级**：`{card['max_severity']}` | **数据覆盖率**：`{card.get('coverage_rate', 0.0):.1%}`",
                ]
            )
            for alert in card.get("triggered_alerts", []):
                lines.extend(
                    [
                        f"#### [{alert['rule_id']}] {alert['risk_type']}（{alert['severity']}，置信度 {alert['confidence']:.2f}）",
                        f"- **问题定义**：{alert['thesis']}",
                        f"- **触发逻辑**：`{alert['trigger_logic']}`",
                        f"- **状态流转**：`{alert.get('state_transition', {}).get('prev_state', 'NONE')} -> {alert.get('state_transition', {}).get('new_state', 'NEW')}`（{alert.get('state_transition', {}).get('reason', '')}）",
                    ]
                )
                ev_parts = [
                    f"`{e['field']}={e['value']}`（{e['source']}, {e['as_of']}）"
                    for e in alert.get("evidence_refs", [])
                ]
                if ev_parts:
                    lines.append(f"- **证据链**：{'; '.join(ev_parts)}")
                invs = [str(x) for x in alert.get("invalidation_conditions", [])]
                if invs:
                    lines.append(f"- **证伪与解除条件**：{'; '.join(invs)}")
                if alert.get("monitor_next"):
                    lines.append(f"- **未来监控点**：{'; '.join(alert['monitor_next'])}")

    lines.extend(["", "## 3) 组合层洞察"])
    port_alerts = result.get("portfolio_insights", {}).get("portfolio_alerts", [])
    if port_alerts:
        for pa in port_alerts:
            lines.append(f"- **[{pa['rule_id']}]**（`{pa['severity']}`）：{pa['thesis']}")
    else:
        lines.append("- 组合层拥挤度与退出流动性未触发高危预警（或未传入 `--portfolio` 权重）。")

    priority_q = result.get("portfolio_insights", {}).get("priority_queue", [])
    if priority_q:
        lines.append("")
        lines.append("### 优先处理序列")
        for idx, item in enumerate(priority_q[:5], 1):
            lines.append(f"{idx}. `{item['security_id']}` → `{item['action']}`（{item['reason']}）")

    lines.extend(
        [
            "",
            "## 4) 事件相关增量（持仓后）",
            f"- 新增事件数：`{event_delta.get('new_events_count', 0)}`",
            f"- 触发重算标的：`{', '.join(event_delta.get('recomputed_securities', [])) or '无'}`",
            f"- 新开告警：`{event_delta.get('new_alerts', 0)}` | 告警升级：`{event_delta.get('escalated_alerts', 0)}` | 去抖抑制：`{event_delta.get('debounced_alerts', 0)}` | 告警解除：`{event_delta.get('resolved_alerts', 0)}`",
            "",
            "## 5) 数据边界与不确定性",
            f"- 降级规则数：`{data_bounds.get('degraded_rules_count', 0)}`",
            f"- 缺失字段汇总：`{', '.join(data_bounds.get('missing_fields', [])[:15]) or '无'}`",
            f"- 异常/停牌提示：`{'; '.join(data_bounds.get('warnings', [])[:5]) or '无'}`",
        ]
    )
    return "\n".join(lines) + "\n"
