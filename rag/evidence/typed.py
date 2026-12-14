"""Typed source-backed extraction, independent of models, storage and finance catalogs."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, DecimalException
import copy
import re

from rag.evidence.engine import _blank, _calculate, _convert, _direct, _positions
from rag.evidence.facts import MONEY_UNITS, build_facts, label_key, normalize, numeric, region
from rag.evidence.retrieval import build_packet
from rag.evidence.schema import MetricSpec
from rag.evidence.v2_contract import ROLES, VERSION, digest, validate_spec


class EvidenceMismatch(ValueError):
    pass


def _related(left, right):
    if left[0]["page_index"] != right[0]["page_index"]:
        return False
    a, b = left[1], right[1]
    if a.get("row") is not None and b.get("row") is not None:
        return a["row"] == b["row"] and a.get("table_layout") == b.get("table_layout")
    box, other = a["bbox"], b["bbox"]
    return min(box[3], other[3]) - max(box[1], other[1]) >= -3


def _text(items):
    return "".join(line["text"] for _, line in sorted(items, key=lambda item: (item[0]["page_index"], item[1]["bbox"][1], item[1]["bbox"][0])))


def _column_related(label, value):
    lp, header = label
    vp, cell = value
    box = header.get("span_bbox") or header["bbox"]
    cx = (cell["bbox"][0] + cell["bbox"][2]) / 2
    aligned = box[0] - 35 <= cx <= box[2] + 35
    if lp["page_index"] == vp["page_index"]:
        return aligned and header["bbox"][1] < cell["bbox"][1]
    if vp["page_index"] != lp["page_index"] + 1:
        return False
    left = next((t for t in lp.get("tables", []) if header["id"] in t["line_ids"]), None)
    right = next((t for t in vp.get("tables", []) if cell["id"] in t["line_ids"]), None)
    if not left or not right:
        return False
    return (
        aligned
        and left["bbox"][3] > lp["height"] * 0.75
        and right["bbox"][1] < vp["height"] * 0.3
        and abs(left["bbox"][0] / lp["width"] - right["bbox"][0] / vp["width"]) < 0.05
        and abs(left["bbox"][2] / lp["width"] - right["bbox"][2] / vp["width"]) < 0.05
        and (not left.get("title") or not right.get("title") or left["title"] == right["title"])
    )


def _refs(fact, lookup):
    refs = fact.get("refs")
    if not isinstance(refs, dict) or set(refs) - ROLES or not refs.get("value"):
        raise EvidenceMismatch("fact_source_references_missing")
    resolved = {}
    for role, ids in refs.items():
        if not isinstance(ids, list) or len(ids) > 40 or any(not isinstance(i, str) or i not in lookup for i in ids):
            raise EvidenceMismatch("unknown_source_line")
        resolved[role] = [lookup[i] for i in dict.fromkeys(ids)]
    return resolved


def _regions(items):
    result, seen = [], set()
    for page, line in items:
        if line["id"] in seen:
            continue
        seen.add(line["id"])
        box = line["bbox"]
        if not (len(box) == 4 and 0 <= box[0] < box[2] <= page["width"] and 0 <= box[1] < box[3] <= page["height"]):
            raise EvidenceMismatch("source_geometry_invalid")
        result.append(region(page, box, line_id=line["id"], text=line["text"]))
    return result


def _validate_fact(fact, field, metric, lookup, fiscal_year, *, bind_subject_row=False, dimensions=None, allow_semantic_label=False):
    if not isinstance(fact, dict) or set(fact) - {"key", "entity", "group", "value", "unit", "year", "scope", "refs"}:
        raise EvidenceMismatch("invalid_fact_shape")
    raw = fact.get("value")
    if not isinstance(raw, str) or not raw or len(raw) > 4000:
        raise EvidenceMismatch("raw_fact_value_required")
    resolved = _refs(fact, lookup)
    source_refs = copy.deepcopy(fact["refs"])
    source_text = normalize(_text(resolved["value"]))
    if normalize(raw) not in source_text:
        raise EvidenceMismatch("value_not_in_cited_source")
    if numeric(raw) is not None and not re.search(r"(?<![\d.,])" + re.escape(normalize(raw)) + r"(?![\d.,])", source_text):
        raise EvidenceMismatch("numeric_token_not_exact")
    if re.search(r"(?:非|不|未)" + re.escape(normalize(raw)), source_text):
        raise EvidenceMismatch("qualified_source_value")
    labels = resolved.get("label", [])
    # Inline disclosures may contain both the label and the value in one
    # original sentence. Reuse that exact line only when its label is explicit.
    if not labels and field.get("label_axis") == "context" and any(normalize(a) in source_text for a in [field["label"], *field.get("aliases", [])]):
        labels = resolved["label"] = resolved["value"]
        source_refs["label"] = list(source_refs["value"])
    aliases = [normalize(x) for x in [field["label"], *field.get("aliases", [])]]
    label_text = normalize(_text(labels))
    if not label_text or not allow_semantic_label and not any(alias in label_text for alias in aliases):
        raise EvidenceMismatch("fact_label_not_supported")
    # A label and numeric value must identify one physical/logical row, not two
    # unrelated rows that happen to occur on the same page.
    decimal = field.get("type") == "decimal"
    axis = field.get("label_axis", "row")
    if decimal and axis == "context":
        inline = [alias for alias in aliases if alias in source_text]
        if inline:
            separators = ["为", "共", "计", "合计", "总计", "约", ":", "(", ")", "人民币"]
            if field.get("unit"):
                separators.append(field["unit"])
            gap = "(?:" + "|".join(re.escape(s) for s in separators) + "){0,12}"
            if not any(re.search(re.escape(alias) + gap + re.escape(normalize(raw)) + r"(?![\d.,])", source_text) for alias in inline):
                raise EvidenceMismatch("context_label_value_not_bound")
        elif not any(_related(label, value) for label in labels for value in resolved["value"]):
            raise EvidenceMismatch("label_value_context_mismatch")
    if axis == "row" and not allow_semantic_label and label_key(label_text) not in {label_key(a) for a in aliases}:
        raise EvidenceMismatch("qualified_row_label_mismatch")
    if not decimal and axis in ("row", "column") and normalize(raw) != source_text:
        if not any(source_text in (a + normalize(raw), a + ":" + normalize(raw)) for a in aliases):
            raise EvidenceMismatch("text_cell_value_incomplete")
    if decimal and axis == "row" and not any(_related(label, value) for label in labels for value in resolved["value"]):
        raise EvidenceMismatch("label_value_row_mismatch")
    if axis == "column":
        for vp, val in resolved["value"]:
            if not any(_column_related((lp, lab), (vp, val)) for lp, lab in labels):
                raise EvidenceMismatch("column_label_mismatch")
    value = numeric(raw) if decimal else raw.strip()
    if decimal and value is None:
        raise EvidenceMismatch("invalid_numeric_source")
    unit = fact.get("unit") or None
    if decimal and field.get("unit"):
        unit_text = normalize(_text(resolved.get("unit", [])) + raw)
        if not unit or normalize(unit) not in unit_text:
            raise EvidenceMismatch("unit_not_supported")
        explicit_units = re.findall(r"亿元|万元|千元|元/股|元|股|百分点|%", unit_text)
        if unit not in explicit_units:
            raise EvidenceMismatch("source_unit_evidence_mismatch")
        if unit != field["unit"] and not (unit in MONEY_UNITS and field["unit"] in MONEY_UNITS):
            raise EvidenceMismatch("incompatible_unit")
        if metric.currency == "CNY" and "人民币" not in normalize(_text(resolved.get("unit", []) + resolved.get("context", []))):
            raise EvidenceMismatch("currency_source_missing")
    year = fact.get("year")
    requested = metric.year
    if requested in ("report", "previous"):
        requested = fiscal_year - int(requested == "previous") if fiscal_year else None
        if requested is None:
            raise EvidenceMismatch("report_year_unknown")
        if metric.period_kind == "none" and year is None:
            year = requested
    if metric.period_kind != "none":
        if requested is None or type(year) is not int or year != requested:
            raise EvidenceMismatch("report_period_unknown_or_mismatch")
        period_items = resolved.get("period", [])
        if not period_items:
            raise EvidenceMismatch("period_source_missing")
        explicit = re.findall(r"(?<!\d)(20\d{2})(?!\d)", normalize(_text(period_items)))
        if explicit and str(year) not in explicit:
            raise EvidenceMismatch("period_source_mismatch")
        if not explicit and not re.search("本期|本年|期末|当期", _text(period_items)):
            raise EvidenceMismatch("period_source_ambiguous")
        # A column header's x span must cover the value column. A caption with
        # multiple years cannot be used as a synthetic current-year header.
        for page, header in period_items:
            text = normalize(header["text"])
            if re.search(r"20\d{2}|本期|本年|期末", text):
                for vp, val in resolved["value"]:
                    if vp["page_index"] == page["page_index"] and header["bbox"][3] <= val["bbox"][1]:
                        cx = (val["bbox"][0] + val["bbox"][2]) / 2
                        hx = (header["bbox"][0] + header["bbox"][2]) / 2
                        span = header.get("span_bbox")
                        if span and span[0] <= cx <= span[2]:
                            continue
                        if header.get("row") is not None and abs(cx - hx) > max(24, (header["bbox"][2] - header["bbox"][0]) / 2 + 8):
                            raise EvidenceMismatch("year_column_mismatch")
    scope = fact.get("scope", "report")
    if scope not in ("report", "consolidated", "parent") or metric.scope != "report" and scope != metric.scope:
        raise EvidenceMismatch("scope_mismatch")
    if metric.scope != "report":
        context = normalize(_text(resolved.get("scope", []) + resolved.get("context", [])))
        scope_hints = ("母公司",) if metric.scope == "parent" else ("合并", "主要会计数据", "主要财务指标")
        if not any(h in context for h in scope_hints) or metric.scope == "consolidated" and "母公司" in context and "合并" not in context:
            raise EvidenceMismatch("scope_source_missing")
    entity = fact.get("entity") or ""
    if not isinstance(entity, str) or len(entity) > 512:
        raise EvidenceMismatch("invalid_entity")
    if entity:
        # A name is its own source-backed identity. This never supplies a
        # missing subject for an amount, another name or another fact.
        if not resolved.get("subject") and normalize(entity) == normalize(raw) and numeric(raw) is None:
            resolved["subject"] = resolved["value"]
            source_refs["subject"] = list(source_refs["value"])
        if normalize(entity) not in normalize(_text(resolved.get("subject", []))):
            raise EvidenceMismatch("subject_not_supported")
        if bind_subject_row and not any(_related(s, v) for s in resolved.get("subject", []) for v in resolved["value"]):
            raise EvidenceMismatch("subject_value_row_mismatch")
    if decimal:
        ids = frozenset(line["id"] for _, line in resolved["value"])
        candidates = (dimensions or {}).get(ids, [])
        if metric.scope != "report" and not candidates:
            raise EvidenceMismatch("source_table_dimensions_unresolved")
        if candidates:
            valid = [
                item
                for item in candidates
                if (metric.scope == "report" or item["scope"] == scope)
                and ((item.get("year") in (None, requested) if requested is not None else True) if metric.period_kind == "none" else item.get("year") == year)
                and item.get("period_role", "actual") == metric.period_role
                and (metric.period_kind in ("none", "auto") or item.get("period_kind") == metric.period_kind)
                and (not item.get("unit") or item["unit"] == unit)
            ]
            if axis == "row":
                valid = [item for item in valid if label_key(item["label"]) in {label_key(a) for a in aliases}]
            if metric.row_hints:
                valid = [item for item in valid if item.get("row_label") is None or label_key(item["row_label"]) in {label_key(h) for h in metric.row_hints}]
            if not valid:
                raise EvidenceMismatch("source_table_dimensions_mismatch")
    evidence = {
        "level": "line",
        "regions": _regions(resolved["value"]),
        "value_regions": _regions(resolved["value"]),
        "label_regions": _regions(labels),
        "header_regions": _regions(resolved.get("period", [])),
        "context_regions": _regions([item for role, items in resolved.items() if role not in ("value", "label", "period") for item in items]),
        "value_line_ids": [line["id"] for _, line in resolved["value"]],
    }
    blocks = []
    for page, line in resolved["value"]:
        table = next((t for t in page.get("tables", []) if line["id"] in t["line_ids"]), None)
        blocks.append(region(page, table["bbox"], block_id=table["id"]) if table else region(page, [0, 0, page["width"], page["height"]], source_level="page"))
    evidence["block_regions"] = list({(r["page"], tuple(r["bbox"])): r for r in blocks}.values())
    target_unit = field.get("unit") or unit
    converted = _convert(value, unit, target_unit, None) if decimal else value
    group = fact.get("group", "")
    if not isinstance(group, str) or len(group) > 64:
        raise EvidenceMismatch("invalid_fact_group")
    return {
        "key": field["key"],
        "entity": entity,
        "group": group,
        "name": field["label"],
        "value": converted,
        "raw_value": raw,
        "unit": target_unit,
        "year": year,
        "scope": scope,
        "currency": metric.currency,
        "status": "verified",
        "evidence": evidence,
        "source_refs": source_refs,
    }


def _identity_names(packet, lookup, execution):
    labels = {normalize(x) for x in execution.get("entity_labels", [])}
    hints = execution.get("identity_hints", [])
    names = set()
    for page in packet["pages"]:
        start = 0
        if hints:
            anchors = [i for i, line in enumerate(page["lines"]) if any(re.fullmatch(r"[一二三四五六七八九十百0-9()、.]*" + re.escape(normalize(hint)), normalize(line["text"])) for hint in hints)]
            if not anchors:
                continue
            start = min(anchors) + 1
        has_structured_labels = any(normalize(line["text"]) in labels and line.get("row") is not None for line in page["lines"][start:])
        for i, line in enumerate(page["lines"]):
            if i < start:
                continue
            if normalize(line["text"]) not in labels:
                continue
            if has_structured_labels and line.get("row") is None:
                continue
            label = lookup[line["id"]]
            candidates = [lookup[x["id"]] for x in page["lines"][i + 1 : i + 5] if x["xy"][0] >= line["xy"][2] - 3 and _related(label, lookup[x["id"]])]
            if candidates:
                names.add(normalize(candidates[0][1]["text"]))
    return names


def _finish(metric, execution, facts, packet, lookup):
    result = _blank(metric)
    kind = execution["kind"]
    required = {f["key"] for f in execution["fields"] if f.get("required", True)}
    groups = defaultdict(list)
    for fact in facts:
        groups[(normalize(fact["entity"]), fact["group"]) if kind == "risk_facts" else normalize(fact["entity"])].append(fact)
    if execution.get("grouped") and "" in groups:
        raise EvidenceMismatch("group_subject_required")
    for group in [facts] if kind == "risk_facts" else groups.values():
        if not required.issubset({f["key"] for f in group}):
            raise EvidenceMismatch("required_input_missing")
    if kind == "risk_facts" and execution.get("sum_field"):
        sum_field = execution["sum_field"]
        total_labels = {normalize(s) for s in execution.get("total_entity_labels", [])}
        totals = [f for f in facts if f["key"] == sum_field and normalize(f["entity"]) in total_labels]
        parts = [f for f in facts if f["key"] == sum_field and normalize(f["entity"]) not in total_labels]
        if len(totals) != 1 or not parts or len({(f["unit"], f["year"]) for f in totals + parts}) != 1:
            raise EvidenceMismatch("summary_total_or_complete_detail_missing")
        if sum(Decimal(f["value"]) for f in parts) != Decimal(totals[0]["value"]):
            raise EvidenceMismatch("summary_component_total_mismatch")
        for (entity, _), group in groups.items():
            if entity not in total_labels and not required.issubset({f["key"] for f in group}):
                raise EvidenceMismatch("summary_detail_fields_missing")
            anchor = [lookup[i] for i in group[0]["source_refs"]["value"]]
            for fact in group[1:]:
                if not any(_related(a, lookup[i]) for a in anchor for i in fact["source_refs"]["value"]):
                    raise EvidenceMismatch("summary_detail_row_mismatch")
    if execution.get("entity_labels"):
        expected = _identity_names(packet, lookup, execution)
        actual = {normalize(name) for name in groups}
        if not expected or expected != actual:
            raise EvidenceMismatch("entity_set_incomplete")
    if execution.get("subject_required") and any(not f["entity"] for f in facts):
        raise EvidenceMismatch("subject_required")
    # Conflicting repetitions are not resolved by selecting the first model fact.
    seen = {}
    for f in facts:
        key = (f["entity"], f.get("group", ""), f["key"], f["year"], f["scope"])
        value = (f["value"], f["unit"])
        if key in seen and seen[key] != value:
            raise EvidenceMismatch("conflicting_fact_values")
        seen[key] = value
    dedup = {}
    for f in facts:
        dedup.setdefault((f["entity"], f.get("group", ""), f["key"], f["year"], f["scope"]), f)
    facts = list(dedup.values())
    evidence = {"level": "line" if kind in ("scalar", "entity_set") else "block", "regions": [], "context_regions": []}
    for fact in facts:
        evidence["regions"].extend(fact["evidence"]["regions"] if kind in ("scalar", "entity_set") else fact["evidence"]["block_regions"])
        evidence["context_regions"].extend(fact["evidence"]["label_regions"] + fact["evidence"]["header_regions"] + fact["evidence"]["context_regions"])
    evidence["regions"] = list({(r["page"], tuple(r["bbox"])): r for r in evidence["regions"]}.values())
    if kind not in ("scalar", "entity_set"):
        evidence["block_regions"] = evidence["regions"]
        if any(r.get("source_level") == "page" for r in evidence["regions"]):
            evidence["level"] = "page"
    if not evidence["regions"]:
        raise EvidenceMismatch("value_evidence_missing")
    result.update(
        status="verified",
        reason=None,
        evidence=evidence,
        facts=facts,
        conf=1,
        source="DeepDoc / MiniMax",
        method="llm",
        note="原文事实及证据已校验",
        year=facts[0].get("year"),
        page=evidence["regions"][0]["page"],
        positions=_positions(evidence["regions"]),
        row_positions=_positions(evidence["regions"]),
    )
    if kind == "scalar":
        if len(facts) != 1:
            raise EvidenceMismatch("scalar_must_have_one_current_value")
        fact = facts[0]
        result.update(value=fact["value"], raw_value=fact["raw_value"], unit=fact["unit"])
    elif kind == "entity_set":
        result.update(value="、".join(dict.fromkeys(f["value"] for f in facts)), raw_value=[f["raw_value"] for f in facts])
    elif kind == "calculation_inputs":
        all_inputs, calculated = [], []
        for entity, group in groups.items():
            inputs = {f["key"]: f for f in group}
            formula = MetricSpec.from_dict({**metric.to_dict(), "value_type": "decimal", "mode": "formula", "formula": execution["expression"]})
            row = _calculate(formula, inputs, packet["report_year"])
            if row["status"] != "verified":
                raise EvidenceMismatch(row["reason"])
            calculated.append((entity, row))
            all_inputs.extend({**item, "name": (entity + " " + item["name"]).strip()} for item in row["calculation"]["inputs"])
        if execution.get("aggregate") and len(calculated) > 1:
            summed = {}
            for key in required:
                same = [f for f in facts if f["key"] == key]
                if len({(f["unit"], f["scope"], f["year"]) for f in same}) != 1:
                    raise EvidenceMismatch("aggregate_dimension_mismatch")
                summed[key] = {**same[0], "value": str(sum(Decimal(f["value"]) for f in same)), "evidence": {"regions": [r for f in same for r in f["evidence"]["regions"]]}}
            row = _calculate(formula, summed, packet["report_year"])
            if row["status"] != "verified":
                raise EvidenceMismatch(row["reason"])
            final_value = "；".join(f"{name}：{r['value']}{metric.unit or ''}" for name, r in calculated) + f"；合计加权：{row['value']}{metric.unit or ''}"
            result["aggregate_value"] = row["value"]
            result["unit"] = None
        else:
            row = calculated[0][1]
            final_value = row["value"]
        result.update(
            value=final_value,
            raw_value=[f["raw_value"] for f in facts],
            origin="calculated",
            row_positions=[],
            calculation={**row["calculation"], "inputs": all_inputs, "group_results": [{"entity": entity, "value": item["value"]} for entity, item in calculated]},
        )
    elif kind == "count":
        expected_count = execution.get("expected_count")
        if packet["coverage"]["budget_incomplete"] or not expected_count or len(groups) != expected_count:
            raise EvidenceMismatch("count_coverage_incomplete")
        statuses = execution.get("status_values", [])
        if not statuses:
            raise EvidenceMismatch("count_states_required")
        result.update(
            value=str(sum(any(f["value"] in statuses for f in group) for group in groups.values())),
            origin="calculated",
            row_positions=[],
            calculation={"expression": "count_matching_source_states", "inputs": facts, "exact_result": None, "decimals": 0},
        )
    else:
        # Risk display is composed only from individually supported fields.
        result.update(
            value="；".join((f["entity"] + " " if f["entity"] else "") + f["name"] + "：" + f["value"] + (f["unit"] or "") for f in facts),
            raw_value=[f["raw_value"] for f in facts],
            origin="summary",
            row_positions=[],
        )
    if execution.get("review_reason"):
        result.update(status="needs_review", reason="semantic_label_unconfirmed" if execution.get("allow_semantic_label") else "business_scope_unconfirmed", note=execution["review_reason"], conf=0)
    if not execution.get("allow_semantic_label") and any(normalize(f["value"]) in ("不适用", "无") for f in facts) and len(facts) == 1:
        result.update(status="not_applicable", reason="explicit_source_not_applicable")
    return result


def _resolve_primary_scopes(document, facts):
    """Bind an unspecified scope to its own primary-disclosure table heading.

    A heading elsewhere in the document, inherited section text alone, or an
    explicit parent-company scope cannot supply this evidence. V1 is unchanged.
    """
    pages = {p["page_index"]: p for p in document["pages"]}
    primary = re.compile(r"[一二三四五六七八九十百0-9()、.]*主要(?:会计数据|财务指标)")
    for fact in facts:
        if fact["scope"] not in ("report", "consolidated") or "母公司" in normalize(fact.get("context", "")):
            continue
        anchors = []
        for block in fact["evidence"].get("block_regions", []):
            page = pages[block["page_index"]]
            table = next((t for t in page.get("tables", []) if t["id"] == block.get("block_id")), None)
            if table is None:
                continue
            ids = set(table["line_ids"]) | set(table.get("context_line_ids", []))
            anchors.extend((page, line) for line in page["lines"] if line["id"] in ids and primary.fullmatch(normalize(line["text"])))
            title = normalize(table.get("title", ""))
            if primary.fullmatch(title):
                anchors.extend((page, line) for line in page["lines"] if normalize(line["text"]) == title and 0 <= table["bbox"][1] - line["bbox"][3] <= page["height"] * 0.12)
        if anchors:
            fact["scope"] = "consolidated"
            if re.search(r"(?:本期|本年|本报告期)(?:末)?比(?:上|同)", normalize("".join(fact.get("column_path", [])))):
                fact["period_role"] = "change"
            contexts = [*fact["evidence"]["context_regions"], *_regions(anchors)]
            fact["evidence"]["context_regions"] = list({(r["page_index"], tuple(r["bbox"])): r for r in contexts}.values())


def extract_typed(document, spec, complete, *, retrieval_round=0, token_counter=None, prepared=None, force_model=False):
    metric, execution = validate_spec(spec)
    packet, lookup = prepared or build_packet(document, spec, retrieval_round, token_counter=token_counter)
    source_facts, fiscal_year = build_facts(copy.deepcopy(document))
    _resolve_primary_scopes(document, source_facts)
    dimensions = defaultdict(list)
    for source_fact in source_facts:
        dimensions[frozenset(source_fact["evidence"].get("value_line_ids", []))].append(source_fact)
    identity = {
        "schema_version": 2,
        "parse_version": document["parse_version"],
        "document_hash": document.get("document_hash"),
        "page_count": document["page_count"],
        "spec_version": digest(spec),
        "execution_version": VERSION,
        "coverage": packet["coverage"],
        "packet_hash": packet["packet_hash"],
    }
    if not force_model and execution.get("prefer_rule") and execution["kind"] in ("scalar", "calculation_inputs"):
        target = execution["fields"][0]
        rule_spec = MetricSpec.from_dict({**metric.to_dict(), "name": target["label"], "aliases": target.get("aliases", [])}) if execution["kind"] == "scalar" else metric
        direct = _direct(rule_spec, source_facts, fiscal_year)
        if direct["status"] == "verified":
            direct.update(name=metric.name, desc=metric.description, metric_spec=metric.to_dict())
            direct["coverage"] = {**packet["coverage"], "scope": "full_document_fact_index", "selected_pages": sorted({r["page"] for r in direct["evidence"]["regions"]})}
            return {**identity, "coverage": direct["coverage"], "indicator": {**direct, "method": "rule"}, "packet": packet}
    reply = complete(packet)
    meta = {}
    if isinstance(reply, tuple):
        reply, meta = reply
    if not isinstance(reply, dict) or reply.get("indicator_id") != metric.id or reply.get("status") not in ("found", "not_in_evidence", "needs_review"):
        raise ValueError("invalid_single_indicator_response")
    if set(reply) - {"indicator_id", "status", "facts", "note"}:
        raise ValueError("unknown_model_response_field")
    raw_facts = reply.get("facts")
    if not isinstance(raw_facts, list) or len(raw_facts) > 1000:
        raise ValueError("invalid_fact_list")
    result = _blank(metric)
    if reply["status"] != "found":
        result.update(
            status="not_found" if reply["status"] == "not_in_evidence" else "needs_review",
            reason="candidate_evidence_missing" if reply["status"] == "not_in_evidence" else "model_evidence_ambiguous",
            note=str(reply.get("note") or "")[:1000],
        )
    else:
        try:
            if not raw_facts:
                raise EvidenceMismatch("found_without_facts")
            defs = {f["key"]: f for f in execution["fields"]}
            if any(not isinstance(f, dict) or f.get("key") not in defs for f in raw_facts):
                raise EvidenceMismatch("unexpected_fact_key")
            selected = raw_facts
            if metric.period_kind != "none":
                requested = metric.year
                if requested in ("report", "previous"):
                    requested = packet["report_year"] - int(requested == "previous") if packet["report_year"] else None
                selected = [f for f in raw_facts if type(f.get("year")) is int and f["year"] == requested]
                if not selected:
                    raise EvidenceMismatch("target_period_fact_missing")
            bind_subject = bool(execution.get("subject_required") or execution.get("grouped") or execution["kind"] in ("count", "risk_facts"))
            facts = [
                _validate_fact(
                    f, defs[f["key"]], metric, lookup, packet["report_year"], bind_subject_row=bind_subject, dimensions=dimensions, allow_semantic_label=execution.get("allow_semantic_label", False)
                )
                for f in selected
            ]
            if execution["kind"] == "scalar" and execution.get("identity_hints"):
                for fact in facts:
                    pages = [lookup[i][0] for i in fact["source_refs"]["value"]]
                    if not any(
                        re.fullmatch(r"[一二三四五六七八九十百0-9()、.]*" + re.escape(normalize(hint)), normalize(line["text"]))
                        for page in pages
                        for line in page["lines"]
                        for hint in execution["identity_hints"]
                    ):
                        raise EvidenceMismatch("value_subject_context_unconfirmed")
            result = _finish(metric, execution, facts, packet, lookup)
        except (EvidenceMismatch, DecimalException, ValueError) as error:
            result.update(status="needs_review", reason=str(error), note="事实或口径证据未通过校验")
    result["coverage"] = packet["coverage"]
    return {**identity, "indicator": result, "packet": packet, "model_meta": meta, "model_response": reply}
