"""Native report tests run offline with the repository's source PDFs."""

from pathlib import Path
import unittest

import pymupdf

from rag.evidence.native_report import PRIORITY, Report, extract_report, review_sources


class NativeReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = (Path(__file__).resolve().parents[4] / "五矿新能源材料(湖南)股份有限公司.pdf").read_bytes()
        data = extract_report(cls.binary)
        cls.rows = {r["id"]: r for r in data["indicators"]}

    def test_priority_matches_full(self):
        rows = extract_report(self.binary, priority=True)["indicators"]
        self.assertEqual({row["id"] for row in rows}, set(PRIORITY))
        for row in rows:
            self.assertEqual(row, self.rows[row["id"]])
        self.assertEqual(self.rows["net_profit"]["value"], "-507581408.45")
        self.assertEqual(self.rows["operating_revenue"]["value"], "5539103933.79")
        self.assertEqual(self.rows["operating_cash_flow"]["value"], "262466622.87")
        self.assertEqual(self.rows["net_assets"]["value"], "7042583763.45")

    def test_no_inferred_zeros_or_merged_identities(self):
        self.assertEqual(len(self.rows), 26)
        self.assertEqual(self.rows["actual_controller_pledge_ratio"]["status"], "needs_review")
        self.assertIsNone(self.rows["actual_controller_pledge_ratio"]["value"])
        self.assertEqual(self.rows["controlling_shareholder_pledge_ratio"]["value"], "0.00")
        self.assertEqual(self.rows["shareholder_frozen_count"]["value"], "0")
        self.assertEqual(len(self.rows["shareholder_frozen_count"]["evidence"]["regions"]), 10)
        for key in ("external_guarantee", "other_payables_aging"):
            self.assertEqual(self.rows[key]["status"], "not_applicable")
            self.assertIsNone(self.rows[key]["value"])
        self.assertEqual(self.rows["credit_rating"]["value"], "AA")
        self.assertIn("48,567,647.41", self.rows["restricted_assets"]["value"])

    def test_inputs_point_to_original_amounts(self):
        with pymupdf.open(stream=self.binary, filetype="pdf") as doc:
            for key in ("asset_liability_ratio", "controlling_shareholder_pledge_ratio"):
                for item in self.rows[key]["calculation"]["inputs"]:
                    region = item["evidence"]["regions"][0]
                    actual = doc[region["page"] - 1].get_textbox(pymupdf.Rect(region["bbox"]))
                    self.assertIn(item["value"], actual.replace(",", "").replace(" ", ""))

    def test_conflict_abstains(self):
        with pymupdf.open(stream=self.binary, filetype="pdf") as doc:
            report = Report(doc)
            self.assertTrue(report.identify())
            for p in range(1, len(doc) + 1):
                report.read(p)
            report.pages[7] = report.pages[7].replace("5,539,103,933.79", "5,539,103,933.78")
            # A mutated text projection cannot pass the source geometry check.
            with self.assertRaisesRegex(ValueError, "source_text_mismatch"):
                report.financial()

    def test_page_scoped_literal_search(self):
        self.assertEqual(review_sources(self.binary, ".*", 108), [])
        matches = review_sources(self.binary, "主体信用等级", 108)
        self.assertTrue(matches)
        self.assertEqual(matches[0]["evidence"]["regions"][0]["page"], 108)
        with self.assertRaises(ValueError):
            review_sources(self.binary, "test", 0)

    def test_scan_fallback(self):
        with pymupdf.open() as doc:
            doc.new_page()
            self.assertIsNone(extract_report(doc.tobytes()))
