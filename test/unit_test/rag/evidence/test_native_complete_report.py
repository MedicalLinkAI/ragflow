"""Exercise a synthetic, fully disclosed report independent of the issuer fixtures."""

import unittest

import pymupdf as pdf
from rag.evidence.native_report import extract_report


def full_disclosure_pdf():
    """Entirely synthetic. Does not use or modify an issuer's source report."""
    pages = [
        [
            "合成测试股份有限公司",
            "2023年年度报告",
            "公司代码:000000",
            "非真实企业·仅用于测试",
            "公司的中文名称",
            "合成测试股份有限公司",
            "公司的中文简称",
            "合成测试",
            "公司的法定代表人",
            "测试甲",
            "公司注册地址",
            "测试市样例路8号",
            "公司注册地址的历史变更情况",
            "公司统一社会信用代码为TESTONLY,注册资本1,000,000.00元",
            "公司所属行业为“测试行业”",
            "公司总股本由800,000股增加至1,000,000股。",
            "一致行动的说明",
            "甲控股公司系本公司控股股东;测试乙系本公司实际控制人。",
            "公司主体信用等级为AA+。",
            "测试所为本公司出具了标准无保留意见的审计报告",
            "同意继续聘任测试会计师事务所为2023年度财务报告审计机构",
        ],
        [
            "单位:元币种:人民币",
            "主要会计数据",
            "2023年",
            "2022年",
            "营业收入",
            "987,654.32",
            "120,000.00",
            "归属于上市公司股东的净利润",
            "123,456.78",
            "45,000.00",
            "经营活动产生的现金流量净额",
            "-99,000.00",
            "200.00",
            "总资产",
            "2,000,000.00",
            "1,900,000.00",
            "归属于上市公司股东的净资产",
            "1,250,000.00",
            "1,200,000.00",
            "主要财务指标",
            "2023年",
            "2022年",
            "加权平均净资产收益率(%)",
            "10.08",
            "3.75",
        ],
        [
            "合并资产负债表",
            "单位:元币种:人民币",
            "项目",
            "2023年12月31日",
            "2022年12月31日",
            "资产总计",
            "2,000,000.00",
            "1,900,000.00",
            "负债合计",
            "750,000.00",
            "700,000.00",
            "归属于母公司所有者权益合计",
            "1,250,000.00",
            "1,200,000.00",
            "母公司资产负债表",
            "合并利润表",
            "单位:元币种:人民币",
            "2023年度",
            "2022年度",
            "其中:营业收入",
            "七、12",
            "987,654.32",
            "120,000.00",
            "1.归属于母公司股东的净利润",
            "123,456.78",
            "45,000.00",
            "母公司利润表",
            "合并现金流量表",
            "单位:元币种:人民币",
            "2023年度",
            "2022年度",
            "经营活动产生的现金流量净额",
            "-99,000.00",
            "200.00",
            "母公司现金流量表",
        ],
        ["前十名股东持股情况", "股东名称", "本期增减", "期末持股数量", "比例", "限售数", "股份状态", "数量"],
        [
            "所有权或使用权受限资产",
            "√适用□不适用",
            "单位:元币种:人民币",
            "项目",
            "期末",
            "期初",
            "账面余额",
            "账面价值",
            "受限类型",
            "受限情况",
            "货币资金",
            "12,000.00",
            "12,000.00",
            "冻结",
            "诉讼",
            "合计",
            "12,000.00",
            "12,000.00",
            "其他说明",
            "账龄超过1年或逾期的重要其他应付款",
            "√适用□不适用",
            "单位:元币种:人民币",
            "项目",
            "期末余额",
            "未偿还或结转的原因",
            "账龄超过一年的其他应付款",
            "5,500.00",
            "尚在结算。",
            "合计",
            "5,500.00",
            "单位:万元币种:人民币",
            "公司对外担保情况",
            "担保总额(A+B)",
            "12.50",
            "担保总额占公司净资产的比例(%)",
            "10.00",
        ],
    ]
    for name, held, percent, status, amount in [
        ("甲控股公司", "400,000", "40.00", "质押", "125,000"),
        ("测试乙", "200,000", "20.00", "质押", "50,000"),
        *[(f"样例股东{j}", "20,000", "2.00", "司法冻结" if j == 1 else "无", "100" if j == 1 else "0") for j in range(8)],
    ]:
        pages[3].extend([name, "0", held, percent, "0", status, amount])
    with pdf.open() as doc:
        for lines in pages:
            page = doc.new_page(width=600, height=1000)
            for i, line in enumerate(lines):
                page.insert_text((40, 30 + i * 12), line, fontname="china-s", fontsize=9)
        return doc.tobytes()


class FullDisclosureTests(unittest.TestCase):
    def test_all_values_and_scope(self):
        source = full_disclosure_pdf()
        rows = {r["id"]: r for r in extract_report(source)["indicators"]}
        self.assertEqual(len(rows), 26)
        self.assertTrue(all(r["status"] == "verified" and r["value"] not in (None, "") for r in rows.values()))
        self.assertEqual(rows["controlling_shareholder"]["value"], "甲控股公司")
        self.assertEqual(rows["controlling_shareholder_pledge_ratio"]["value"], "31.25")
        self.assertEqual(rows["actual_controller_pledge_ratio"]["value"], "25.00")
        self.assertEqual(rows["operating_cash_flow"]["value"], "-99000.00")
        self.assertEqual(rows["asset_liability_ratio"]["value"], "37.50")
        self.assertEqual(rows["shareholder_frozen_count"]["value"], "1")
        self.assertEqual(rows["credit_rating"]["value"], "AA+")
        for item in extract_report(source, priority=True)["indicators"]:
            self.assertEqual(item, rows[item["id"]])
            self.assertEqual(item["subject"], rows["company_name"]["value"])
