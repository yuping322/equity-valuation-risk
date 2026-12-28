#!/usr/bin/env python3
"""Safe AST-based Rule Signal Evaluator with sustain-window and data-quality handling."""

from __future__ import annotations

import ast
import math
import operator
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from .registry import FeatureRegistry
from equity_valuation_risk.common.numerics import safe_float, safe_int

_SUSTAIN_RE = re.compile(r"^\s*(.+?)\s+for\s+(\d+)\s*(d|days?|w|weeks?|m|months?|q|quarters?)\s*$", re.IGNORECASE)

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
}

_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
}

_CMP_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}


_DSL_STR_LITERAL_RE = re.compile(r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')""")


def normalize_dsl_to_python(expr: str) -> str:
    """Convert rule DSL operators (&&, ||, !, true, false) to valid Python syntax without mutating string literals."""
    parts = _DSL_STR_LITERAL_RE.split(expr.strip())
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Inside a quoted string literal: keep verbatim
            out.append(part)
        else:
            seg = part.replace("&&", " and ").replace("||", " or ")
            seg = re.sub(r"!(?!=)", " not ", seg)
            seg = re.sub(r"\btrue\b", "True", seg)
            seg = re.sub(r"\bfalse\b", "False", seg)
            out.append(seg)
    return "".join(out)


def extract_expression_variables(expr: str) -> set[str]:
    """Parse DSL expression via AST and return referenced variable names.

    Raises ValueError on syntax errors or disallowed AST nodes.
    """
    py_expr = normalize_dsl_to_python(expr)
    try:
        tree = ast.parse(py_expr, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"表达式语法错误 '{expr}': {exc}") from exc

    variables: set[str] = set()
    allowed_nodes = (
        ast.Expression,
        ast.BoolOp,
        ast.BinOp,
        ast.UnaryOp,
        ast.Compare,
        ast.Name,
        ast.Load,
        ast.Constant,
        ast.And,
        ast.Or,
        ast.Not,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.Mod,
        ast.UAdd,
        ast.USub,
        ast.Eq,
        ast.NotEq,
        ast.Lt,
        ast.LtE,
        ast.Gt,
        ast.GtE,
    )
    for node in ast.walk(tree):
        if not isinstance(node, allowed_nodes):
            raise ValueError(f"表达式包含不允许的AST节点 {type(node).__name__}: '{expr}'")
        if isinstance(node, ast.Name):
            variables.add(node.id)
    return variables


class MissingFeatureError(Exception):
    """Raised when an expression references a missing/None feature."""

    def __init__(self, missing_vars: list[str]) -> None:
        self.missing_vars = missing_vars
        super().__init__(f"Missing features: {', '.join(missing_vars)}")


class DivisionByZeroGuardError(Exception):
    """Raised when an expression encounters division by zero."""


@lru_cache(maxsize=512)
def _compile_dsl_ast(expr: str) -> ast.Expression:
    py_expr = normalize_dsl_to_python(expr)
    return ast.parse(py_expr, mode="eval")


class SafeExpressionEvaluator:
    """Evaluates rule DSL expressions safely using Python AST (with LRU AST cache)."""

    def evaluate(self, expr: str, env: dict[str, Any]) -> Any:
        tree = _compile_dsl_ast(expr)
        return self._eval_node(tree.body, env)

    def _eval_node(self, node: ast.AST, env: dict[str, Any]) -> Any:
        if isinstance(node, ast.Constant):
            return node.value

        if isinstance(node, ast.Name):
            if node.id not in env or env[node.id] is None:
                raise MissingFeatureError([node.id])
            val = env[node.id]
            if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
                raise MissingFeatureError([node.id])
            return val

        if isinstance(node, ast.UnaryOp):
            op_fn = _UNARY_OPS.get(type(node.op))
            if op_fn is None:
                raise ValueError(f"Unsupported unary op: {type(node.op).__name__}")
            return op_fn(self._eval_node(node.operand, env))  # type: ignore[operator]

        if isinstance(node, ast.BinOp):
            op_fn = _BIN_OPS.get(type(node.op))
            if op_fn is None:
                raise ValueError(f"Unsupported binary op: {type(node.op).__name__}")
            left = self._eval_node(node.left, env)
            right = self._eval_node(node.right, env)
            if isinstance(node.op, (ast.Div, ast.Mod)) and right == 0:
                raise DivisionByZeroGuardError("Division by zero in rule expression")
            return op_fn(left, right)

        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                missing: list[str] = []
                for value_node in node.values:
                    try:
                        res = bool(self._eval_node(value_node, env))
                    except MissingFeatureError as exc:
                        missing.extend(exc.missing_vars)
                        continue
                    if not res:
                        return False
                if missing:
                    raise MissingFeatureError(sorted(set(missing)))
                return True

            if isinstance(node.op, ast.Or):
                missing = []
                for value_node in node.values:
                    try:
                        res = bool(self._eval_node(value_node, env))
                    except MissingFeatureError as exc:
                        missing.extend(exc.missing_vars)
                        continue
                    if res:
                        return True
                if missing:
                    raise MissingFeatureError(sorted(set(missing)))
                return False

        if isinstance(node, ast.Compare):
            left = self._eval_node(node.left, env)
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                op_fn = _CMP_OPS.get(type(op))
                if op_fn is None:
                    raise ValueError(f"Unsupported comparator: {type(op).__name__}")
                right = self._eval_node(comparator, env)
                if not op_fn(left, right):
                    return False
                left = right
            return True

        raise ValueError(f"Disallowed AST node: {type(node).__name__}")


def parse_invalidation_condition(cond: str | dict[str, Any]) -> dict[str, Any]:
    """Parse string or object invalidation condition into normalized form."""
    if isinstance(cond, dict):
        return {
            "expr": cond.get("expr"),
            "sustain_days": safe_int(cond.get("sustain_days"), 1),
            "event_flag": cond.get("event_flag"),
            "raw": cond,
        }

    text = cond.strip()
    m = _SUSTAIN_RE.match(text)
    if m:
        count = int(m.group(2))
        unit = m.group(3).lower()[0]
        unit_mult = {"d": 1, "w": 5, "m": 20, "q": 60}
        return {
            "expr": m.group(1).strip(),
            "sustain_days": count * unit_mult.get(unit, 1),
            "event_flag": None,
            "raw": cond,
        }

    if any(op in text for op in ("<", ">", "==", "!=", "&&", "||")):
        return {"expr": text, "sustain_days": 1, "event_flag": None, "raw": cond}

    return {"expr": None, "sustain_days": 1, "event_flag": text, "raw": cond}


@dataclass
class RuleEvalResult:
    rule_id: str
    security_id: str
    as_of_date: str
    risk_dimensions: list[str]
    rule_type: str
    status: str  # triggered | clear | degraded | skipped
    triggered: bool
    severity: str
    confidence: float
    thesis: str
    trigger_logic: str
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)
    invalidation_conditions: list[Any] = field(default_factory=list)
    invalidation_met: bool = False
    invalidation_reason: str = ""
    expected_window: str = ""
    monitor_next: list[str] = field(default_factory=list)
    degraded_reason: str = ""

    def to_alert_dict(self, alert_id: str | None = None) -> dict[str, Any]:
        return {
            "alert_id": alert_id or f"{self.security_id}:{self.rule_id}:{self.as_of_date}",
            "rule_id": self.rule_id,
            "security_id": self.security_id,
            "as_of_date": self.as_of_date,
            "risk_type": self.risk_dimensions[0] if self.risk_dimensions else self.rule_type,
            "risk_dimensions": self.risk_dimensions,
            "rule_type": self.rule_type,
            "status": self.status,
            "triggered": self.triggered,
            "severity": self.severity,
            "thesis": self.thesis,
            "evidence_refs": self.evidence_refs,
            "trigger_logic": self.trigger_logic,
            "confidence": round(self.confidence, 4),
            "expected_window": self.expected_window,
            "invalidation_conditions": self.invalidation_conditions,
            "invalidation_met": self.invalidation_met,
            "invalidation_reason": self.invalidation_reason,
            "monitor_next": self.monitor_next,
            "missing_fields": self.missing_fields,
            "degraded_reason": self.degraded_reason,
        }


SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1, "info": 0}


class RuleEvaluator:
    """Evaluates risk rules against normalized features with provenance & quality checks."""

    def __init__(self, registry: FeatureRegistry | None = None) -> None:
        self.registry = registry or FeatureRegistry()
        self.expr_eval = SafeExpressionEvaluator()

    def evaluate_rule(
        self,
        rule: dict[str, Any],
        security_id: str,
        as_of_date: str,
        raw_features: dict[str, Any],
        event_flags: set[str] | None = None,
        sustain_checker: Any | None = None,
        threshold_overrides: dict[str, Any] | None = None,
        pre_expanded: bool = False,
    ) -> RuleEvalResult:
        rule_id = rule["rule_id"]
        risk_dimensions = rule.get("risk_dimensions", [])
        rule_type = rule.get("rule_type", "single_dimension")
        logic = rule.get("logic", {})
        expression = logic.get("expression", "")
        lookback_window = logic.get("lookback_window", "20d")
        explain_template = logic.get("explain_template", f"{rule_id} 风险规则触发")
        invalidation_conditions = rule.get("invalidation_conditions", [])

        expanded = raw_features if pre_expanded else self.registry.expand_feature_map(raw_features)

        # Build plain evaluation env and collect evidence & quality metadata
        env: dict[str, Any] = {}
        evidence_refs: list[dict[str, Any]] = []
        missing_required: list[str] = []
        missing_optional: list[str] = []
        stale_count = 0
        estimated_count = 0

        for inp in rule.get("inputs_required", []):
            fname = inp["name"]
            is_req = bool(inp.get("required", True))
            fv = expanded.get(fname)
            if fv is None or fv.value is None or fv.quality in {"missing", "error"}:
                if is_req:
                    missing_required.append(fname)
                else:
                    missing_optional.append(fname)
                    # Optional boolean flags default to False when absent
                    if inp.get("type") == "boolean":
                        env[fname] = False
                continue

            env[fname] = fv.value
            if fv.quality == "stale":
                stale_count += 1
            if fv.estimated:
                estimated_count += 1
            evidence_refs.append(
                {
                    "field": fname,
                    "canonical_field": self.registry.resolve(fname) or fname,
                    "value": fv.value,
                    "as_of": fv.as_of or as_of_date,
                    "source": fv.source,
                    "quality": fv.quality,
                    "estimated": fv.estimated,
                }
            )

        # Also expose any other registered variables referenced in invalidation conditions
        for k, fv in expanded.items():
            if k not in env and fv.value is not None and fv.quality not in {"missing", "error"}:
                env[k] = fv.value

        # Apply threshold overrides into env if rule references them
        if threshold_overrides:
            env.update(threshold_overrides)

        # Evaluate main expression (allow OR short-circuit even if one optional/branch var is missing)
        try:
            triggered = bool(self.expr_eval.evaluate(expression, env))
        except MissingFeatureError as exc:
            all_missing = sorted(set(missing_required + exc.missing_vars))
            return RuleEvalResult(
                rule_id=rule_id,
                security_id=security_id,
                as_of_date=as_of_date,
                risk_dimensions=risk_dimensions,
                rule_type=rule_type,
                status="degraded",
                triggered=False,
                severity="info",
                confidence=0.0,
                thesis=f"数据不足，无法完成 {rule_id} 判定",
                trigger_logic=expression,
                evidence_refs=evidence_refs,
                missing_fields=all_missing,
                invalidation_conditions=invalidation_conditions,
                expected_window=lookback_window,
                degraded_reason=f"缺少必需特征: {', '.join(all_missing)}",
            )
        except (DivisionByZeroGuardError, TypeError) as exc:
            return RuleEvalResult(
                rule_id=rule_id,
                security_id=security_id,
                as_of_date=as_of_date,
                risk_dimensions=risk_dimensions,
                rule_type=rule_type,
                status="degraded",
                triggered=False,
                severity="info",
                confidence=0.0,
                thesis=f"分母为零（如成交额为0/停牌），{rule_id} 降级处理",
                trigger_logic=expression,
                evidence_refs=evidence_refs,
                missing_fields=missing_required,
                invalidation_conditions=invalidation_conditions,
                expected_window=lookback_window,
                degraded_reason=str(exc),
            )

        # Evaluate invalidation conditions (useful for resolving previously active alerts)
        inv_met, inv_reason = self._evaluate_invalidations(
            invalidation_conditions=invalidation_conditions,
            rule_id=rule_id,
            security_id=security_id,
            as_of_date=as_of_date,
            env=env,
            event_flags=event_flags or set(),
            sustain_checker=sustain_checker,
        )

        if not triggered:
            return RuleEvalResult(
                rule_id=rule_id,
                security_id=security_id,
                as_of_date=as_of_date,
                risk_dimensions=risk_dimensions,
                rule_type=rule_type,
                status="clear",
                triggered=False,
                severity="low",
                confidence=0.0,
                thesis=f"{rule_id} 未触发风险阈值",
                trigger_logic=expression,
                evidence_refs=evidence_refs,
                missing_fields=missing_optional,
                invalidation_conditions=invalidation_conditions,
                invalidation_met=inv_met,
                invalidation_reason=inv_reason,
                expected_window=lookback_window,
            )

        # Determine severity from mapping
        severity = self._evaluate_severity(rule.get("severity", {}), env)

        # Compute dynamic confidence
        base_conf = safe_float(rule.get("confidence", {}).get("base_score"), 0.7)
        conf = base_conf
        conf -= 0.08 * stale_count
        conf -= 0.05 * estimated_count
        conf -= 0.05 * len(missing_optional)
        conf = max(0.1, min(1.0, conf))

        monitor_next = self._build_monitor_next(rule)

        return RuleEvalResult(
            rule_id=rule_id,
            security_id=security_id,
            as_of_date=as_of_date,
            risk_dimensions=risk_dimensions,
            rule_type=rule_type,
            status="triggered",
            triggered=True,
            severity=severity,
            confidence=conf,
            thesis=explain_template,
            trigger_logic=expression,
            evidence_refs=evidence_refs,
            missing_fields=missing_optional,
            invalidation_conditions=invalidation_conditions,
            invalidation_met=inv_met,
            invalidation_reason=inv_reason,
            expected_window=lookback_window,
            monitor_next=monitor_next,
        )

    def _evaluate_severity(self, sev_cfg: dict[str, Any], env: dict[str, Any]) -> str:
        for item in sev_cfg.get("mapping", []):
            cond = item.get("condition", "")
            try:
                if bool(self.expr_eval.evaluate(cond, env)):
                    return item.get("level", sev_cfg.get("default_level", "medium"))
            except (MissingFeatureError, DivisionByZeroGuardError):
                continue
        return sev_cfg.get("default_level", "medium")

    def _evaluate_invalidations(
        self,
        invalidation_conditions: list[Any],
        rule_id: str,
        security_id: str,
        as_of_date: str,
        env: dict[str, Any],
        event_flags: set[str],
        sustain_checker: Any | None,
    ) -> tuple[bool, str]:
        for raw_cond in invalidation_conditions:
            parsed = parse_invalidation_condition(raw_cond)
            if parsed["event_flag"] and parsed["event_flag"] in event_flags:
                return True, f"事件解除条件满足: {parsed['event_flag']}"
            if parsed["expr"]:
                sustain_days = parsed["sustain_days"]
                try:
                    currently_met = bool(self.expr_eval.evaluate(parsed["expr"], env))
                except (MissingFeatureError, DivisionByZeroGuardError, TypeError):
                    if sustain_days > 1 and sustain_checker is not None:
                        sustain_checker(
                            security_id=security_id,
                            rule_id=rule_id,
                            condition_key=parsed["expr"],
                            as_of_date=as_of_date,
                            met_today=False,
                        )
                    continue
                if not currently_met:
                    if sustain_days > 1 and sustain_checker is not None:
                        sustain_checker(
                            security_id=security_id,
                            rule_id=rule_id,
                            condition_key=parsed["expr"],
                            as_of_date=as_of_date,
                            met_today=False,
                        )
                    continue
                if sustain_days <= 1:
                    return True, f"解除条件满足: {parsed['expr']}"
                if sustain_checker is not None:
                    streak = sustain_checker(
                        security_id=security_id,
                        rule_id=rule_id,
                        condition_key=parsed["expr"],
                        as_of_date=as_of_date,
                        met_today=True,
                    )
                    if streak >= sustain_days:
                        return True, f"解除条件连续 {streak}/{sustain_days} 日满足: {parsed['expr']}"
        return False, ""

    @staticmethod
    def _build_monitor_next(rule: dict[str, Any]) -> list[str]:
        items: list[str] = []
        for trig in rule.get("event_triggers", []):
            items.append(f"跟踪 {trig.get('source')}:{trig.get('event_type')}（动作:{trig.get('action')}）")
        if not items:
            items.append(f"在未来 {rule.get('logic', {}).get('lookback_window', '20d')} 持续复核关键指标")
        return items[:3]
