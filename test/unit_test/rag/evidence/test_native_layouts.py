"""Issuer-independent table and scope regressions. All pages are synthetic."""

import unittest
import pymupdf as pdf

from rag.evidence.native_report import extract_report
from rag.evidence.facts import _statements


def source(rows, period="2032年度", unit="单位:人民币元", summary=()):
    with pdf.open() as d:
        for lines in [
            ["虚构测试股份有限公司", "2032年年度财务报告", *summary],
            ["3、合并利润表", "编制单位:虚构测试股份有限公司", unit, "项目", period, "2031年度", *rows],
        ]:
            page = d.new_page()
            for n, line in enumerate(lines):
                page.insert_text((36, 30 + n * 20), line, fontname="china-s", fontsize=9)
        return d.tobytes()


class LayoutTests(unittest.TestCase):
    def test_only_independently_confirmed_cells_are_published(self):
        data = source(["其中:营业收入", "451,120", "321,456", "1、归属于母公司股东的净利润(净", "亏损以“-”号填列)", "-22,330.00", "56,000.00"])
        rows = {r["id"]: r for r in extract_report(data, priority=True)["indicators"]}
        self.assertEqual(set(rows), {"operating_revenue", "net_profit"})
        self.assertEqual(rows["operating_revenue"]["value"], "451120")
        self.assertEqual(rows["net_profit"]["value"], "-22330.00")

    def test_parent_stops_consolidated_table(self):
        for heading in ("公司利润表", "母公司利润表"):
            with self.subTest(heading=heading):
                data = source(["其中:营业收入", "341,180.12", "201,300.00", heading, "1.归属于母公司股东的净利润", "4,555.53", "6,007.93"])
                rows = extract_report(data, priority=True)["indicators"]
                self.assertEqual([r["id"] for r in rows], ["operating_revenue"])
        self.assertEqual(_statements({"lines": [{"text": "公司现金流量表"}]})[0]["text"], "公司现金流量表")

    def test_no_assumption_about_units_or_period(self):
        rows = ["其中:营业收入", "471,180.12", "201,300.00"]
        for kw in (dict(unit="单位:万元"), dict(period="2030年度"), dict(unit="单位:元币种:美元")):
            self.assertIsNone(extract_report(source(rows, **kw), priority=True))

    def test_disagreement_is_not_a_value(self):
        data = source(["其中:营业收入", "12,345.67", "2,000.00"], summary=["单位:元币种:人民币", "主要会计数据", "2032年", "2031年", "营业收入", "12,345.68", "2,000.00"])
        row = extract_report(data, priority=True)["indicators"][0]
        self.assertEqual(row["status"], "needs_review")
        self.assertIsNone(row["value"])
        self.assertEqual(len(row["evidence"]["regions"]), 2)

    def test_standalone_company_cash_flow_is_never_consolidated(self):
        data = source(["其中:营业收入", "2,458.62", "200.99", "公司现金流量表", "单位:元", "2032年度", "2031年度", "经营活动产生的现金流量净额", "3,421.39", "534.11"])
        rows = extract_report(data, priority=True)["indicators"]
        self.assertNotIn("operating_cash_flow", [r["id"] for r in rows])
