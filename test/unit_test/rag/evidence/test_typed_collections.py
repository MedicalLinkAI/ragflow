import copy
import unittest

from rag.evidence.typed import extract_typed


def make_source(rows):
    lines = []

    def add(text, x, y, row=None):
        i = len(lines)
        lines.append({"id": f"p0:l{i}", "text": text, "bbox": [x, y, x + 75, y + 12], "row": row})
        return f"L1_{i}"

    add("2024年年度报告", 10, 5)
    add("实际控制人情况", 10, 25)
    unit = add("单位：元", 10, 43)
    add("姓名", 10, 60)
    amount_header = add("账面价值", 140, 60)
    type_header = add("受限类型", 240, 60)
    aliases = []
    for n, (name, amount, status) in enumerate(rows):
        y = 90 + n * 35
        label = add("姓名", 10, y, f"r{n}")
        person = add(name, 90, y, f"r{n}")
        value = add(amount, 140, y, f"r{n}")
        state = add(status, 240, y, f"r{n}")
        aliases.append((label, person, value, state))
    return (
        {"parse_version": "a" * 64, "document_hash": "b" * 64, "page_count": 1, "pages": [{"page_index": 0, "width": 500, "height": 800, "lines": lines, "tables": []}]},
        aliases,
        unit,
        amount_header,
        type_header,
    )


def fact(key, value, entity, value_id, label_id, subject, unit=None, unit_id=None, group=""):
    refs = {"value": [value_id], "label": [label_id], "subject": [subject]}
    if unit_id:
        refs["unit"] = [unit_id]
    return {"key": key, "entity": entity, "group": group, "value": value, "unit": unit, "year": None, "scope": "report", "refs": refs}


class TypedCollections(unittest.TestCase):
    def test_all_identity_rows_required(self):
        doc, ids, _, _, _ = make_source([("甲", "1", "无"), ("乙", "2", "无"), ("丙", "3", "无")])
        spec = {
            "id": "people",
            "name": "实际控制人",
            "year": None,
            "period_kind": "none",
            "value_type": "text",
            "source_hints": ["实际控制人情况"],
            "execution": {"kind": "entity_set", "grouped": True, "entity_labels": ["姓名"], "identity_hints": ["实际控制人情况"], "fields": [{"key": "name", "label": "姓名", "type": "text"}]},
        }
        facts = [fact("name", name, name, i[1], i[0], i[1]) for name, i in zip(["甲", "乙", "丙"], ids)]

        def run(items):
            return extract_typed(doc, spec, lambda p: {"indicator_id": "people", "status": "found", "facts": items}, token_counter=len)["indicator"]

        self.assertEqual(run(facts)["value"], "甲、乙、丙")
        self.assertEqual(run(facts[:-1])["status"], "needs_review")

    def test_count_binds_each_state_to_its_own_subject(self):
        doc, ids, _, _, header = make_source([("甲", "1", "无"), ("乙", "2", "冻结")])
        spec = {
            "id": "count",
            "name": "状态统计",
            "year": None,
            "period_kind": "none",
            "value_type": "text",
            "source_hints": ["实际控制人情况"],
            "execution": {"kind": "count", "grouped": True, "expected_count": 2, "status_values": ["冻结"], "fields": [{"key": "status", "label": "受限类型", "type": "text", "label_axis": "column"}]},
        }
        facts = [fact("status", status, name, i[3], header, i[1]) for name, status, i in zip(["甲", "乙"], ["无", "冻结"], ids)]

        def run(items):
            return extract_typed(doc, spec, lambda p: {"indicator_id": "count", "status": "found", "facts": items}, token_counter=len)["indicator"]

        self.assertEqual(run(facts)["value"], "1")
        wrong = copy.deepcopy(facts)
        wrong[1]["value"] = "无"
        wrong[1]["refs"]["value"] = [ids[0][3]]
        self.assertEqual(run(wrong)["status"], "needs_review")
        self.assertEqual(run(facts[:1])["status"], "needs_review")

    def test_parent_heading_does_not_make_holder_an_actual_controller(self):
        doc, ids, _, _, _ = make_source([("甲", "1", "无"), ("乙", "2", "无"), ("丙", "3", "无")])
        actual = doc["pages"][0]
        actual["page_index"] = 1
        holder = {
            "page_index": 0,
            "width": 500,
            "height": 800,
            "tables": [],
            "lines": [
                {"id": "holder-title", "text": "四、控股股东及实际控制人情况", "bbox": [10, 20, 350, 32], "row": None},
                {"id": "holder-label", "text": "名称", "bbox": [10, 50, 70, 62], "row": "h"},
                {"id": "holder-name", "text": "控股公司", "bbox": [100, 50, 180, 62], "row": "h"},
            ],
        }
        doc.update(page_count=2, pages=[holder, actual])
        metric = {
            "id": "people",
            "name": "实际控制人",
            "year": None,
            "period_kind": "none",
            "value_type": "text",
            "source_hints": ["实际控制人情况"],
            "execution": {
                "kind": "entity_set",
                "grouped": True,
                "entity_labels": ["姓名", "名称"],
                "identity_hints": ["实际控制人情况"],
                "fields": [{"key": "name", "label": "姓名", "aliases": ["名称"], "type": "text"}],
            },
        }
        facts = [fact("name", name, name, i[1].replace("L1_", "L2_"), i[0].replace("L1_", "L2_"), i[1].replace("L1_", "L2_")) for name, i in zip(["甲", "乙", "丙"], ids)]
        row = extract_typed(doc, metric, lambda p: {"indicator_id": "people", "status": "found", "facts": facts}, token_counter=len)["indicator"]
        self.assertEqual((row["status"], row["value"]), ("verified", "甲、乙、丙"))

    def test_repeated_asset_names_require_same_detail_row_and_total(self):
        doc, ids, unit, amount_header, type_header = make_source([("资金", "100", "抵押"), ("资金", "50", "冻结"), ("合计", "150", "")])
        spec = {
            "id": "risk",
            "name": "受限情况",
            "year": None,
            "period_kind": "none",
            "value_type": "text",
            "execution": {
                "kind": "risk_facts",
                "sum_field": "amount",
                "total_entity_labels": ["合计"],
                "subject_required": True,
                "fields": [
                    {"key": "amount", "label": "账面价值", "type": "decimal", "unit": "元", "label_axis": "column"},
                    {"key": "type", "label": "受限类型", "type": "text", "label_axis": "column"},
                ],
            },
        }
        facts = []
        for n, (name, value, status) in enumerate([("资金", "100", "抵押"), ("资金", "50", "冻结"), ("合计", "150", "")]):
            facts.append(fact("amount", value, name, ids[n][2], amount_header, ids[n][1], "元", unit, str(n)))
            if status:
                facts.append(fact("type", status, name, ids[n][3], type_header, ids[n][1], group=str(n)))

        def run(items):
            return extract_typed(doc, spec, lambda p: {"indicator_id": "risk", "status": "found", "facts": items}, token_counter=len)["indicator"]

        self.assertEqual(run(facts)["status"], "verified")
        swapped = copy.deepcopy(facts)
        swapped[1].update(value="冻结")
        swapped[1]["refs"]["value"] = [ids[1][3]]
        swapped[1]["refs"]["subject"] = [ids[1][1]]
        self.assertEqual(run(swapped)["status"], "needs_review")
        self.assertEqual(run(facts[2:])["status"], "needs_review")


if __name__ == "__main__":
    unittest.main()
