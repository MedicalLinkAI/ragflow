"""Dependency-free tests for report header aggregation, runnable with unittest."""

import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location("document_common_fields", ROOT / "rag/flow/extractor/document_common_fields.py")
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)


class ReportCommonFieldTests(unittest.TestCase):
    def test_cross_page_merge_does_not_erase_header(self):
        result = common.merge_page_common_fields(
            [
                {"dm_age": "58岁", "dm_gender": "F", "record_date": "2026-03-12"},
                {"dm_age": None, "dm_gender": None, "record_date": None},
            ]
        )
        self.assertEqual(result["dm_age"], 58)
        self.assertEqual(result["dm_gender"], "女")
        self.assertEqual(result["record_date"], "2026-03-12")

    def test_conflicts_and_invalid_values(self):
        result = common.merge_page_common_fields(
            [
                {"dm_age": 58, "dm_gender": "男", "record_date": "2026-03-12"},
                {"dm_age": 59, "dm_gender": "女", "record_date": "2026-03-13"},
            ]
        )
        self.assertIsNone(result["dm_age"])
        self.assertIsNone(result["dm_gender"])
        self.assertIsNone(result["record_date"])
        self.assertIsNone(common.merge_page_common_fields([{"dm_age": True}])["dm_age"])

    def test_header_evidence_excludes_item_rows_and_keeps_page(self):
        text = r"""[BBOX-0] 年龄：58岁 性别：女
报告日期：2026-03-12
\begin{tabular}{cc}
参考年龄 & 18岁以上
\end{tabular}"""
        result = common.table_header_text({2: text})
        self.assertIn("[第3页] 年龄：58岁", result)
        self.assertIn("报告日期：2026-03-12", result)
        self.assertNotIn("18岁以上", result)

    def test_other_extractors_add_fields_and_admission_keeps_existing_schema(self):
        import json

        dsl = json.loads((ROOT / "dsl_versions/pipeline_v7.2_medical_order.json").read_text(encoding="utf-8"))
        count = 0
        for component_id, component in dsl["components"].items():
            if component["obj"]["component_name"] == "Extractor":
                prompt = component["obj"]["params"]["sys_prompt"]
                if component_id == "Extractor:Admission":
                    self.assertNotIn("## 公共字段统一协议", prompt)
                    for field in ("dm_age", "dm_gender", "dm_admission_time", "dm_record_time"):
                        self.assertIn(field, prompt)
                    self.assertNotIn('"record_date"', prompt)
                    continue
                self.assertIn("## 公共字段统一协议", prompt)
                for field in ("dm_age", "dm_gender", "record_date"):
                    self.assertIn(field, prompt)
                count += 1
        self.assertEqual(count, 9)
        for node in dsl["graph"]["nodes"]:
            component = dsl["components"].get(node["id"], {})
            if component.get("obj", {}).get("component_name") == "Extractor":
                self.assertEqual(node["data"]["form"]["sys_prompt"], component["obj"]["params"]["sys_prompt"])


if __name__ == "__main__":
    unittest.main()
