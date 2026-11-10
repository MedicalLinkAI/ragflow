"""Source-backed direct values and reproducible Decimal calculations."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, DecimalException, ROUND_HALF_UP, localcontext
import hashlib
import json
import re

from rag.evidence.facts import MONEY_UNITS, build_facts, label_key, normalize
from rag.evidence.schema import MetricSpec, formula_dependencies, validate_metrics


def _blank(spec, status="not_found", reason="no_matching_evidence"):
    return {"id": spec.id, "en": spec.id, "name": spec.name, "desc": spec.description,
            "value": None, "raw_value": None, "unit": spec.unit, "currency": spec.currency,
            "year": spec.year, "scope": spec.scope, "origin": "direct", "status": status,
            "reason": reason, "note": reason, "source": "未找到", "page": None,
            "conf": 0, "positions": [], "row_positions": [], "evidence": None,
            "metric_spec": spec.to_dict()}


def _positions(regions):
    return [[r["page"], r["bbox"][0], r["bbox"][2], r["bbox"][1], r["bbox"][3]] for r in regions]


def _convert(value, source, target, decimals):
    if source == target or not target:
        result = value
    elif source in MONEY_UNITS and target in MONEY_UNITS:
        # Preserve the precision of the disclosed amount when changing magnitude.
        shift = MONEY_UNITS[source].adjusted() - MONEY_UNITS[target].adjusted()
        result = value * MONEY_UNITS[source] / MONEY_UNITS[target]
        result = result.quantize(Decimal(1).scaleb(value.as_tuple().exponent + shift))
    else:
        raise ValueError("incompatible_unit")
    if decimals is not None:
        result = result.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    return str(result)


def _direct(spec, facts, fiscal_year, selector=None, review_choice=None):
    year = spec.year
    if year in ("report", "previous"):
        if fiscal_year is None and spec.period_kind != "none":
            return _blank(spec, "needs_review", "report_year_unknown")
        year = fiscal_year - (year == "previous") if fiscal_year else None
    aliases = [label_key(x) for x in [spec.name, *spec.aliases]]
    candidates, semantic_candidates = [], []
    for fact in facts:
        # Column-oriented metrics need an explicit row basis (e.g. profit before
        # or after non-recurring items). Hints apply to that additional axis.
        if spec.row_hints and fact.get("row_label") is not None and label_key(fact["row_label"]) not in {label_key(x) for x in spec.row_hints}:
            continue
        if spec.scope != "report" and fact["scope"] != spec.scope:
            continue
        if spec.period_kind != "none" and year is not None and fact["year"] != year:
            continue
        if spec.period_kind not in ("auto", "none") and fact["period_kind"] != spec.period_kind:
            continue
        if fact["period_role"] != spec.period_role:
            continue
        if spec.currency and fact.get("value_state", "value") == "value" and fact.get("currency") != spec.currency:
            continue
        if spec.column_hints and not all(normalize(x) in normalize(" ".join(fact["column_path"])) for x in spec.column_hints):
            continue
        if spec.value_type == "decimal":
            if fact["number"] is None and fact.get("value_state", "value") == "value":
                continue
            if fact.get("value_state", "value") == "value" and spec.unit and fact["unit"] and spec.unit != fact["unit"] and not (spec.unit in MONEY_UNITS and fact["unit"] in MONEY_UNITS):
                continue
        key = label_key(fact["label"])
        exact = any(key == x for x in aliases)
        prefix = any(key.startswith(x + "(") or key.startswith(x + ":") for x in aliases)
        source_score = max((len(spec.source_hints) - i for i, hint in enumerate(spec.source_hints)
                            if normalize(hint) in normalize(fact["context"])), default=0)
        record = (100 * exact + 80 * prefix + 10 * source_score, fact)
        semantic_candidates.append(record)
        if exact or prefix:
            candidates.append(record)
    if not candidates and selector is not None:
        pool = sorted(semantic_candidates, key=lambda x: (-x[0], x[1]["id"]))[:30]
        chosen = selector(spec.to_dict(), [{k: v for k, v in f.items() if k not in ("number",)} for _, f in pool])
        candidates = [(score, f) for score, f in pool if f["id"] == chosen]
    if not candidates:
        return _blank(spec)
    if review_choice:
        chosen = [record for record in candidates if record[1]["id"] == review_choice]
        if not chosen:
            raise ValueError("review_fact_not_in_valid_candidates")
        candidates = chosen
    candidates.sort(key=lambda x: (-x[0], x[1]["evidence"]["regions"][0]["page_index"], x[1]["id"]))
    # An explicit source preference selects a source tier; ties require consistency.
    best_score = candidates[0][0]
    best = [f for score, f in candidates if score == best_score]
    canonical = {str((f["number"] * MONEY_UNITS.get(f.get("unit"), Decimal(1))).normalize())
                 if spec.value_type == "decimal" and f["number"] is not None
                 else f.get("value_state", "value") + ":" + normalize(f["raw_value"]) for f in best}
    if len(canonical) > 1:
        result = _blank(spec, "needs_review", "conflicting_source_values")
        result["candidates"] = [{"raw_value": f["raw_value"], "evidence": f["evidence"], "fact_id": f["id"]} for f in best]
        return result
    fact = best[0]
    result = _blank(spec)
    if fact.get("value_state") in ("missing", "not_applicable"):
        state = fact["value_state"]
        result.update(status="not_applicable" if state == "not_applicable" else "not_found",
                      reason="source_value_" + state, raw_value=fact["raw_value"], evidence=fact["evidence"],
                      page=fact["evidence"]["regions"][0]["page"], year=fact["year"], scope=fact["scope"])
        return result
    if spec.value_type == "decimal":
        if not fact.get("unit") and spec.unit:
            return _blank(spec, "needs_review", "unit_evidence_missing")
        try:
            value = _convert(fact["number"], fact.get("unit"), spec.unit or fact.get("unit"), spec.decimals)
        except (ValueError, DecimalException):
            return _blank(spec, "needs_review", "unit_conversion_failed")
    else:
        value = fact["raw_value"].strip()
        if spec.value_type == "date":
            match = re.search(r"(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})", normalize(value))
            if not match:
                return _blank(spec, "needs_review", "date_not_explicit")
            try:
                value = datetime(*map(int, match.groups())).date().isoformat()
            except ValueError:
                return _blank(spec, "needs_review", "date_invalid")
    evidence = {**fact["evidence"], "fact_id": fact["id"], "column_path": fact["column_path"]}
    result.update(value=value, raw_value=fact["raw_value"], unit=spec.unit or fact.get("unit"),
                  currency=fact.get("currency") if (spec.unit or fact.get("unit")) in MONEY_UNITS or spec.currency else None,
                  year=fact.get("year"), scope=fact["scope"], status="verified",
                  reason=None, note="原文直接披露", source="DeepDoc 原文", conf=1,
                  page=evidence["regions"][0]["page"], evidence=evidence,
                  positions=_positions(evidence["regions"]), row_positions=_positions(evidence["regions"]))
    if review_choice:
        result["review"] = {"method": "human_source_selection", "fact_id": review_choice}
        result["note"] = "人工确认原文候选"
    return result


@dataclass
class Quantity:
    value: Decimal
    dimensions: dict

    @classmethod
    def from_result(cls, result):
        value = Decimal(result["value"])
        unit = result.get("unit")
        if unit in MONEY_UNITS:
            return cls(value * MONEY_UNITS[unit], {"money:" + (result.get("currency") or "unknown"): 1})
        if unit in (None, "", "%", "百分点", "倍"):
            return cls(value, {})
        return cls(value, {unit: 1})


def _arithmetic(expression, inputs):
    tree = ast.parse(expression, mode="eval")

    def evaluate(node):
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Name):
            return Quantity.from_result(inputs[node.id])
        if isinstance(node, ast.Constant):
            return Quantity(Decimal(ast.get_source_segment(expression, node)), {})
        if isinstance(node, ast.UnaryOp):
            item = evaluate(node.operand)
            return Quantity(-item.value if isinstance(node.op, ast.USub) else item.value, item.dimensions)
        if isinstance(node, ast.Call):
            values = [evaluate(x) for x in node.args]
            if any(v.dimensions != values[0].dimensions for v in values):
                raise ValueError("incompatible_dimensions")
            numbers = [v.value for v in values]
            functions = {"sum": lambda: sum(numbers), "avg": lambda: sum(numbers) / len(numbers),
                         "min": lambda: min(numbers), "max": lambda: max(numbers), "abs": lambda: abs(numbers[0])}
            if node.func.id == "abs" and len(values) != 1:
                raise ValueError("abs_requires_one_input")
            return Quantity(functions[node.func.id](), values[0].dimensions)
        left, right = evaluate(node.left), evaluate(node.right)
        if isinstance(node.op, (ast.Add, ast.Sub)):
            if left.dimensions != right.dimensions:
                raise ValueError("incompatible_dimensions")
            return Quantity(left.value + right.value if isinstance(node.op, ast.Add) else left.value - right.value, left.dimensions)
        dimensions = dict(left.dimensions)
        for key, power in right.dimensions.items():
            dimensions[key] = dimensions.get(key, 0) + power * (1 if isinstance(node.op, ast.Mult) else -1)
        dimensions = {k: v for k, v in dimensions.items() if v}
        return Quantity(left.value * right.value if isinstance(node.op, ast.Mult) else left.value / right.value, dimensions)

    with localcontext() as context:
        context.prec = 50
        return evaluate(tree)


def _calculate(spec, resolved, fiscal_year=None):
    dependencies = sorted(formula_dependencies(spec.formula))
    inputs = {key: resolved[key] for key in dependencies}
    def pending(reason):
        result = _blank(spec, "needs_review", reason)
        result["origin"] = "calculated"
        return result
    if not inputs:
        return pending("calculation_requires_source_inputs")
    if any(x["status"] != "verified" for x in inputs.values()):
        return pending("calculation_input_unverified")
    periods = {x.get("year") for x in inputs.values() if x.get("year") is not None}
    scopes = {x.get("scope") for x in inputs.values()}
    if len(periods) > 1 and not spec.allow_cross_period:
        return pending("calculation_period_mismatch")
    requested_year = (fiscal_year - (spec.year == "previous") if fiscal_year else None) if spec.year in ("report", "previous") else spec.year
    if requested_year and periods and periods != {requested_year} and not spec.allow_cross_period:
        return pending("calculation_period_mismatch")
    if len(scopes) > 1 or spec.scope != "report" and scopes != {spec.scope}:
        return pending("calculation_scope_mismatch")
    try:
        quantity = _arithmetic(spec.formula, inputs)
        currency = spec.currency or next((x.get("currency") for x in inputs.values() if x.get("currency")), None)
        if spec.unit in MONEY_UNITS:
            if quantity.dimensions != {"money:" + (currency or "unknown"): 1}:
                raise ValueError("calculation_unit_mismatch")
            amount = quantity.value / MONEY_UNITS[spec.unit]
        elif quantity.dimensions:
            if quantity.dimensions != {spec.unit: 1}:
                raise ValueError("calculation_unit_mismatch")
            amount = quantity.value
        else:
            amount, currency = quantity.value, None
        if not amount.is_finite():
            raise ValueError("non_finite_result")
        exact = str(amount)
        if spec.decimals is not None:
            amount = amount.quantize(Decimal(1).scaleb(-spec.decimals), rounding=ROUND_HALF_UP)
    except (DecimalException, ValueError, ZeroDivisionError) as error:
        return pending("calculation_failed:" + type(error).__name__)
    regions = []
    seen = set()
    for item in inputs.values():
        for reg in item["evidence"].get("block_regions", item["evidence"]["regions"]):
            key = json.dumps(reg, sort_keys=True)
            if key not in seen:
                seen.add(key)
                regions.append(reg)
    result = _blank(spec)
    evidence = {"level": "block", "regions": regions, "block_regions": regions,
                "input_metric_ids": dependencies}
    result.update(value=str(amount), unit=spec.unit, currency=currency, origin="calculated", status="verified",
                  reason=None, note="按已配置公式计算", source="公式计算", conf=1,
                  year=requested_year or (max(periods) if periods else None), scope=next(iter(scopes), spec.scope),
                  page=regions[0]["page"] if regions else None, evidence=evidence,
                  positions=_positions(regions), row_positions=[],
                  calculation={"expression": spec.formula, "exact_result": exact, "decimals": spec.decimals,
                               "inputs": [{"metric_id": key, "name": x["name"], "value": x["value"], "unit": x.get("unit"),
                                           "year": x.get("year"), "scope": x.get("scope"), "evidence": x["evidence"]} for key, x in inputs.items()]})
    return result


def extract_metrics(document, metrics, selector=None, review_choices=None):
    specs = validate_metrics(metrics)
    lookup = {x.id: x for x in specs}
    review_choices = review_choices or {}
    if not isinstance(review_choices, dict) or set(review_choices) - lookup.keys() or any(not isinstance(v, str) for v in review_choices.values()):
        raise ValueError("invalid_review_choices")
    facts, fiscal_year = build_facts(document)
    resolved = {}

    def resolve(key):
        if key in resolved:
            return resolved[key]
        spec = lookup[key]
        direct = _direct(spec, facts, fiscal_year, selector, review_choices.get(key)) if spec.mode != "formula" else None
        if direct and (direct["status"] != "not_found" or spec.mode == "direct"):
            resolved[key] = direct
        else:
            for dependency in formula_dependencies(spec.formula):
                resolve(dependency)
            resolved[key] = _calculate(spec, resolved, fiscal_year)
        return resolved[key]

    with localcontext() as context:
        context.prec = 50
        for spec in specs:
            resolve(spec.id)
    indicators = [resolved[x.id] for x in specs if not x.hidden]
    canonical = json.dumps([x.to_dict() for x in specs], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    summary = {status: sum(x["status"] == status for x in indicators) for status in ("verified", "needs_review", "not_found", "not_applicable", "failed")}
    return {"schema_version": 1, "parse_version": document["parse_version"],
            "spec_version": hashlib.sha256(canonical.encode()).hexdigest(),
            "report_year": fiscal_year, "extracted_at": datetime.now(timezone.utc).isoformat(),
            "model": "DeepDoc 原始证据", "indicators": indicators, "summary": summary,
            "quality_status": "completed" if summary["verified"] == len(indicators) else "partial",
            "dependency_results": {key: value for key, value in resolved.items() if lookup[key].hidden}}
