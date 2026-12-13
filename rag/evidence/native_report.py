"""Source-bound native text extraction for standard Chinese listed-company reports.

Independent of the DeepDoc manifest. Unsupported layouts fall through to DeepDoc.
No OCR, model, shared document state or cached answers are used here.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

VERSION = "native-annual-2"
PRIORITY = ("operating_revenue", "net_profit", "operating_cash_flow")
MONEY = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}"
SHARES = r"(?:\d{1,3}(?:,\d{3})+|\d+)"


def clean(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def number(text):
    return Decimal(text.replace(",", ""))


@dataclass(frozen=True)
class Hit:
    page: int
    start: int
    text: str


class Report:
    def __init__(self, pdf):
        self.pdf = pdf
        self.pages = {}
        self.lines = {}
        self.boxes = {}
        self.results = {}
        self.year = None
        self.period = None

    def read(self, p):
        if p not in self.pages:
            lines = [clean(line) for line in self.pdf[p - 1].get_text().splitlines()]
            if sum(map(len, lines)) > 100_000:
                raise ValueError("native_text_limit")
            self.pages[p] = "".join(lines)
            self.lines[p] = [line for line in lines if line]
        return self.pages[p]

    def find(self, pattern, pages=None, group=1):
        rx = re.compile(pattern)
        for p in range(1, len(self.pdf) + 1) if pages is None else pages:
            m = rx.search(self.read(p))
            if m:
                return Hit(p, m.start(group), m[group])
        return None

    def region(self, hit):
        # Resolve only selected pages to character boxes. Reject mismatched text
        # rather than guessing a location for repeated values in adjacent columns.
        import pymupdf as fitz

        p = hit.page
        page = self.pdf[p - 1]
        if p not in self.boxes:
            chars = []
            raw = page.get_text("rawdict", flags=fitz.TEXTFLAGS_TEXT)
            for block in raw["blocks"]:
                for line in block.get("lines", []):
                    for span in line["spans"]:
                        for c in span["chars"]:
                            chars.extend((t, c["bbox"]) for t in clean(c["c"]))
            self.boxes[p] = chars
        section = self.boxes[p][hit.start : hit.start + len(hit.text)]
        if not hit.text or "".join(ch for ch, _ in section) != hit.text:
            raise ValueError("source_text_mismatch")
        rect = fitz.Rect(section[0][1])
        for _, box in section[1:]:
            rect |= fitz.Rect(box)
        rect = (rect * page.rotation_matrix) & page.rect
        if rect.is_empty:
            raise ValueError("source_geometry_invalid")
        return dict(page=p, page_index=p - 1, bbox=list(rect), page_width=page.rect.width, page_height=page.rect.height, coordinate_space="display_points", block_id=f"native:{p}:{hit.start}")

    def evidence(self, hits, headers=()):
        return {"level": "line", "regions": [self.region(h) for h in hits], "header_regions": [self.region(h) for h in headers if h], "text": " · ".join(h.text for h in hits)}

    def put(self, key, value, *hits, headers=(), note="", status="verified", **extra):
        if not hits or not all(hits):
            return
        evidence = self.evidence(hits, headers)
        self.results[key] = dict(
            id=key,
            en=key,
            value=value,
            raw_value=hits[0].text,
            status=status,
            origin="direct",
            source="PDF 文字层",
            conf=1 if status == "verified" else 0,
            page=hits[0].page,
            year=self.year,
            period=self.period,
            note=note,
            reason=note if status != "verified" else None,
            evidence=evidence,
            positions=[[r["page"], r["bbox"][0], r["bbox"][2], r["bbox"][1], r["bbox"][3]] for r in evidence["regions"]],
            row_positions=[],
            **extra,
        )

    def missing(self, key, why, *refs, status="needs_review"):
        hits = [h for h in refs if h]
        if hits:
            self.put(key, None, *hits, status=status, note=why)
        else:
            self.results[key] = dict(
                id=key,
                en=key,
                status=status,
                value=None,
                raw_value=None,
                year=self.year,
                period=self.period,
                origin="direct",
                page=None,
                evidence=None,
                reason=why,
                note=why,
                positions=[],
                row_positions=[],
                conf=0,
                source="全文检索",
            )

    def ratio(self, key, a, b, labels, unit, identity=None, headers=()):
        if not a or not b or number(b.text) <= 0:
            return
        x, y = number(a.text), number(b.text)
        result = x * 100 / y
        value = str(result.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
        inputs = []
        for role, label, hit in zip(("A", "B"), labels, (a, b)):
            inputs.append(
                dict(
                    name=f"{role} · {label}",
                    metric_id=role,
                    value=str(number(hit.text)),
                    unit=unit,
                    year=self.year,
                    period=self.period,
                    scope=identity.text if identity else "合并",
                    page=hit.page,
                    evidence=self.evidence([hit], headers),
                )
            )
        refs = [a, b]
        if identity:
            refs.append(identity)
        self.put(key, value, *refs, headers=headers, calculation=dict(expression=f"A ÷ B × 100% = {x:,} ÷ {y:,} × 100% ≈ {value}%", inputs=inputs, decimals=2, exact_result=str(result)))
        self.results[key].update(origin="calculated", raw_value=None)
        if identity:
            self.results[key]["facts"] = [dict(name="股东身份", value=identity.text, page=identity.page, evidence=self.evidence([identity]))]

    def identify(self):
        cover = self.find(r"(\d{4}年(?:半年度|年度)报告)", [1])
        if not cover:
            return False
        self.year = int(cover.text[:4])
        self.period = f"{self.year}年半年度" if "半年度" in cover.text else f"{self.year}年"
        self.put("reporting_period", self.period, cover)
        code = self.find(r"(?:公司|证券|股票)代码:(\d{6})(?!\d)", [1])
        if code:
            self.put("stock_code", code.text, code)
        name = self.find(r"公司的中文名称(.{2,80}?)公司的中文简称", range(1, min(len(self.pdf), 25) + 1))
        if not name or name.text not in self.read(1):
            return False
        self.put("company_name", name.text, name)
        return True

    def statement(self, label):
        # Stop at the parent-company statement. A row may be on a continuation
        # several pages after the title. Match note numbers separately.
        title = "合并" + label
        pages = []
        for p in range(1, len(self.pdf) + 1):
            lines = self.lines[p]
            if not pages and title not in lines:
                continue
            start = lines.index(title) + 1 if title in lines else 0
            if not pages:
                heading = "".join(lines[start : start + 14])
                if not self.valid_heading(heading):
                    continue
            if "母公司" + label in lines[start:]:
                end = lines.index("母公司" + label, start)
                pages.append((p, start, end))
                break
            pages.append((p, start, len(lines)))
        return pages

    def valid_heading(self, text):
        current = f"{self.year}年"
        prior = f"{self.year - 1}年"
        suffix = "6月30日" if "半年度" in self.period else "12月31日"
        return (
            "单位:元" in text
            and "币种:人民币" in text
            and current in text
            and prior in text
            and text.index(current) < text.index(prior)
            and (current + suffix in text or current + ("半年度" if "半年度" in self.period else "度") in text)
        )

    def amount(self, pages, label):
        for p, lo, hi in pages:
            lines = self.lines[p]
            for i in range(lo, hi):
                if not re.fullmatch(label, lines[i]):
                    continue
                for j in range(i + 1, min(i + 5, hi)):
                    m = re.match(MONEY, lines[j])
                    if m:
                        pos = sum(map(len, lines[:j]))
                        return Hit(p, pos, m[0])
                    if not re.fullmatch(r"(?:[一二三四五六七八九十]+、)?\d+(?:\(\d+\))?|.*号填列\)|\(或股东权益\)合计|润|量净额|净额", lines[j]):
                        break
        return None

    def financial(self):
        period = r"本报告期\(1[-—至]6月\)上年同期" if "半年度" in self.period else f"{self.year}年{self.year - 1}年"
        main = self.find(r"单位:元币种:人民币(主要会计数据" + period + ")")
        if not main:
            return
        pages = range(main.page, min(len(self.pdf), main.page + 2) + 1)
        balance = self.statement("资产负债表")
        income = self.statement("利润表")
        cash = self.statement("现金流量表")
        data = [
            ("operating_revenue", "营业收入", income, r"其中:营业收入"),
            ("net_profit", "归属于上市公司股东的净利润", income, r"(?:1[.、])?归属于母公司股东的净利(?:润(?:\(净亏.*)?)?"),
            ("operating_cash_flow", "经营活动产生的现金流量净额", cash, r"经营活动产生的现金流(?:量净额|量)?"),
            ("total_assets", "总资产", balance, "资产总计"),
            ("net_assets", "归属于上市公司股东的净资产", balance, r"归属于母公司所有者权益(?:\(或股东权益\)合计|合计)?"),
        ]
        for key, label, table, row in data:
            summary = self.find(label + "(" + MONEY + ")", pages)
            # A wrapped label can end on the next page after all amount columns.
            if not summary and key == "net_assets" and main.page < len(self.pdf):
                following = self.read(main.page + 1)
                if re.match(r".{0,90}?\d+/\d+净资产总资产", following):
                    summary = self.find("归属于上市公司股东的(" + MONEY + ")", [main.page])
            detail = self.amount(table, row)
            if summary and detail and number(summary.text) == number(detail.text):
                self.put(key, str(number(detail.text)), detail, summary, headers=[main], note="摘要与合并报表一致")
            elif summary and detail:
                self.missing(key, "摘要与合并报表的本期值不一致，请对照两处原文。", summary, detail)
        assets = self.amount(balance, "资产总计")
        liabilities = self.amount(balance, "负债合计")
        if self.results.get("total_assets", {}).get("status") == "verified":
            self.ratio("asset_liability_ratio", liabilities, assets, ("负债合计", "资产总计"), "元")
        head = self.find("(主要财务指标" + period + ")", pages)
        if head:
            roe = self.find(r"(?<!扣除非经常性损益后的)加权平均净资产收益率\(%\)(-?\d+\.\d{2})", [head.page])
            if roe and roe.start > head.start:
                self.put("roe", roe.text, roe, headers=[head])

    def company(self):
        for key, pattern in {
            "legal_representative": r"公司的法定代表人([\u4e00-\u9fff·]{2,10}?)(?:二、|公司注册地址|联系方式)",
            "registered_address": r"公司注册地址(.{3,90}?)公司注册地址的历史",
            "industry_classification": r"公司所属行业(?:分类)?为“([^”]{2,80})”",
            "registered_capital": r"公司统一社会信用代码为[A-Z0-9]+,注册资本(?:为)?([\d,.]+(?:万)?元)",
        }.items():
            hit = self.find(pattern)
            if hit:
                self.put(key, hit.text, hit)
        if "registered_capital" not in self.results:
            self.missing(
                "registered_capital", "未找到报告主体本期注册资本，请核对公司概况。股本、历史增资、子公司或母公司的注册资本不能代替。", self.find(r"(公司基本情况.{0,12}公司概况)"), status="not_found"
            )
        stock = self.find(r"公司总股本由[\d,]+股(?:增加|减少)至([\d,]+)(?:股|。)")
        if not stock:
            stock = self.find(r"公司总股本(?:为)?([\d,]+)股")
            if stock and not self.find(r"(报告期内,公司股份总数及股本结构未发生变化)"):
                stock = None
        if stock and re.fullmatch(SHARES, stock.text):
            self.put("total_share_capital", str(number(stock.text)), stock)

    def holders(self):
        identities = {}
        for key, label in (("controlling_shareholder", "控股股东"), ("actual_controller", "实际控制人")):
            identity = self.find(label + r"情况1、法人√适用□不适用名称(.{2,80}?)单位负责人")
            if not identity:
                # A full stop may precede the table heading. Capture the name
                # only after the heading, before trying free-standing clauses.
                identity = self.find(r"一致行动的说明[:]?([^;。,:]{2,50}?)系本公司" + label)
            if not identity:
                identity = self.find(r"[;。]([^;。,:]{2,50}?)系本公司" + label)
            if identity:
                self.put(key, identity.text, identity)
                identities[key] = identity
        heading = self.find(r"前十名股东持股情况.{0,100}?(期末持股数量.{0,55}?股份状态数量)")
        if not heading:
            return
        rows = []
        # Read a complete row in the same shareholder table, never the adjacent
        # unrestricted share table. Keep individual states even when the cell is a dash.
        for p in range(heading.page, min(heading.page + 1, len(self.pdf)) + 1):
            lines = self.lines[p]
            offset = 0
            for i, line in enumerate(lines):
                pos, offset = offset, offset + len(line)
                if p == heading.page and pos < heading.start + len(heading.text):
                    continue
                if "前十名无限售" in line:
                    break
                if i < 4 or i + 1 >= len(lines) or line not in ("质押", "无", "冻结", "司法冻结", "标记", "-"):
                    continue
                if not re.fullmatch(r"\d+\.\d{1,3}", lines[i - 2]) or not re.fullmatch(SHARES, lines[i - 3]):
                    continue
                if not re.fullmatch(r"[-\d,]+", lines[i - 1]) or not re.fullmatch(r"[-\d,]+", lines[i - 4]):
                    continue
                qty = re.match(r"[\d,]+|-", lines[i + 1])
                if not qty:
                    continue
                held_start = pos - sum(map(len, lines[i - 3 : i]))
                # Names may wrap over several lines. Match whole cells only,
                # never a suffix of a longer name on the same line.
                names = {"".join(lines[j : i - 4]) for j in range(max(0, i - 16), i - 4)}
                rows.append((names, Hit(p, held_start, lines[i - 3]), Hit(p, pos, line), Hit(p, offset, qty[0])))
            if "前十名无限售" in self.read(p):
                break
        for key, identity in identities.items():
            metric = key + "_pledge_ratio"
            matched = [(b, s, a) for names, b, s, a in rows if identity.text in names]
            if len(matched) != 1:
                self.missing(metric, f"已确认{identity.text}，前十名股东表未唯一匹配其直接持股与质押数。请核对该主体，不能借用其他股东的数据。", identity, heading)
                continue
            b, state, a = matched[0]
            if (state.text == "质押" and re.fullmatch(SHARES, a.text) and number(a.text) <= number(b.text)) or (state.text == "无" and a.text == "0"):
                self.ratio(metric, a, b, ("质押股数", "期末持股数量"), "股", identity, [heading, state])
            else:
                self.missing(metric, f"{identity.text}期末持股 {b.text} 股，股份状态“{state.text}”、数量“{a.text}”。请核对质押数，空白或横线不能直接作为零。", state, a, b, identity)
        auction = self.find(r"(股份.{0,16}拍卖|拍卖.{0,16}股份)")
        if len(rows) == 10 and not auction:
            states = [s for _, _, s, _ in rows]
            count = sum(s.text in ("冻结", "司法冻结") for s in states)
            self.put("shareholder_frozen_count", str(count), *states, headers=[heading], note="按模板统计前十名股东中明确标为冻结、司法冻结的记录。全文未匹配股份拍卖表述。")
        else:
            self.missing("shareholder_frozen_count", "请核对十名股东的状态列及股份拍卖披露，确认所涉主体并去重。", heading, auction)

    def audit(self):
        rating = self.find(r"(?:公司的|公司|发行人)主体信用(?:等级|评级)(?:为|维持在)[“「]?([ABC]{1,3}[+-]?)(?=[”」,。;])")
        if rating:
            self.put("credit_rating", rating.text, rating)
        else:
            self.missing("credit_rating", "全文未匹配发行人主体信用评级，请核对债券章节。ESG、债项和银行评级均不能替代。", self.find(r"(债券相关情况.{0,60}?□适用√不适用)"), status="not_found")
        unaudited = self.find(r"(本半年度报告未经审计)")
        opinion = self.find(r"为本公司出具了(标准无保留意见|无保留意见|保留意见|否定意见|无法表示意见)的审计报告")
        if unaudited and not opinion:
            self.missing("audit_opinion", "本期报告明确未经审计，审计意见不适用。", unaudited, self.find(r"(审计报告□适用√不适用)"), status="not_applicable")
        elif opinion and not unaudited:
            self.put("audit_opinion", opinion.text, opinion)
        firm = self.find(r"(同意继续聘任(.{2,65}?会计师事务所(?:\(特殊普通合伙\))?)为" + str(self.year) + r"年度财务报告审计机构)")
        if firm:
            self.put("auditor_change", "未变更，" + firm.text.removeprefix("同意继续聘任").split("为" + str(self.year))[0], firm)
        else:
            firm = self.find(r"公司聘请的会计师事务所\(境内\)名称(.{2,65}?会计师事务所(?:\(特殊普通合伙\))?)办公地址")
            if firm:
                self.put("auditor_change", firm.text + "（是否变更未明确披露）", firm, note="仅确认机构名称，请核对续聘或改聘公告。")

    def risks(self):
        hit = self.find(r"(所有权或使用权受限资产√适用□不适用单位:元币种:人民币项目期末期初账面余额账面价值受限类型受限情况)")
        if hit:
            text = self.read(hit.page)
            segment = text[hit.start :].split("其他说明")[0]
            total = re.search("合计" + MONEY + "(" + MONEY + ")", segment)
            rows = list(
                re.finditer(r"(货币资金|固定资产|无形资产|在建工程|存货|应收票据)(?:\(注\d+\))?" + MONEY + "(" + MONEY + r")(抵押|质押|冻结|其他|保证金)(.{0,48}?)(?=" + MONEY + r"|合计)", segment)
            )
            if rows and total and sum(number(m[2]) for m in rows) == number(total[1]):
                pieces = [m[1] + " " + m[2] + " 元（" + m[3] + ("，" + m[4] if m[4] else "") + "）" for m in rows]
                refs = [Hit(hit.page, hit.start + m.start(2), m[2]) for m in rows]
                self.put("restricted_assets", "合计 " + total[1] + " 元，" + "、".join(pieces), Hit(hit.page, hit.start + total.start(1), total[1]), *refs, headers=[hit])
        title = r"账龄超过1年或逾期的重要其他应付款"
        na = self.find("(" + title + r"□适用√不适用)")
        if na:
            self.missing("other_payables_aging", "原表勾选不适用。", na, status="not_applicable")
        else:
            debt = self.find(title + r"√适用□不适用单位:元币种:人民币.{0,40}?原因(账龄超过一年的其他应付款" + MONEY + r".{1,180}?)合计")
            if debt:
                description = re.sub("(" + MONEY + ")", r" \1 元，", debt.text, count=1)
                self.put("other_payables_aging", description, debt)
        na = self.find(r"(\(二\)担保情况□适用√不适用)")
        total = self.find(r"(担保总额\(A\+B\)[\d,.]+担保总额占公司净资产的比例\(%\)[\d.]+)")
        if total:
            unit = self.find(r"单位:(亿元|万元|元)币种:人民币公司对外担保情况", [total.page])
            parts = re.findall(r"[\d,]+\.\d+", total.text)
            if unit and len(parts) == 2:
                self.put("external_guarantee", f"担保总额（含对子公司担保）{parts[0]} {unit.text}，占净资产 {parts[1]}%", total, headers=[unit])
        elif na:
            self.missing("external_guarantee", "担保情况原表勾选不适用。", na, status="not_applicable")


def review_sources(binary, query, page=None):
    """Find literal occurrences. Search hits are hints only, never new values."""
    import pymupdf as fitz

    if not isinstance(query, str) or not 1 <= len(clean(query)) <= 60:
        raise ValueError("review_query_invalid")
    term = clean(query)
    matches = []
    with fitz.open(stream=binary, filetype="pdf") as pdf:
        if len(pdf) > 600 or (page is not None and (type(page) is not int or not 1 <= page <= len(pdf))):
            raise ValueError("review_page_invalid")
        doc = Report(pdf)
        for p in [page] if page else range(1, len(pdf) + 1):
            text = doc.read(p)
            for m in re.finditer(re.escape(term), text):
                hit = Hit(p, m.start(), term)
                matches.append(dict(page=p, excerpt=text[max(0, m.start() - 22) : m.end() + 32], evidence=doc.evidence([hit])))
                if len(matches) >= 12:
                    return matches
    return matches


def extract_report(binary, priority=False):
    import pymupdf as fitz

    with fitz.open(stream=binary, filetype="pdf") as pdf:
        if pdf.needs_pass or not 1 <= len(pdf) <= 600:
            return None
        doc = Report(pdf)
        if not doc.identify():
            return None
        for p in range(1, len(pdf) + 1):
            doc.read(p)
        doc.financial()
        if not all(key in doc.results for key in PRIORITY):
            return None
        for key in PRIORITY:
            doc.results[key]["subject"] = doc.results["company_name"]["value"]
        if not priority:
            doc.company()
            doc.holders()
            doc.audit()
            doc.risks()
        return {
            "version": VERSION,
            "file_hash": hashlib.sha256(binary).hexdigest(),
            "page_count": len(pdf),
            "period": doc.period,
            "indicators": [row for key, row in doc.results.items() if not priority or key in PRIORITY],
        }
