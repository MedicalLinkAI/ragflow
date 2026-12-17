"""Synthetic disclosures: no issuer, page number or known amount is a selector."""

import unittest
from unittest.mock import patch

import pymupdf as pdf

from rag.evidence.native_report import Report, extract_report
from rag.evidence.native_tables import Cell, shareholder_rows, restricted_assets, closing_shares


def interim(*pages):
    with pdf.open() as d:
        for lines in [["虚构实验股份有限公司", "2034年半年度报告", "公司的中文名称虚构实验股份有限公司公司的中文简称实验"], *pages]:
            p = d.new_page()
            for n, line in enumerate(lines):
                p.insert_text((32, 28 + n * 18), line, fontname="china-s", fontsize=8)
        return {r["id"]: r for r in extract_report(d.tobytes())["indicators"]}


def cell(text, x):
    return Cell(1, text, (x, 0, x + 10, 10))


class InterimTests(unittest.TestCase):
    def test_issuer_names_and_combined_balance_wording(self):
        rows = interim(
            [
                "本企业的母公司情况母公司名称注册地业务性质注册资本母公司对本企业的持股比例(%)母公司对本企业的表决权比例(%)虚构投资有限公司",
                "本企业最终控制方是某市国有资产监督管理委员会。",
                "公司基本情况虚构实验股份有限公司公司所处行业为设备行业。",
                "重大担保单位:万元公司对子公司的担保情况",
                "报告期末全部担保余额合计(A4+B4+C4)123.45全部担保余额(即A4+B4+C4)占公司净资产的比例15.62%",
                "本期末不存在账龄超过1年的重要其他应付款。",
            ]
        )
        self.assertEqual(rows["controlling_shareholder"]["value"], "虚构投资有限公司")
        self.assertEqual(rows["actual_controller"]["value"], "某市国有资产监督管理委员会")
        self.assertEqual(rows["industry_classification"]["value"], "设备行业")
        self.assertIn("123.45 万元", rows["external_guarantee"]["value"])
        self.assertIn("期末不存在账龄", rows["other_payables_aging"]["value"])

    def test_closing_quantity_with_wrapped_label(self):
        doc = Report([None])
        doc.pages[1] = "单位:股本次变动前本次变动后"
        doc.put = lambda key, value, *args, **kw: doc.results.update({key: value})
        table = [
            [Cell(1, "本次变动后", (30, 0, 50, 10))],
            [cell("三、股份总", 0), cell("450", 10), cell("100%", 20), cell("460", 30), cell("100%", 40)],
            [cell("数", 0)],
        ]
        with patch("rag.evidence.native_tables.grid", return_value=[table]):
            closing_shares(doc)
        self.assertEqual(doc.results["total_share_capital"], "460")

    def test_explicit_units_and_note_scoped_identity(self):
        rows = interim(
            [
                "公司的基本情况虚构实验股份有限公司注册地和总部办公地址均为某市某路乙号。",
                "截至2034年6月30日,本公司累计发行股本总数54.1万股,公司注册资本为54.1万元。",
                "公司所属行业:设备制造行业。本公司无实际控制人。",
                "本集团期末无账龄超过1年或逾期的重要其他应付款。",
                "报告期末实际担保余额合计(A4+B4+C4)人民币2.05亿元实际担保总额(即A4+B4+C4)占公司净资产的比例20.50%",
            ]
        )
        self.assertIn("2.05 亿元", rows["external_guarantee"]["value"])
        self.assertEqual(rows["registered_address"]["value"], "某市某路乙号")
        self.assertEqual(rows["registered_capital"]["value"], "54.1万元")
        self.assertEqual(rows["industry_classification"]["value"], "设备制造行业")
        self.assertEqual(rows["actual_controller_pledge_ratio"]["status"], "not_applicable")
        self.assertIn("无账龄", rows["other_payables_aging"]["value"])
        earlier = interim(["截至2033年6月30日,本公司累计发行股本总数45万股,公司注册资本为45万元。", "子公司注册地和总部办公地址均为某市某路甲号。"])
        self.assertFalse(earlier.get("registered_address", {}).get("value"))
        self.assertFalse(earlier["registered_capital"].get("value"))

    def test_statement_unit_required_for_note_table(self):
        doc = Report([None])
        doc.put = lambda key, value, *args, **kw: doc.results.update({key: value})
        title = "所有权或使用权受到限制的资产项目期末账面余额账面价值受限类型受限情况"
        for label in ("受限情况", "受限"):
            doc.results.clear()
            table = [[cell("账面余额", 10), cell("账面价值", 20), cell("受限类型", 30), cell(label, 40)], [cell("合计", 0), cell("650.00", 10), cell("321.00", 20)]]
            with patch("rag.evidence.native_tables.grid", return_value=[table]):
                doc.pages[1] = title
                restricted_assets(doc)
                self.assertNotIn("restricted_assets", doc.results)
                doc.pages[1] = "本财务报表附注除特别注明外,均以人民币元列示" + title
                restricted_assets(doc)
                self.assertIn("321.00 元", doc.results["restricted_assets"])

    def test_interim_registration_and_independent_shares(self):
        rows = interim(["截至2034年6月30日,本公司股本总额为345.91万,注册资本为361.80万元人民币。", "统一社会信用代码:911222333444555666,法定代表人:林某,注册地址:某省某市某路十二号。"])
        self.assertEqual(rows["registered_address"]["value"], "某省某市某路十二号")
        self.assertEqual(rows["registered_capital"]["value"], "361.80万元")
        self.assertNotIn("total_share_capital", rows)

    def test_control_group_needs_all_members(self):
        rows = interim(["本企业最终控制方是王甲、王乙及王丙兄弟三人。"])
        self.assertEqual(rows["actual_controller"]["value"], "王甲、王乙、王丙")
        self.assertEqual(len(rows["actual_controller"]["evidence"]["regions"]), 3)
        self.assertNotIn("actual_controller_pledge_ratio", rows)

    def test_aged_payables_needs_reconciled_total(self):
        from rag.evidence.native_tables import aged_payables

        for total, ok in (("9.00", True), ("19.00", False)):
            doc = Report([None])
            doc.pages[1] = "账龄超过1年或逾期的重要其他应付款单位:元项目期末余额未偿还或结转的原因" + "租赁押金9.00合同未到期合计" + total
            doc.put = lambda key, value, *args, **kw: doc.results.update({key: value})
            table = [[cell("项目", 0), cell("期末余额", 10), cell("未偿还或结转的原因", 20)], [cell("租赁押金", 0), cell("9.00", 10), cell("合同未到期", 20)], [cell("合计", 0), cell(total, 10)]]
            unrelated = [table[0], [cell("应付材料款", 0), cell("83.00", 10), cell("尚未结算", 20)], [cell("合计", 0), cell("83.00", 10)]]
            with patch("rag.evidence.native_tables.grid", return_value=[unrelated, table]):
                aged_payables(doc)
            self.assertEqual(bool(doc.results["other_payables_aging"]), ok)
            if ok:
                self.assertIn("租赁押金", doc.results["other_payables_aging"])

    def test_scoped_relative_columns_and_alias(self):
        for period, cols, ok in [
            ("2034年6月30日止半年度", "本期发生额上年同期发生额", True),
            ("2034年半年度", "上年同期发生额本期发生额", False),
            ("2033年6月30日止半年度", "本期发生额上年同期发生额", False),
            ("", "本期发生额上年同期发生额", False),
        ]:
            rows = interim([period, "合并利润表", "单位:人民币元", "项目", "附注", cols, "归属于母公司所有者的净利润", "(二)8", "-321.42", "20.50", "母公司利润表", "营业收入", "999.00"])
            self.assertEqual(rows.get("net_profit", {}).get("value"), "-321.42" if ok else None)
            self.assertNotIn("operating_revenue", rows)

    def test_zero_padded_date_and_eligible_summary(self):
        rows = interim(
            ["主要会计数据和财务指标", "本报告期", "上年同期", "营业收入(元)", "123.47", "99.11"],
            ["合并资产负债表", "单位:元", "项目", "2034年06月30日", "2033年12月31日", "资产总计", "400.00", "500.00"],
            ["合并资产负债表-续", "负债合计", "175.00", "90.00"],
        )
        self.assertEqual(rows["asset_liability_ratio"]["value"], "43.75")
        self.assertEqual([x["page"] for x in rows["asset_liability_ratio"]["calculation"]["inputs"]], [4, 3])
        self.assertEqual(rows["operating_revenue"]["value"], "123.47")
        self.assertEqual(rows["operating_revenue"]["evidence"]["text"], "123.47")

    def test_uncertain_summary_does_not_promote_a_candidate(self):
        for extra in ("单位:万元", "币种:美元", "调整前调整后"):
            rows = interim(["主要会计数据和财务指标", "本报告期上年同期", extra, "营业收入(元)", "111.00", "54.00"])
            self.assertIsNone(rows["operating_revenue"]["value"])
            self.assertEqual(rows["operating_revenue"]["status"], "needs_review")

    def test_summary_needs_both_period_cells(self):
        rows = interim(["主要会计数据和财务指标", "本报告期上年同期", "营业收入(元)", "123.47", "12.55%"])
        self.assertIsNone(rows["operating_revenue"]["value"])
        self.assertEqual(rows["operating_revenue"]["status"], "needs_review")

    def test_definitions_and_review_anchors(self):
        rows = interim(
            [
                "甲指测试控股有限公司,是本公司的控股股东",
                "乙指实验集团有限公司,系公司的实际控制人",
                "公司注册地址,公司办公地址是否变化□适用√不适用公司注册地址,公司办公地址无变化",
                "公司半年度财务报告未经审计",
                "营业收入构成分行业实验器材482.00100.00%",
            ]
        )
        self.assertEqual(rows["controlling_shareholder"]["value"], "测试控股有限公司")
        self.assertEqual(rows["actual_controller"]["value"], "实验集团有限公司")
        self.assertEqual(rows["audit_opinion"]["status"], "not_applicable")
        self.assertEqual(rows["auditor_change"]["status"], "not_found")
        self.assertIsNone(rows["registered_address"]["value"])
        self.assertEqual(rows["registered_address"]["page"], 2)
        self.assertEqual(rows["industry_classification"]["value"], "实验器材")

    def test_guarantee_balance_and_related_party_zero(self):
        header = ["重大担保单位:亿元公司对子公司的担保情况"]
        total = ["报告期末实际担保余额合计(A4+B4+C4)200.00实际担保总额(即A4+B4+C4)占公司净资产的比例12.78%", "其中:为股东、实际控制人及其关联方提供担保的余额(D)0直接或间接"]
        r = interim(header, total)["external_guarantee"]
        self.assertIn("200.00 亿元", r["value"])
        self.assertIn("担保 0 亿元", r["value"])
        self.assertEqual(r["evidence"]["header_regions"][0]["page"], 2)
        self.assertNotIn("external_guarantee", interim(total, header))

    def test_explicit_quantity_required_for_dash_or_blank(self):
        heading = cell("期末持股数量质押", 10)
        for state, qty, valid in [("-", "0", True), ("", "0", True), ("-", "-", False), ("-", "", False), ("-", "45", False)]:
            data = [cell("测试甲", 0), cell("23.50%", 10), cell("247", 20), cell("247", 30)]
            if state:
                data.append(cell(state, 40))
            if qty:
                data.append(cell(qty, 50))
            with patch("rag.evidence.native_tables.grid", return_value=[[[heading], [cell("股份状态", 40), cell("数量", 50)], data]]):
                rows = shareholder_rows(Report([None]), heading)
            self.assertEqual(len(rows), int(valid))
            if rows:
                self.assertEqual(Report.pledge_amount(rows[0]["state"], rows[0]["qty"], rows[0]["held"]).text, "0")

    def test_explicit_address_and_foreign_name(self):
        rows = interim(
            ["公司注册地址,公司办公地址是否发生变化□适用√不适用", "公司的法定代表人Jane Smith二、联系人"],
            ["公司注册地址为甲省乙市,现总部办公地址为丙市。公司母公司为HOLDING LTD.,本企业最终控制方是TOP S.A.。"],
        )
        self.assertEqual(rows["registered_address"]["value"], "甲省乙市")
        self.assertEqual(rows["legal_representative"]["value"], "Jane Smith")
        self.assertEqual(rows["actual_controller"]["value"], "TOP S.A.")
        self.assertEqual(rows["controlling_shareholder"]["value"], "HOLDING LTD.")

    def test_exact_shares_override_rounded_notes(self):
        doc = Report([None])
        doc.pages[1] = "单位:股本次变动前本次变动后"
        doc.results["total_share_capital"] = {"value": "145300", "raw_value": "14.53"}
        doc.put = lambda key, value, *args, **kw: doc.results.update({key: value})
        rows = [[Cell(1, "本次变动后", (30, 0, 50, 10))], [cell("股份总数", 0), cell("145,287.00", 30), cell("100.00", 40)]]
        with patch("rag.evidence.native_tables.grid", return_value=[rows]):
            closing_shares(doc)
        self.assertEqual(doc.results["total_share_capital"], "145287")

    def test_detached_total_and_unrelated_table(self):
        for label in (True, False):
            doc = Report([None])
            doc.pages[1] = "所有权或使用权受到限制的资产单位:元项目期末期初账面余额账面价值受限类型"
            doc.put = lambda key, value, *args, **kw: doc.results.update({key: value})
            table = [[cell("账面余额", 10), cell("账面价值", 20), cell("受限类型", 30), cell("受限情况", 40)], [cell("91.00", 10), cell("87.00", 20), cell("90.00", 30)]]
            if label:
                table.append([cell("合计", 0)])
            other = [[cell("项目", 0), cell("期末余额", 14)], [cell("合计", 0), cell("65.00", 14)]]
            with patch("rag.evidence.native_tables.grid", return_value=[table, other]):
                restricted_assets(doc)
            if label:
                self.assertIn("87.00", doc.results["restricted_assets"])
            else:
                self.assertNotIn("restricted_assets", doc.results)

    def test_grid_closing_and_compact_book_value(self):
        doc = Report([None])
        doc.pages[1] = "单位:股项目本次变动前本次变动后所有权或使用权受到限制的资产单位:人民币元项目期末账面价值受限类型"
        doc.put = lambda key, value, *args, **kw: doc.results.update({key: value})
        tables = [
            [[Cell(1, "本次变动后", (30, 0, 50, 10))], [cell("股份总数", 0), cell("450", 10), cell("100%", 20), cell("460", 30), cell("100%", 40)]],
            [[cell("项目", 0), cell("期末账面价值", 10), cell("受限类型", 20)], [cell("固定资产", 0), cell("600.10", 10), cell("抵押", 20)], [cell("合计", 0), cell("600.10", 10)]],
        ]
        with patch("rag.evidence.native_tables.grid", return_value=tables):
            closing_shares(doc)
            restricted_assets(doc)
        self.assertEqual(doc.results["total_share_capital"], "460")
        self.assertIn("固定资产 600.10 元", doc.results["restricted_assets"])
