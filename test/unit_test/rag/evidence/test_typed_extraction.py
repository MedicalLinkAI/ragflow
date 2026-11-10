"""New v2 protections; no network, OCR, DB or existing golden baselines."""

import copy
import unittest

from rag.evidence.v2_contract import PROFILE, validate_request
from rag.evidence.typed import extract_typed


def source():
    lines = [
        ("2024年年度报告", [10, 5, 180, 15], None),
        ("合并资产负债表", [10, 20, 150, 30], None),
        ("单位：元 币种：人民币", [10, 35, 160, 45], None),
        ("项目", [10, 50, 50, 60], "header"),
        ("2024年末", [150, 50, 220, 60], "header"),
        ("2023年末", [250, 50, 320, 60], "header"),
        ("资产总计", [10, 80, 100, 90], "a"),
        ("100.00", [150, 80, 220, 90], "a"),
        ("80.00", [250, 80, 320, 90], "a"),
        ("负债合计", [10, 100, 100, 110], "b"),
        ("60.00", [150, 100, 220, 110], "b"),
        ("30.00", [250, 100, 320, 110], "b"),
    ]
    return {
        "parse_version": "a" * 64,
        "document_hash": "b" * 64,
        "page_count": 1,
        "pages": [
            {
                "page_index": 0,
                "width": 400,
                "height": 600,
                "tables": [
                    {
                        "id": "p0:t0",
                        "bbox": [5, 46, 350, 120],
                        "title": "合并资产负债表",
                        "scope": "consolidated",
                        "unit": "元",
                        "currency": "CNY",
                        "line_ids": [f"p0:l{i}" for i in range(3, 12)],
                        "context_line_ids": ["p0:l1", "p0:l2"],
                    }
                ],
                "lines": [{"id": f"p0:l{i}", "text": text, "bbox": box, "row": row, "is_header": i in (3, 4, 5)} for i, (text, box, row) in enumerate(lines)],
            }
        ],
    }


def spec():
    return {
        "id": "test_ratio",
        "name": "负债占比",
        "description": "负债除以资产",
        "year": "report",
        "scope": "consolidated",
        "unit": "%",
        "decimals": 2,
        "source_hints": ["合并资产负债表"],
        "execution": {
            "kind": "calculation_inputs",
            "expression": "liabilities/assets*100",
            "fields": [{"key": "assets", "label": "资产总计", "type": "decimal", "unit": "元"}, {"key": "liabilities", "label": "负债合计", "type": "decimal", "unit": "元"}],
        },
    }


def response():
    def fact(key, value, value_line, label_line):
        return {
            "key": key,
            "value": value,
            "unit": "元",
            "year": 2024,
            "scope": "consolidated",
            "refs": {"value": [value_line], "label": [label_line], "period": ["L1_4"], "unit": ["L1_2"], "scope": ["L1_1"]},
        }

    return {"indicator_id": "test_ratio", "status": "found", "facts": [fact("assets", "100.00", "L1_7", "L1_6"), fact("liabilities", "60.00", "L1_10", "L1_9")]}


