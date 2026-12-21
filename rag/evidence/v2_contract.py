"""Version-two single-indicator contracts. No financial vocabulary or credentials."""

from __future__ import annotations

from dataclasses import fields
import hashlib
import json
import re

from rag.evidence.schema import MetricSpec, formula_dependencies

MODEL = "Futurefab-MiniMax-M2.7"
PROFILE = {"version": 2, "model": MODEL, "max_tokens": 65536, "deadline_seconds": 300, "temperature": 0}
VERSION = "typed-evidence-2.5"
KINDS = {"scalar", "entity_set", "calculation_inputs", "risk_facts", "count"}
ROLES = {"value", "label", "period", "unit", "subject", "scope", "context"}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_profile(value):
    if value != PROFILE:
        raise ValueError("unsupported_execution_profile: MiniMax/65536/300/temperature=0 required")
    return dict(PROFILE)


def validate_spec(value):
    if not isinstance(value, dict) or set(value) - {f.name for f in fields(MetricSpec)} - {"execution"}:
        raise ValueError("invalid_single_metric_spec")
    if not isinstance(value.get("id"), str):
        raise ValueError("invalid_metric_identifier")
    metric = MetricSpec.from_dict({k: v for k, v in value.items() if k != "execution"})
    if metric.hidden:
        raise ValueError("v2_target_must_be_public")
    execution = value.get("execution")
    if not isinstance(execution, dict):
        raise ValueError("execution_required")
    allowed = {
        "kind",
        "fields",
        "prefer_rule",
        "expression",
        "grouped",
        "aggregate",
        "entity_labels",
        "expected_count",
        "status_values",
        "review_reason",
        "subject_required",
        "identity_hints",
        "sum_field",
        "total_entity_labels",
        "allow_semantic_label",
    }
    if set(execution) - allowed or execution.get("kind") not in KINDS:
        raise ValueError("invalid_execution_strategy")
    defs = execution.get("fields")
    if not isinstance(defs, list) or not 1 <= len(defs) <= 30:
        raise ValueError("execution_fields_required")
    keys = set()
    for item in defs:
        if not isinstance(item, dict) or set(item) - {"key", "label", "aliases", "type", "unit", "required", "label_axis"}:
            raise ValueError("invalid_fact_field")
        key = item.get("key", "")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", key) or key in keys:
            raise ValueError("duplicate_or_invalid_field_key")
        keys.add(key)
        if item.get("type", "text") not in {"text", "decimal"}:
            raise ValueError("invalid_field_type")
        if item.get("label_axis", "row") not in {"row", "column", "context"}:
            raise ValueError("invalid_label_axis")
        if not isinstance(item.get("label"), str) or not 1 <= len(item["label"]) <= 256:
            raise ValueError("invalid_field_label")
        if not isinstance(item.get("required", True), bool):
            raise ValueError("invalid_required_flag")
        aliases = item.get("aliases", [])
        if not isinstance(aliases, list) or len(aliases) > 30:
            raise ValueError("invalid_field_aliases")
        if item.get("unit") is not None and (not isinstance(item["unit"], str) or len(item["unit"]) > 32):
            raise ValueError("invalid_field_unit")
        for label in aliases:
            if not isinstance(label, str) or len(label) > 256:
                raise ValueError("invalid_field_alias")
    for key in ("entity_labels", "identity_hints", "status_values", "total_entity_labels"):
        items = execution.get(key, [])
        if not isinstance(items, list) or len(items) > 30 or any(not isinstance(s, str) or len(s) > 256 for s in items):
            raise ValueError("invalid_execution_list")
    for key in ("prefer_rule", "grouped", "aggregate", "subject_required", "allow_semantic_label"):
        if key in execution and not isinstance(execution[key], bool):
            raise ValueError("invalid_execution_flag")
    if execution.get("allow_semantic_label") and not execution.get("review_reason"):
        raise ValueError("semantic_label_requires_review")
    if "expected_count" in execution and (type(execution["expected_count"]) is not int or not 1 <= execution["expected_count"] <= 1000):
        raise ValueError("invalid_expected_count")
    if execution.get("review_reason") and (not isinstance(execution["review_reason"], str) or len(execution["review_reason"]) > 512):
        raise ValueError("invalid_review_reason")
    if execution["kind"] == "calculation_inputs":
        if not isinstance(execution.get("expression"), str):
            raise ValueError("calculation_expression_required")
        deps = formula_dependencies(execution.get("expression"))
        if not deps or not deps.issubset(keys):
            raise ValueError("calculation_fields_missing")
    if execution.get("sum_field") and (not isinstance(execution["sum_field"], str) or execution["sum_field"] not in keys):
        raise ValueError("sum_field_missing")
    return metric, execution


def validate_request(body):
    if set(body) - {"version", "parse_version", "metrics", "options", "execution_profile", "attempt_id", "retrieval_round", "bypass_cache", "native_model", "native_deadline_at"}:
        raise ValueError("unknown_v2_request_field")
    if type(body.get("version")) is not int or body["version"] != 2:
        raise ValueError("invalid_contract_version")
    if not isinstance(body.get("metrics"), list) or len(body["metrics"]) != 1:
        raise ValueError("one_target_metric_required")
    validate_spec(body["metrics"][0])
    validate_profile(body.get("execution_profile"))
    if type(body.get("native_model", False)) is not bool:
        raise ValueError("invalid_native_model_option")
    if "native_deadline_at" in body:
        deadline = body["native_deadline_at"]
        if not body.get("native_model") or type(deadline) not in (float, int) or not 0 < deadline < 10**12:
            raise ValueError("invalid_native_model_deadline")
    if type(body.get("bypass_cache", False)) is not bool:
        raise ValueError("invalid_cache_option")
    if not isinstance(body.get("attempt_id"), str) or not re.fullmatch(r"[a-f0-9]{32}", body.get("attempt_id", "")):
        raise ValueError("invalid_attempt_id")
    if type(body.get("retrieval_round", 0)) is not int or body.get("retrieval_round", 0) not in (0, 1):
        raise ValueError("invalid_retrieval_round")
    if not isinstance(body.get("parse_version"), str) or not re.fullmatch(r"[a-f0-9]{64}", body.get("parse_version", "")):
        raise ValueError("invalid_parse_version")
    return body["metrics"][0]
