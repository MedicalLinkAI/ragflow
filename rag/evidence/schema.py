"""Pure request validation. No storage, model, or application imports."""
from __future__ import annotations

import ast
from dataclasses import asdict, dataclass, field
import re
from typing import Any

FUNCTIONS = {"sum", "avg", "min", "max", "abs"}
NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Add, ast.Sub, ast.Mult,
         ast.Div, ast.UAdd, ast.USub, ast.Name, ast.Load, ast.Constant, ast.Call)


def formula_dependencies(expression: str) -> set[str]:
    if not expression or len(expression) > 1024:
        raise ValueError("formula must contain 1–1024 characters")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ValueError("invalid formula") from exc
    nodes = list(ast.walk(tree))
    if len(nodes) > 128:
        raise ValueError("formula is too complex")
    dependencies = set()
    for node in nodes:
        if not isinstance(node, NODES):
            raise ValueError("unsupported formula operation")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS or node.keywords or not node.args:
                raise ValueError("unsupported formula function")
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError("formula constants must be numbers")
        if isinstance(node, ast.Name) and node.id not in FUNCTIONS:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", node.id):
                raise ValueError("invalid formula dependency")
            dependencies.add(node.id)
    return dependencies


@dataclass(frozen=True)
class MetricSpec:
    id: str
    name: str
    description: str = ""
    aliases: list[str] = field(default_factory=list)
    source_hints: list[str] = field(default_factory=list)
    column_hints: list[str] = field(default_factory=list)
    row_hints: list[str] = field(default_factory=list)
    year: int | str | None = "report"
    period_kind: str = "auto"
    period_role: str = "actual"
    scope: str = "report"
    value_type: str = "decimal"
    unit: str | None = None
    currency: str | None = None
    mode: str = "direct"
    formula: str | None = None
    decimals: int | None = None
    allow_cross_period: bool = False
    hidden: bool = False

    @classmethod
    def from_dict(cls, value: dict[str, Any] | MetricSpec) -> MetricSpec:
        if isinstance(value, cls):
            return value
        if not isinstance(value, dict):
            raise ValueError("each metric must be an object")
        metric_id = value.get("id") or value.get("en") or ""
        name = str(value.get("name") or "").strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", metric_id) or metric_id in FUNCTIONS:
            raise ValueError("metric id must be a unique ASCII identifier")
        if not name or len(name) > 256:
            raise ValueError("metric name must contain 1–256 characters")
        description = str(value.get("description", value.get("desc", "")))
        if len(description) > 4000:
            raise ValueError("metric description is too long")
        lists = {}
        for key in ("aliases", "source_hints", "column_hints", "row_hints"):
            items = value.get(key) or []
            if not isinstance(items, list) or len(items) > 30 or any(not isinstance(x, str) or len(x) > 256 for x in items):
                raise ValueError(f"invalid {key}")
            lists[key] = list(dict.fromkeys(x.strip() for x in items if x.strip()))
        year = value.get("year", "report")
        if isinstance(year, str) and year.isdigit():
            year = int(year)
        if isinstance(year, bool) or not (year in (None, "report", "previous") or isinstance(year, int) and 1900 <= year <= 2200):
            raise ValueError("year must be an explicit year, report, previous, or null")
        enums = {
            "scope": ("report", {"report", "consolidated", "parent"}),
            "period_kind": ("auto", {"auto", "duration", "instant", "none"}),
            "period_role": ("actual", {"actual", "change"}),
            "value_type": ("decimal", {"decimal", "text", "date", "enum"}),
            "mode": ("direct", {"direct", "formula", "direct_then_formula"}),
        }
        normalized = {}
        for key, (default, choices) in enums.items():
            chosen = value.get(key, default)
            if chosen not in choices:
                raise ValueError(f"invalid {key}")
            normalized[key] = chosen
        decimals = value.get("decimals")
        if decimals is not None and (isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 12):
            raise ValueError("decimals must be between 0 and 12")
        for key in ("unit", "currency"):
            if value.get(key) is not None and (not isinstance(value[key], str) or len(value[key]) > 32):
                raise ValueError(f"invalid {key}")
        for key in ("allow_cross_period", "hidden"):
            if key in value and not isinstance(value[key], bool):
                raise ValueError(f"{key} must be boolean")
        formula = value.get("formula")
        if formula:
            formula_dependencies(formula)
        if normalized["mode"] != "direct" and not formula:
            raise ValueError("formula is required for calculation modes")
        if normalized["mode"] != "direct" and normalized["value_type"] != "decimal":
            raise ValueError("formulas require decimal metrics")
        return cls(id=metric_id, name=name, description=description, year=year, decimals=decimals,
                   unit=value.get("unit") or None, currency=value.get("currency") or None,
                   formula=formula, allow_cross_period=value.get("allow_cross_period", False),
                   hidden=value.get("hidden", False), **lists, **normalized)

    def to_dict(self) -> dict:
        return asdict(self)


def validate_metrics(metrics: list[dict | MetricSpec]) -> list[MetricSpec]:
    if not isinstance(metrics, list) or not 1 <= len(metrics) <= 200:
        raise ValueError("metrics must contain 1–200 definitions")
    specs = [MetricSpec.from_dict(x) for x in metrics]
    lookup = {x.id: x for x in specs}
    if len(lookup) != len(specs):
        raise ValueError("duplicate metric id")
    graph = {x.id: formula_dependencies(x.formula) if x.formula else set() for x in specs}
    for key, dependencies in graph.items():
        missing = dependencies - lookup.keys()
        if missing:
            raise ValueError(f"missing dependency for {key}: {', '.join(sorted(missing))}")
    visiting, visited = set(), set()

    def visit(key):
        if key in visiting:
            raise ValueError("formula dependency cycle")
        if key in visited:
            return
        visiting.add(key)
        for dependency in graph[key]:
            visit(dependency)
        visiting.remove(key)
        visited.add(key)

    for key in graph:
        visit(key)
    return specs