class TypedExtractionTests(unittest.TestCase):
    def test_single_target_and_only_minimax(self):
        body = {"version": 2, "parse_version": "a" * 64, "metrics": [spec()], "execution_profile": PROFILE, "attempt_id": "b" * 32}
        validate_request(body)
        for change in [{"metrics": [spec(), spec()]}, {"execution_profile": {**PROFILE, "model": "another-model"}}]:
            with self.assertRaises(ValueError):
                validate_request({**body, **change})
        for field, value in [("attempt_id", 123), ("parse_version", None)]:
            with self.assertRaises(ValueError):
                validate_request({**body, field: value})

    def test_decimal_calculation_and_each_input_evidence(self):
        result = extract_typed(source(), spec(), lambda packet: response(), token_counter=lambda text: len(text))
        row = result["indicator"]
        self.assertEqual(("verified", "60.00", "calculated"), (row["status"], row["value"], row["origin"]))
        self.assertEqual(len(row["calculation"]["inputs"]), 2)
        self.assertEqual(row["calculation"]["inputs"][1]["evidence"]["regions"][0]["bbox"], [150.0, 100.0, 220.0, 110.0])

    def test_previous_year_cell_cannot_use_current_header(self):
        reply = response()
        reply["facts"][0].update(value="80.00")
        reply["facts"][0]["refs"]["value"] = ["L1_8"]
        row = extract_typed(source(), spec(), lambda packet: reply, token_counter=lambda text: len(text))["indicator"]
        self.assertEqual(row["status"], "needs_review")

    def test_existing_but_unrelated_label_is_not_support(self):
        reply = response()
        reply["facts"][1]["refs"]["label"] = ["L1_6"]
        row = extract_typed(source(), spec(), lambda packet: reply, token_counter=lambda text: len(text))["indicator"]
        self.assertEqual(row["status"], "needs_review")

    def test_a_qualified_row_cannot_match_a_shorter_target_label(self):
        document = source()
        document["pages"][0]["lines"][6]["text"] = "扣除非经常性损益后的资产总计"
        row = extract_typed(document, spec(), lambda p: response(), token_counter=len)["indicator"]
        self.assertEqual(row["status"], "needs_review")

    def test_unknown_source_id_never_published(self):
        reply = response()
        reply["facts"][0]["refs"]["value"] = ["outside-document"]
        row = extract_typed(source(), spec(), lambda packet: reply, token_counter=lambda text: len(text))["indicator"]
        self.assertEqual(row["status"], "needs_review")

    def test_missing_is_not_zero_and_model_cannot_verify(self):
        for reply in [{"indicator_id": "test_ratio", "status": "not_in_evidence", "facts": []}, {"indicator_id": "test_ratio", "status": "verified", "facts": []}]:
            if reply["status"] == "verified":
                with self.assertRaises(ValueError):
                    extract_typed(source(), spec(), lambda packet: reply, token_counter=lambda text: len(text))
            else:
                row = extract_typed(source(), spec(), lambda packet: reply, token_counter=lambda text: len(text))["indicator"]
                self.assertEqual((row["status"], row["value"]), ("not_found", None))

    def test_zero_denominator_and_nonfinite_value(self):
        for value in ("0", "NaN"):
            reply = response()
            reply["facts"][0]["value"] = value
            row = extract_typed(source(), spec(), lambda packet: reply, token_counter=lambda text: len(text))["indicator"]
            self.assertEqual(row["status"], "needs_review")

    def test_input_document_not_mutated(self):
        document = source()
        before = copy.deepcopy(document)
        extract_typed(document, spec(), lambda packet: response(), token_counter=lambda text: len(text))
        self.assertEqual(before, document)

    def test_a_substring_of_an_amount_is_not_a_source_value(self):
        reply = response()
        reply["facts"][0]["value"] = "1"
        row = extract_typed(source(), spec(), lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual(row["status"], "needs_review")

    def test_multiple_periods_are_selected_by_year_not_position(self):
        reply = response()
        previous = copy.deepcopy(reply["facts"][0])
        previous.update(value="80.00", year=2023)
        previous["refs"]["value"] = ["L1_8"]
        previous["refs"]["period"] = ["L1_5"]
        reply["facts"].insert(0, previous)
        row = extract_typed(source(), spec(), lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual((row["status"], row["value"]), ("verified", "60.00"))

    def test_unrelated_consolidated_heading_cannot_override_parent_table(self):
        document = source()
        page = document["pages"][0]
        page["lines"][1]["text"] = "母公司资产负债表"
        page["tables"][0].update(title="母公司资产负债表", scope="parent")
        page["lines"].append({"id": "p0:l12", "text": "合并资产负债表", "bbox": [10, 140, 150, 152], "row": None})
        reply = response()
        for fact in reply["facts"]:
            fact["refs"]["scope"] = ["L1_12"]
        row = extract_typed(document, spec(), lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual(row["status"], "needs_review")

    def test_document_subject_need_not_be_on_the_value_row(self):
        document = source()
        document["pages"][0]["lines"].append({"id": "p0:l12", "text": "测试股份有限公司", "bbox": [200, 5, 350, 15], "row": None})
        reply = response()
        for fact in reply["facts"]:
            fact["entity"] = "测试股份有限公司"
            fact["refs"]["subject"] = ["L1_12"]
        row = extract_typed(document, spec(), lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual((row["status"], row["value"]), ("verified", "60.00"))

    def test_yuan_cannot_be_taken_as_a_substring_of_ten_thousand_yuan(self):
        document = source()
        document["pages"][0]["lines"][2]["text"] = "单位：万元 币种：人民币"
        document["pages"][0]["tables"][0]["unit"] = "万元"
        row = extract_typed(document, spec(), lambda p: response(), token_counter=len)["indicator"]
        self.assertEqual(row["status"], "needs_review")

    def test_unconfigured_semantic_label_retains_candidate_but_never_verifies(self):
        metric = {
            "id": "custom",
            "name": "别名指标",
            "year": None,
            "period_kind": "none",
            "value_type": "text",
            "execution": {
                "kind": "scalar",
                "allow_semantic_label": True,
                "review_reason": "待确认指标口径",
                "fields": [{"key": "value", "label": "别名指标", "type": "text", "label_axis": "context"}],
            },
        }
        reply = {
            "indicator_id": "custom",
            "status": "found",
            "facts": [{"key": "value", "value": "100.00", "scope": "report", "year": None, "unit": None, "refs": {"value": ["L1_7"], "label": ["L1_6"]}}],
        }
        row = extract_typed(source(), metric, lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual((row["status"], row["value"]), ("needs_review", "100.00"))
        self.assertEqual(row["reason"], "semantic_label_unconfirmed")
        self.assertEqual(row["evidence"]["level"], "line")


if __name__ == "__main__":
    unittest.main()
