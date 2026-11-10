"""Boundaries found in real annual-report QA; no original golden edits."""

import unittest

from test_typed_extraction import response, source, spec
from rag.evidence.typed import extract_typed


def text_case(value, label="名称", axis="row", aliases=()):
    document = source()
    document["pages"][0]["lines"][6]["text"] = label
    document["pages"][0]["lines"][7]["text"] = value
    target = {
        "id": "identity",
        "name": label,
        "scope": "report",
        "period_kind": "none",
        "year": None,
        "execution": {"kind": "scalar", "fields": [{"key": "value", "label": label, "aliases": list(aliases), "type": "text", "label_axis": axis}]},
    }
    fact = {"key": "value", "value": value, "scope": "report", "entity": value, "refs": {"value": ["L1_7"], "label": ["L1_6"], "subject": []}}
    reply = {"indicator_id": "identity", "status": "found", "facts": [fact]}
    return document, target, reply


class QaRegressionTests(unittest.TestCase):
    def test_entity_name_can_cite_itself_without_a_duplicate_subject_reference(self):
        doc, target, reply = text_case("示例集团有限公司")
        row = extract_typed(doc, target, lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual(("verified", "示例集团有限公司"), (row["status"], row["value"]))
        self.assertEqual(row["facts"][0]["source_refs"]["subject"], ["L1_7"])

    def test_self_reference_does_not_prove_another_entity(self):
        doc, target, reply = text_case("示例集团有限公司")
        reply["facts"][0]["entity"] = "另一个企业"
        row = extract_typed(doc, target, lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual(("needs_review", "subject_not_supported"), (row["status"], row["reason"]))

    def test_context_label_is_proved_by_the_same_original_sentence(self):
        doc, target, reply = text_case("本公司出具了标准无保留意见的审计报告", "意见类型", "context", ["审计报告"])
        reply["facts"][0].update(value="标准无保留意见", entity="本公司")
        reply["facts"][0]["refs"].update(label=[], subject=["L1_7"])
        row = extract_typed(doc, target, lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual(("verified", "标准无保留意见"), (row["status"], row["value"]))

    def test_missing_label_cannot_be_invented_from_an_unrelated_sentence(self):
        doc, target, reply = text_case("本公司声明标准无保留意见", "意见类型", "context", ["审计报告"])
        reply["facts"][0].update(value="标准无保留意见", entity="本公司")
        reply["facts"][0]["refs"].update(label=[], subject=["L1_7"])
        row = extract_typed(doc, target, lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual(("needs_review", "fact_label_not_supported"), (row["status"], row["reason"]))

    def test_primary_accounting_context_resolves_an_unspecified_scope(self):
        doc = source()
        doc["pages"][0]["lines"][1]["text"] = "主要会计数据"
        doc["pages"][0]["tables"][0].update(title="主要会计数据", scope="report")
        row = extract_typed(doc, spec(), lambda p: response(), token_counter=len)["indicator"]
        self.assertEqual(("verified", "60.00"), (row["status"], row["value"]))

    def test_primary_context_never_overrides_an_explicit_parent_scope(self):
        doc = source()
        doc["pages"][0]["lines"][1]["text"] = "主要会计数据"
        doc["pages"][0]["tables"][0].update(title="母公司资产负债表", scope="parent")
        row = extract_typed(doc, spec(), lambda p: response(), token_counter=len)["indicator"]
        self.assertEqual("needs_review", row["status"])

    def test_primary_table_can_be_resolved_by_rule_without_a_model(self):
        doc = source()
        doc["pages"][0]["lines"][1]["text"] = "主要会计数据"
        doc["pages"][0]["tables"][0].update(title="主要会计数据", scope="report")
        target = {
            "id": "assets",
            "name": "资产总计",
            "scope": "consolidated",
            "year": "report",
            "period_kind": "instant",
            "value_type": "decimal",
            "unit": "元",
            "execution": {"kind": "scalar", "prefer_rule": True, "fields": [{"key": "value", "label": "资产总计", "type": "decimal", "unit": "元"}]},
        }

        def no_model(packet):
            raise AssertionError("An exact trusted primary-table fact must not call a model")

        row = extract_typed(doc, target, no_model, token_counter=len)["indicator"]
        self.assertEqual(("verified", "100.00", "rule"), (row["status"], row["value"], row["method"]))

    def test_an_unrelated_primary_heading_does_not_resolve_a_table(self):
        doc = source()
        doc["pages"][0]["lines"][1]["text"] = "主要会计数据"
        doc["pages"][0]["tables"][0].update(title="其他财务数据", scope="report", context_line_ids=["p0:l2"])
        row = extract_typed(doc, spec(), lambda p: response(), token_counter=len)["indicator"]
        self.assertEqual(("needs_review", "source_table_dimensions_mismatch"), (row["status"], row["reason"]))

    def test_a_wrapped_comparison_header_cannot_be_an_amount_column(self):
        doc = source()
        doc["pages"][0]["lines"][1]["text"] = "主要会计数据"
        doc["pages"][0]["lines"][5]["text"] = "本期末比上"
        doc["pages"][0]["tables"][0].update(title="主要会计数据", scope="report")
        target = {
            "id": "assets",
            "name": "资产总计",
            "scope": "consolidated",
            "year": "report",
            "period_kind": "instant",
            "value_type": "decimal",
            "unit": "元",
            "execution": {"kind": "scalar", "prefer_rule": True, "fields": [{"key": "value", "label": "资产总计", "type": "decimal", "unit": "元"}]},
        }
        row = extract_typed(doc, target, lambda p: self.fail("Exact amount must use its own column"), token_counter=len)["indicator"]
        self.assertEqual(("verified", "100.00"), (row["status"], row["value"]))

    def test_inline_number_binds_to_its_own_label_before_the_number(self):
        doc, target, reply = text_case("注册资本17元，股份总数23股", "股份总数", "context")
        target["execution"]["fields"][0].update(type="decimal", unit="股")
        reply["facts"][0].update(value="23", entity="", unit="股")
        reply["facts"][0]["refs"].update(label=["L1_7"], unit=["L1_7"])
        row = extract_typed(doc, target, lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual(("verified", "23"), (row["status"], row["value"]))

    def test_another_number_in_the_same_sentence_is_not_the_target(self):
        doc, target, reply = text_case("注册资本17元，股份总数23股", "股份总数", "context")
        target["execution"]["fields"][0].update(type="decimal", unit="股")
        reply["facts"][0].update(value="17", entity="", unit="股")
        reply["facts"][0]["refs"].update(label=["L1_7"], unit=["L1_7"])
        row = extract_typed(doc, target, lambda p: reply, token_counter=len)["indicator"]
        self.assertEqual("needs_review", row["status"])


if __name__ == "__main__":
    unittest.main()
