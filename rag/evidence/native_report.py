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

VERSION = "native-annual-10"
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
        if hasattr(hit, "rect"):
            source = fitz.Rect(hit.rect)
            if hit.text not in clean(page.get_textbox(source + (-0.2, -0.2, 0.2, 0.2))):
                raise ValueError("source_cell_mismatch")
            rect = (source * page.rotation_matrix) & page.rect
            return dict(
                page=p, page_index=p - 1, bbox=list(rect), page_width=page.rect.width, page_height=page.rect.height, coordinate_space="display_points", block_id=f"cell:{p}:{source.x0}:{source.y0}"
            )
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
        x, y = (Decimal(0) if identity and a.text == "无" else number(a.text)), number(b.text)
        result = x * 100 / y
        value = str(result.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
        inputs = []
        for role, label, hit in zip(("A", "B"), labels, (a, b)):
            inputs.append(
                dict(
                    name=f"{role} · {label}",
                    metric_id=role,
                    value=str(x if role == "A" else y),
                    unit=unit,
                    year=self.year,
                    period=self.period,
                    scope=self.display_name(identity) if identity else "合并",
                    page=hit.page,
                    evidence=self.evidence([hit], headers),
                )
            )
        refs = [a, b]
        if identity:
            refs.append(identity)
        self.put(key, value, *refs, headers=headers, calculation=dict(expression=f"A ÷ B × 100% = {x:,} ÷ {y:,} × 100% ≈ {value}%", inputs=inputs, decimals=2, exact_result=str(result)))
        self.results[key].update(origin="calculated", raw_value=None)
        if identity and a.text == "无":
            self.results[key]["note"] = "原表明确股份状态为无，质押股数按零计算。"
        if identity:
            self.results[key]["facts"] = [dict(name="股东身份", value=identity.text, page=identity.page, evidence=self.evidence([identity]))]

    def identify(self):
        cover = self.find(r"(\d{4}年(?:半年度|年度)(?:财务)?报告)(?!摘要)", [1])
        if not cover or "报告摘要" in self.read(1):
            return False
        self.year = int(cover.text[:4])
        self.period = f"{self.year}年半年度" if "半年度" in cover.text else f"{self.year}年"
        self.financial_only = "财务报告" in cover.text
        intro = range(1, min(len(self.pdf), 25) + 1)
        name = self.find(r"公司的中文名称(.{2,80}?)公司的中文简称", intro)
        if not name and self.financial_only:
            name = self.find(r"编制单位:([^:。]{2,80}?股份有限公司)", intro)
        if not name or name.text not in self.read(1):
            return False
        self.put("reporting_period", self.period, cover)
        self.put("company_name", name.text, name)
        code = self.find(r"(?:公司|证券|股票)代码:(\d{6})(?!\d)", [1]) or self.find(r"股票代码:?(\d{6})(?!\d)", intro)
        if code:
            self.put("stock_code", code.text, code)
        return True

    def tables(self):
        """Scope ends at *any* following statement, including standalone company tables."""
        heading = re.compile(r"(?:[一二三四五六七八九十\d]+[.、])?(合并及(?:母)?公司|合并|母公司|公司)?" r"(利润表|资产负债表|现金流量表|所有者权益变动表|股东权益变动表)(?:\(续\)|[-—]续)?")
        current = None
        candidates = []
        tables = {}
        for p, lines in sorted(self.lines.items()):
            offset = 0
            for line in lines:
                token = Hit(p, offset, line)
                offset += len(line)
                m = heading.fullmatch(line)
                if m:
                    if line.endswith(("(续)", "-续", "—续")) and current and current[0].text in line:
                        continue
                    current = None
                    if m[1] and m[1].startswith("合并"):
                        current = [token]
                        candidates.append((m[2], current))
                elif current is not None:
                    current.append(token)
        for kind, tokens in candidates:
            # A title may be the last line on a page. Read the following header
            # before admitting numeric cells, never scan arbitrary later tables.
            head = "".join(t.text for t in tokens[1:18])
            year = str(self.year) + "年"
            prior = str(self.year - 1) + "年"
            unit = re.search(r"单位:(?:人民币)?元|人民币元", head)
            # Keep source offsets intact. Only the comparison key is normalized.
            head = re.sub(r"年0([1-9])月", r"年\1月", head)
            columns = head.split("项目", 1)[-1]
            ordered = year in columns and prior in columns and columns.index(year) < columns.index(prior)
            half = "半年度" in self.period
            period = ("6月30日" if half else "12月31日") if kind == "资产负债表" else ("半年度" if half else "度")
            if kind == "资产负债表" and ("期末余额期初余额" in head or year + "12月31日" + year + "1月1日" in head) and year in head:
                ordered = True
            dated = ordered and year + period in head
            if not dated and half and kind in ("利润表", "现金流量表"):
                # Relative columns need a matching reporting period on this statement.
                page_text = self.read(tokens[0].page)
                prefix = page_text[max(0, tokens[0].start - 100) : tokens[0].start + len(tokens[0].text) + 60]
                current = re.search(year + r"(?:0?6月30日止半年度|半年度|1[-—至]6月)", prefix)
                dated = current and re.match(r"(?:附注(?:号)?)?本期(?:发生额|金额)上年同期(?:发生额|金额)", columns)
            if not dated and half and kind == "资产负债表":
                # Both the as-of date and the direction of comparison must be explicit.
                dated = year + "6月30日" in head and re.search("期末余额(?:年初|期初|上年年末)余额", columns)
            if not unit or not dated or re.search(r"币种:(?!人民币)|单位:(?:万|千|亿|美|港)", head):
                continue
            if "合并及" in tokens[0].text and not re.search(year + period + "合并" + prior + period + "合并", head):
                continue
            tables.setdefault(kind, tokens)
        return tables

    @staticmethod
    def amount(tokens, label, *, summary=False):
        """Join only the label fragments. Keep cell boundaries for notes and numbers."""
        rx = re.compile(label)
        for i in range(len(tokens)):
            label_text = ""
            for j in range(i, min(i + 5, len(tokens) - 1)):
                label_text += tokens[j].text
                if not rx.fullmatch(label_text):
                    continue
                parts = tokens[j + 1 : j + 6]
                for k, cell in enumerate(parts):
                    s = cell.text
                    if not summary and re.fullmatch(r"(?:[一二三四五六七八九十]+、|\([一二三四五六七八九十]+\))[\d(),一二三四五六七八九十]+|\d{1,3}\(\d+\)", s):
                        continue
                    if not summary and re.fullmatch(r"\d{1,3}", s) and any("附注" in h.text for h in tokens[:16]) and len(parts) > k + 1 and re.match(MONEY, parts[k + 1].text):
                        continue
                    # PDF exports may join adjacent decimals without spaces.
                    match = re.match(MONEY, s)
                    if match and (match.end() == len(s) or re.fullmatch(MONEY, s[match.end() :])):
                        return Hit(cell.page, cell.start, match[0])
                    if summary and re.fullmatch(r"-?\d{1,3}(?:,\d{3})+-?\d{1,3}(?:,\d{3})+", s):
                        integer = re.match(r"-?\d{1,3}(?:,\d{3})+", s)[0]
                        return Hit(cell.page, cell.start, integer)
                    if re.fullmatch(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)", s):
                        return cell
                    break
        return None

    def summary(self):
        year = str(self.year)
        period = r"本报告期(?:\(1[-—至~]6月\))?上年同期" if "半年度" in self.period else f"{year}年{self.year - 1}年"
        head = self.find(r"(主要会计数据" + period + ")") or self.find(r"(主要会计数据(?:和财务指标)?.{0,90}?" + period + ")")
        if not head:
            return None, []
        pages = range(head.page, min(len(self.pdf), head.page + 2) + 1)
        body = self.read(head.page)
        before = body[max(0, head.start - 25) : head.start]
        if not (re.search(r"单位:(?:人民币)?元(?:币种:人民币)?$", before) or "营业收入(元)" in body):
            return None, []
        tokens = []
        for p in pages:
            pos = 0
            for line in self.lines[p]:
                if p > head.page or pos >= head.start:
                    tokens.append(Hit(p, pos, self.read(p)[pos : pos + len(line)]))
                pos += len(line)
        return head, tokens

    def financial(self):
        head, summary = self.summary()
        tables = self.tables()
        fields = [
            ("operating_revenue", "营业收入", "利润表", r"(?:其中:|一、)?营业收入"),
            ("net_profit", "归属于上市公司股东的净利润", "利润表", r"(?:1[.、])?归属于母公司(?:股东|所有者)的净利润(?:\(净亏损以.{1,6}号填(?:列\))?)?"),
            ("operating_cash_flow", "经营活动产生的现金流量净额", "现金流量表", "经营活动产生的现金流量净额"),
            ("total_assets", "总资产", "资产负债表", "资产总计"),
            ("net_assets", "归属于上市公司股东的净资产", "资产负债表", r"归属于母公司(?:所有者|股东)权益(?:\(或股东权益\))?合计"),
        ]
        for key, label, table, row in fields:
            tokens = tables.get(table, [])
            detail = self.amount(tokens, row)
            main = self.amount(summary, label + r"(?:\(元\))?", summary=True)
            if not detail:
                if main:
                    # Only allow explicit local-currency summary rows with a
                    # confirmed current column. Retain weaker matches for review.
                    prefix = self.read(main.page)[: main.start]
                    expected = r"本报告期末上年度末" if table == "资产负债表" else r"本报告期(?:\(1[-—至~]6月\))?上年同期"
                    section = prefix[head.start :] if main.page == head.page else ""
                    if (
                        "半年度" in self.period
                        and re.search(expected, section)
                        and section.endswith(label + "(元)")
                        and not re.search(r"币种:(?!人民币)|单位:(?:万|千|亿|美|港)|调整后|调整前|母公司(?:报表|口径)", prefix[max(0, head.start - 30) :])
                        and re.fullmatch(MONEY, main.text)
                        and re.match(MONEY + r"(?![\d%])", self.read(main.page)[main.start + len(main.text) :])
                    ):
                        self.put(key, str(number(main.text)), main, headers=[head], note="主要会计数据本期列直接披露，合并报表明细未匹配。")
                    else:
                        self.missing(key, "摘要存在候选值，未能确认合并报表本期列，请核对期间、单位和表头。", main, head)
                continue
            if main and number(main.text) != number(detail.text):
                self.missing(key, "摘要与合并报表的本期值不一致，请对照两处原文。", main, detail)
                continue
            refs = [detail] + ([main] if main else [])
            self.put(key, str(number(detail.text)), *refs, headers=[tokens[0], head], note="摘要与合并报表一致" if main else "合并报表本期列直接披露")
        balance = tables.get("资产负债表", [])
        if balance and self.results.get("total_assets", {}).get("status") == "verified":
            self.ratio("asset_liability_ratio", self.amount(balance, "负债合计"), self.amount(balance, "资产总计"), ("负债合计", "资产总计"), "元", headers=[balance[0]])
        if head:
            pages = range(head.page, min(len(self.pdf), head.page + 2) + 1)
            roe = self.find(r"(?<!扣除非经常性损益后的)加权平均净资产收益率(?:\(%\))?(-?\d+\.\d{2})", pages)
            if roe and (roe.page, roe.start) > (head.page, head.start):
                self.put("roe", roe.text, roe, headers=[head])
        if "roe" not in self.results:
            roe = self.find(r"报告期利润加权平均净资产收益率.{0,70}?归属于公司普通股股东的净利润(-?\d+(?:\.\d+)?)%")
            if roe:
                self.put("roe", roe.text, roe)

    def company(self):
        for key, pattern in {
            "legal_representative": r"公司的法定代表人([\u4e00-\u9fff·]{2,10}?)(?:二、|公司注册地址|联系方式)",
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
            if not identity:
                identity = self.find(r"指([^,;。:指]{2,62}?(?:有限公司|集团|研究院|委员会|合伙企业\([^)]+\))),?(?:是|系|为)?(?:本公司|公司)的?" + label, range(1, min(30, len(self.pdf)) + 1))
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
        auction = self.find(r"(股份.{0,16}(?<!质押\(冻结、)拍卖|(?<!质押\(冻结、)拍卖.{0,16}股份)")
        if len(rows) == 10 and not auction:
            states = [s for _, _, s, _ in rows]
            count = sum(s.text in ("冻结", "司法冻结") for s in states)
            self.put("shareholder_frozen_count", str(count), *states, headers=[heading], note="按模板统计前十名股东中明确标为冻结、司法冻结的记录。全文未匹配股份拍卖表述。")
        else:
            self.missing("shareholder_frozen_count", "请核对十名股东的状态列及股份拍卖披露，确认所涉主体并去重。", heading, auction)

    def audit(self):
        rating = self.find(r"(?:公司的|公司|发行人)主体(?:长期)?信用(?:等级|评级)(?:为|维持在)[“「]?([ABC]{1,3}[+-]?)(?=[”」,。;])")
        if rating:
            self.put("credit_rating", rating.text, rating)
        else:
            self.missing("credit_rating", "全文未匹配发行人主体信用评级，请核对债券章节。ESG、债项和银行评级均不能替代。", self.find(r"(债券相关情况.{0,60}?□适用√不适用)"), status="not_found")
        unaudited = self.find(r"((?:本公司|公司|本)?半年度(?:财务)?报告未经审计|半年度(?:财务)?报告是否(?:已经|经过)?审计□是[√☑\uf052]否)") if "半年度" in self.period else None
        opinion = self.find(r"为本公司出具了(标准无保留意见|无保留意见|保留意见|否定意见|无法表示意见)的审计报告")
        if unaudited:
            self.missing("audit_opinion", "本期报告明确未经审计，审计意见不适用。", unaudited, status="not_applicable")
            self.missing("auditor_change", "本期未经审计，无法据此确认是否改聘。请核对聘任或续聘公告。", unaudited, status="not_found")
        elif opinion:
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
        amount = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
        total = self.find(r"(担保总额\(A\+B\)" + amount + r"担保总额占公司净资产的比例\(%\)\d+(?:\.\d+)?)")
        if total:
            unit = self.find(r"单位:(亿元|万元|元)币种:人民币公司对外担保情况", [total.page])
            if unit:
                value, ratio = re.findall(amount, total.text)
                summary = f"担保总额（含对子公司担保）{value} {unit.text}，占净资产 {ratio}%"
                hits = [total]
                # A blank related-party cell is not a reported zero.
                offset = total.start + len(total.text)
                related = re.match(
                    r"%?其中:为股东、实际控制人及其关联方提供担保的金额\(C\)(" + amount + r")(?=直接或间接|担保总额|上述)",
                    self.read(total.page)[offset:],
                )
                if related:
                    hits.append(Hit(total.page, offset + related.start(1), related[1]))
                    summary += f"，其中为股东、实际控制人及其关联方提供担保 {related[1]} {unit.text}"
                self.put("external_guarantee", summary, *hits, headers=[unit])
        elif na:
            self.missing("external_guarantee", "担保情况原表勾选不适用。", na, status="not_applicable")

    def display_name(self, hit):
        """Recover internal word boundaries removed by normalized matching."""
        if not re.search("[A-Za-z]", hit.text):
            return hit.text
        raw = self.pdf[hit.page - 1].get_text()
        positions = [i for i, c in enumerate(raw) for _ in clean(c)]
        stop = hit.start + len(hit.text)
        if stop <= len(positions):
            text = " ".join(raw[positions[hit.start] : positions[stop - 1] + 1].split())
            if clean(text) == hit.text:
                return text
        return hit.text

    def company_notes(self):
        # The front of an interim report often only asks whether the address changed.
        # A positive statement in the issuer notes can still supply the actual value.
        if self.results.get("registered_address", {}).get("status") != "verified":
            address = self.find(r"(?:本公司|公司)注册地址(?:及总部的?经营地址)?(?:为|:)([^。;,]{3,72})(?=[。,;])")
            if not address:
                address = self.find(r"统一社会信用代码[:为][A-Z0-9]{18}[。,]法定代表人:[^。,;]{2,30},注册地址:([^。;,]{3,72})(?=[。,;])")
            if not address:
                issuer = r"公司的?基本情况.{0,65}?" + re.escape(self.results["company_name"]["value"]) + r".{0,450}?"
                address = self.find(issuer + r"公司类型:[^;。]{2,28};注册地址:([^。;,]{3,72}),办公地址与注册地址相同")
                if not address:
                    address = self.find(issuer + r"注册地和总部办公地址均为([^。;,]{3,72}[号室楼层])。")
            if address and not re.search(r"报告期|变更|变化|不适用|上年|是否|参见", address.text):
                self.put("registered_address", address.text, address)
        if "industry_classification" not in self.results:
            issuer = r"公司的?基本情况.{0,65}?" + re.escape(self.results["company_name"]["value"]) + r".{0,600}?"
            industry = self.find(issuer + r"(?:公司所处行业为|本集团[”\)]{0,2}处于)([^。;,]{2,32}行业)(?=[。;,])")
            if not industry:
                industry = self.find(r"公司所属行业及主营业务情况说明\(一\)行业属性1、([^。;,]{2,30}行业)发展状况")
            if industry:
                self.put("industry_classification", industry.text, industry)
        names = {
            "legal_representative": r"公司的法定代表人([A-Za-z][A-Za-z.’'·\-]{2,68})二、联系人",
            "controlling_shareholder": r"(?:本?公司母公司为|本?公司的控股股东为)([A-Za-z][A-Za-z.&'’\-]{1,68})(?=[,。;])",
            "actual_controller": r"本(?:企业|公司)(?:的)?最终控制方(?:是|为)(?:[^。;,]{2,42}的第一大股东)?([A-Za-z][A-Za-z.&'’\-]{1,68}|[\u4e00-\u9fff·]{2,5}(?:、[\u4e00-\u9fff·]{2,5})*)(?:先生|女士)?(?=[。;]|2[、.])",
        }
        for key, pattern in names.items():
            if key not in self.results:
                person = self.find(pattern)
                if person:
                    self.put(key, self.display_name(person).removesuffix("先生").removesuffix("女士"), person)
        if "actual_controller" not in self.results:
            controller = self.find(r"本(?:企业|公司)(?:的)?最终控制方(?:是|为)([\u4e00-\u9fff]{2,28}?(?:监督管理委员会|管理委员会|人民政府))(?=[。;])")
            if controller:
                self.put("actual_controller", controller.text, controller)
            else:
                pair = self.find(r"本(?:企业|公司)(?:的)?最终控制方(?:是|为)([\u4e00-\u9fff·]{2,5}及[A-Za-z][A-Za-z'’.-]{2,50})(?=[。;]|其他说明:)")
                if pair:
                    self.put("actual_controller", self.display_name(pair).replace("及", "、", 1), pair)
        # A parent-company table can break immediately after the headings.
        # Require the company name to be the first data cell and also present in the shareholder list.
        if "controlling_shareholder" not in self.results:
            parent = self.find(r"(母公司名称注册地业务性质注册资本母公司对本企业的持股比例母公司对本企业的表决权比例)$")
            if parent and parent.page < len(self.pdf):
                next_page = self.read(parent.page + 1)
                name = self.find(r"报告全文\d{1,4}([\u4e00-\u9fff]{2,36}?有限公司)(?=[\u4e00-\u9fff]{2,24})", [parent.page + 1])
                if name and "本企业的母公司情况的说明" in next_page[:250] and self.find(r"股份状态数量(" + re.escape(name.text) + ")"):
                    self.put("controlling_shareholder", name.text, name, headers=[parent])
            if "controlling_shareholder" not in self.results:
                parent = self.find(r"本公司的母公司情况母公司名称注册地业务性质注册资本(?:\(万元\))?母公司对本公司的持股比例\(%\)母公司对本公司的表决权比例\(%\)([\u4e00-\u9fff]{2,36}?有限公司)")
                if parent:
                    listed = self.find(r"股份状态数量(" + re.escape(parent.text) + ")")
                    if listed:
                        self.put("controlling_shareholder", parent.text, parent, headers=[listed])
        if "actual_controller" not in self.results:
            group = self.find(
                r"本(?:企业|公司)最终控制方(?:是|为)([\u4e00-\u9fff·]{2,5}(?:、[\u4e00-\u9fff·]{2,5})*(?:及|和)[\u4e00-\u9fff·]{2,5}?)(?=(?:父子|母子|夫妇|夫妻|兄弟|姐妹)(?:[二两三四五六]人)?[。;])"
            )
            if group:
                names = re.split("[、及和]", group.text)
                if len(names) == len(set(names)) and all(2 <= len(n) <= 5 for n in names):
                    hits = [Hit(group.page, group.start + group.text.index(n), n) for n in names]
                    self.put("actual_controller", "、".join(names), *hits, headers=[group])
        if "industry_classification" not in self.results:
            business = self.find(r"报告期内,公司主要从事([^。;,]{3,48})(?=,主要产品)") or self.find(
                r"本公司及(?:各子公司|其子公司)(?:\([^()]{1,24}\))?主要(?:经营(?:活动(?:为|系)?:?)?|从事)([^。;,]{3,72})(?=[。;,])"
            )
            if business:
                self.put("industry_classification", business.text, business, note="按模板采用主营业务说明。")

    def additional_company(self):
        rules = {
            "registered_address": r"(?:公司)?注册地址(?!的|历史):?(.{3,90}?)(?:公司注册地址的历史|公司办公地址|注册地址的邮政编码)",
            "legal_representative": r"(?:公司的法定代表人|法定代表人:)([\u4e00-\u9fff·]{2,10}?)(?:注册地址|主管会计工作负责人)",
            "registered_capital": r"营业执照[。,]注册资本(?:为)?([\d,.]+(?:万)?元)(?=,股(?:份总数|本情况))",
            "industry_classification": r"本公司属(?:于)?([^。,;:]{2,40}?(?:行业|业))(?=[。,])",
            "controlling_shareholder": r"(?:本?公司的?控股股东为|母公司对本企业的表决权比例(?:\(%\))?)([^。;,:()]{2,42}?有限公司)",
            "actual_controller": r"(?:公司实际控制人为|实际控制人为|本企业最终控制方是)([\u4e00-\u9fff·]{2,36}?有限公司|[\u4e00-\u9fff·]{2,8}(?:、[\u4e00-\u9fff·]{2,8})*?)(?:夫妇)?[。;]",
        }
        for key, pattern in rules.items():
            if self.results.get(key, {}).get("status") == "verified":
                continue
            hit = self.find(pattern)
            if key == "registered_capital" and not hit:
                date = "6月30日" if "半年" in self.period else "12月31日"
                hit = self.find(rf"截至{self.year}年{date},本公司注册资本(?:及股本)?(?:为)?(?:人民币)?([\d,.]+(?:万)?元)(?=,股(?:份总数|本情况)|。)")
                if not hit:
                    hit = self.find(rf"截至{self.year}年{date},本公司股本(?:总额)?为[\d,.]+万?(?:元|股)?,注册资本为(?:人民币)?([\d,.]+(?:万)?元)(?:人民币)?[。;]")
                if not hit:
                    hit = self.find(rf"截至{self.year}年{date},本公司累计发行股本总数[\d,.]+万?股,公司注册资本为([\d,.]+万?元)。")
            if key == "industry_classification" and not hit:
                hit = self.find(r"公司所属行业:([^。;,]{2,32}行业)。")
                if not hit:
                    hit = self.find(r"国民经济行业分类[^。]{0,20}本公司属于“([A-Z]\d{2,4}[^”]{2,35})”")
            if key == "registered_address" and hit and re.search(r"是否|变化|变更|参见|适用|电子信箱|公司办公地址|□|√|报告期", hit.text):
                self.missing(key, "此处为地址变更说明，未列示完整注册地址。请核对公司概况或所引用的年度报告。", hit, status="not_found")
                continue
            if hit:
                value = hit.text.removesuffix("夫妇") if key == "actual_controller" else hit.text
                self.put(key, value.removesuffix("行业") if value.endswith("业行业") else value, hit)
        if "industry_classification" not in self.results:
            industry = self.find(r"(?:本公司及所属子公司经营业务:|实际从事的主要经营业务为|本集团”\)的主要经营范围:)([^。;]{3,80})")
            if industry:
                self.put("industry_classification", industry.text, industry, note="按模板采用主要经营范围")
            else:
                segment = self.find(r"分行业([^\d,。;:]{2,38}?)(?=[\d,]+\.\d{2}100(?:\.00)?%)")
                if segment and "营业收入" in self.read(segment.page)[max(0, segment.start - 350) : segment.start]:
                    self.put("industry_classification", segment.text, segment, note="营业收入分行业表中占比为100%的业务。")
        self.company_notes()
        if "total_share_capital" not in self.results:
            # Select the latest explicit number of shares in the company history.
            # Do not infer registered capital from equity or a par amount.
            rx = re.compile(r"(?:股份总数(?:为|由[\d,]+股变更为)?|总股本为)([\d,]+(?:\.\d+)?)(万?)股")
            start = self.find(r"(公司基本情况(?:1、公司概况)?(?:√适用□不适用)?" + re.escape(self.results["company_name"]["value"]) + r")")
            if start:
                hits = []
                for p in range(start.page, min(len(self.pdf), start.page + 5) + 1):
                    section = self.read(p)
                    end = re.search("财务报表的编制基础|财务报告的批准报出|本财务报表业经", section)
                    for m in rx.finditer(section, start.start if p == start.page else 0, end.start() if end else len(section)):
                        hits.append((Hit(p, m.start(1), m[1]), 10000 if m[2] else 1))
                    if end:
                        break
                if hits:
                    h, mult = hits[-1]
                    shares = number(h.text) * mult
                    if shares == int(shares):
                        self.put("total_share_capital", str(int(shares)), h, headers=[start])
        identities = self.find(r"(实际控制人情况1、法人□适用√不适用2、自然人√适用□不适用)")
        if identities:
            page = self.read(identities.page)
            segment = page[identities.start :].split("3、公司不存在")[0]
            names = [Hit(identities.page, identities.start + m.start(1), m[1]) for m in re.finditer(r"姓名([\u4e00-\u9fff·]{2,10}?)国籍", segment)]
            if names:
                self.put("actual_controller", "、".join(h.text for h in names), *names, headers=[identities])
        for key, role in (("controlling_shareholder", "控股股东"), ("actual_controller", "实际控制人")):
            none = self.find(r"(无" + role + r")(?=[,。;])", range(1, min(21, len(self.pdf) + 1)))
            if not none:
                none = self.find(r"本公司(无" + role + r")(?=[。;])")
            if none and key not in self.results:
                self.put(key, none.text, none)
                self.missing(key + "_pledge_ratio", "原文明确无" + role + "，不计算其质押比例。", none, status="not_applicable")

    @staticmethod
    def pledge_amount(state, amount, held):
        if not re.fullmatch(SHARES, held.text) or number(held.text) <= 0:
            return None
        if state.text == "无" and (not amount or amount.text == "-"):
            return state
        if not amount or not re.fullmatch(SHARES, amount.text) or number(amount.text) > number(held.text):
            return None
        if state.text == "质押" or (state.text in ("无", "-", "0", "不适用") and amount.text == "0"):
            return amount
        return None

    def group_pledge(self, metric, owner, rows, heading):
        """Compute a ratio of sums for an explicitly named group with full coverage."""
        members = owner["value"].split("、")
        if any(not name for name in members) or len(set(members)) != len(members):
            return False
        pledges, holdings, states, facts = [], [], [], []
        for name in members:
            matches = [r for r in rows if r["name"] == name]
            who = self.find("(" + re.escape(name) + ")", [owner["page"]])
            if len(matches) != 1 or not who:
                return False
            row = matches[0]
            state, a, b = row["state"], row["qty"], row["held"]
            a = self.pledge_amount(state, a, b)
            if not a:
                return False
            pledges.append(a)
            holdings.append(b)
            states.append(state)
            qty = "0" if a.text == "无" else a.text
            facts.append(dict(name=name, value=f"质押 {qty} 股，持股 {b.text} 股", page=b.page, evidence=self.evidence([a, b, who], [heading, state])))
        inputs = []
        for role, label, sources in (("A", "质押股数合计", pledges), ("B", "期末持股数量合计", holdings)):
            parts = [dict(subject=name, value="0" if h.text == "无" else str(number(h.text)), page=h.page) for name, h in zip(members, sources)]
            inputs.append(
                dict(
                    name=f"{role} · {label}",
                    metric_id=role,
                    value=str(sum(Decimal(c["value"]) for c in parts)),
                    components=parts,
                    unit="股",
                    year=self.year,
                    period=self.period,
                    scope=owner["value"],
                    page=sources[0].page,
                    evidence=self.evidence(sources, [heading, *states]),
                )
            )
        x, y = (Decimal(item["value"]) for item in inputs)
        exact = x * 100 / y
        value = str(exact.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
        expression = f"A ÷ B × 100% = {x:,} ÷ {y:,} × 100% ≈ {value}%"
        self.put(
            metric,
            value,
            *pledges,
            *holdings,
            headers=[heading, *states],
            note="按各实际控制人直接持股汇总后计算。",
            facts=facts,
            calculation=dict(expression=expression, inputs=inputs, decimals=2, exact_result=str(exact)),
        )
        self.results[metric].update(origin="calculated", raw_value=None)
        return True

    def grid_holders(self):
        from rag.evidence.native_tables import shareholder_rows

        heading = self.find(r"(期末持股数量.{0,95}?质押.{0,30}?股份状态数量)")
        if not heading:
            return
        rows = shareholder_rows(self, heading)
        for key in ("controlling_shareholder", "actual_controller"):
            owner = self.results.get(key, {})
            if owner.get("status") != "verified" or owner["value"].startswith("无"):
                continue
            metric = key + "_pledge_ratio"
            identity = self.find("(" + re.escape(clean(owner["value"])) + ")", [owner["page"]])
            matches = [r for r in rows if r["name"] == clean(owner["value"])]
            if len(matches) != 1 or not identity:
                if "、" in owner["value"] and not self.group_pledge(metric, owner, rows, heading):
                    self.missing(metric, "存在多名实际控制人，请逐人核对直接持股及质押数量，缺少任一原数不合并计算。", heading)
                elif metric not in self.results:
                    self.missing(metric, "股东表未唯一匹配该主体的直接持股和质押数，请核对股东全称及直接持股情况。", identity, heading)
                continue
            r = matches[0]
            state, a, b = r["state"], r["qty"], r["held"]
            a = self.pledge_amount(state, a, b)
            if a:
                self.ratio(metric, a, b, ("质押股数", "期末持股数量"), "股", identity, [heading, state])
            elif metric not in self.results:
                self.missing(metric, "无法确认同一股东的质押数量，请核对股份状态和数量列。", state, b, identity)
        auction = self.find(r"(股份.{0,16}(?<!质押\(冻结、)拍卖|(?<!质押\(冻结、)拍卖.{0,16}股份)")
        if len(rows) == 10 and len({r["name"] for r in rows}) == 10 and not auction:
            states = [r["qty"] if r["state"].text == "-" and r["qty"] and r["qty"].text == "0" else r["state"] for r in rows]
            self.put(
                "shareholder_frozen_count", str(sum(s.text in ("冻结", "司法冻结") for s in states)), *states, headers=[heading], note="统计前十名股东表明示冻结、司法冻结的记录，不推断未知状态。"
            )

    def additional_audit(self):
        opinion = self.find(r"审计意见类型(标准的?无保留意见|无保留意见|保留意见|否定意见|无法表示意见)审计报告签署日期")
        if opinion and self.results.get("audit_opinion", {}).get("status") != "not_applicable":
            self.put("audit_opinion", opinion.text, opinion)
        firm = self.find(r"(?:境内会计师事务所名称|审计机构名称|公司聘请的会计师事务所会计师事务所名称)([^。:]{2,42}?会计师事务所(?:\(特殊普通合伙\))?)")
        if not firm:
            return
        firms = self.find(r"原聘任现聘任境内会计师事务所名称(.{2,38}?会计师事务所(?:\(特殊普通合伙\))?)(.{2,38}?会计师事务所(?:\(特殊普通合伙\))?)")
        if firms:
            new = Hit(firms.page, firms.start + len(firms.text), re.match(r".{2,38}?会计师事务所(?:\(特殊普通合伙\))?", self.read(firms.page)[firms.start + len(firms.text) :])[0])
            if new.text != firms.text:
                self.put("auditor_change", "已变更，由" + firms.text + "变更为" + new.text, firms, new)
                return
        same = self.find(r"(当期是否改聘会计师事务所□是[√☑\uf052]否|公司未改聘会计师事务所|(?:续聘|继续聘任)" + re.escape(firm.text) + r"(?:担任|为)(?:本?公司)?" + str(self.year) + r"年度)")
        if same:
            self.put("auditor_change", "未变更，" + firm.text, firm, same)
        elif "auditor_change" not in self.results:
            self.put("auditor_change", firm.text + "（是否变更未明确披露）", firm, note="仅确认机构名称，请核对续聘或改聘公告。")

    def additional_risks(self):
        from rag.evidence.native_tables import restricted_assets

        if "restricted_assets" not in self.results:
            restricted_assets(self)
        no_aging = self.find(r"((?:无|期末不存在)账龄超过(?:1|一)年(?:或逾期)?的重要其他应付款)")
        if no_aging:
            self.put("other_payables_aging", no_aging.text, no_aging)
        aging = self.find(r"(账龄超过一年的其他应付款为人民币[\d,]+元.{0,100}?主要系[^。]{1,90})")
        if aging:
            self.put("other_payables_aging", aging.text, aging)
        from rag.evidence.native_tables import guarantees

        guarantees(self)
        if "external_guarantee" not in self.results:
            na = self.find(r"((?:报告期内履行的及尚未履行完毕的)?重大担保(?:情况)?□适用[√☑\uf052]不适用)")
            if na:
                self.missing("external_guarantee", "重大担保章节勾选不适用，不据此推算担保余额。", na, status="not_applicable")

    def supplemental_disclosures(self):
        # Accept changes only when the year, issuer, capital and shares are
        # explicitly bound. Never fill registered capital from the share count.
        events = []
        for p, text in self.pages.items():
            pattern = str(self.year) + r"年(\d{1,2})月(\d{1,2})日,公司[^。]{0,160}?公司股份总数由[\d,]+股变更为([\d,]+)股,注册资本由[\d,]+元变更为([\d,]+元)"
            for m in re.finditer(pattern, text):
                events.append(((int(m[1]), int(m[2])), Hit(p, m.start(3), m[3]), Hit(p, m.start(4), m[4])))
        if events:
            _, shares, capital = max(events, key=lambda x: x[0])
            self.put("total_share_capital", str(number(shares.text)), shares)
            self.put("registered_capital", capital.text, capital, note="股份变动章节明示的变更后注册资本，请区分工商变更登记日期。")
        if "total_share_capital" not in self.results:
            shares = self.find(r"截至" + str(self.year) + r"年12月31日,本公司注册资本及股本为人民币([\d,]+)\.00元")
            # Require the share movement table to confirm the same quantity in shares.
            if shares:
                table = self.find(r"三、股份总数.{1,85}?(" + re.escape(shares.text) + r")(?:\.00)?100\.00%")
                if table:
                    self.put("total_share_capital", str(number(shares.text)), table, shares)
        if "external_guarantee" not in self.results:
            related = self.find(r"(关联担保情况本公司作为担保方单位:元被担保方担保金额担保起始日担保到期日)")
            if related:
                self.put("external_guarantee", "公司作为担保方，详见关联担保情况表（未据明细推算担保总额）。", related)
        if "other_payables_aging" not in self.results:
            empty = self.find(r"(账龄超过1年或逾期的重要其他应付款单位:元项目期末余额未偿还或结转的原因其他说明:)\d+、")
            if empty:
                self.missing("other_payables_aging", "原表只有表头，未列明金额或原因。请复核该表及附注，空表不推算为零。", empty, status="not_found")
            detail = self.find(r"账龄超过1年的重要其他应付款项目期末余额未偿还或结转的原因(单位\d" + MONEY + r"未达到偿还条件)")
            if detail:
                self.put("other_payables_aging", detail.text, detail)
        if "restricted_assets" not in self.results:
            cash = self.find(str(self.year) + r"年12月31日,(本集团使用权受到限制的货币资金为人民币[\d,]+元)")
            if cash:
                self.put("restricted_assets", cash.text, cash, note="仅确认受限货币资金。")
        if self.financial_only:
            # A standalone financial statement does not necessarily include
            # a listed-company profile or the ranked shareholder disclosures.
            if not self.find(r"(股票代码|证券代码|公司代码)"):
                self.missing("stock_code", "财务报告未匹配证券代码，需核对公司简介。", status="not_found")
            if not self.find(r"(注册地址|公司住所|公司注册地|登记地址)"):
                self.missing("registered_address", "财务报告未找到完整注册地址，不能以注册省份代替。", status="not_found")
            if not self.find(r"(前(?:十|10)名股东|质押、标记|股份质押|股份冻结|司法拍卖)"):
                for metric in ("controlling_shareholder_pledge_ratio", "actual_controller_pledge_ratio", "shareholder_frozen_count"):
                    self.missing(metric, "财务报告未定位持股及质押冻结明细，需补充股东情况表。", status="not_found")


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


def extract_report(binary):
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
        doc.company()
        doc.holders()
        doc.audit()
        doc.risks()
        doc.additional_company()
        doc.additional_audit()
        doc.supplemental_disclosures()
        firm = doc.results.get("auditor_change", {})
        if "未明确披露" in (firm.get("value") or ""):
            firm["partial"] = True
        from rag.evidence.native_tables import closing_shares, aged_payables

        for method in (closing_shares, Report.grid_holders, Report.additional_risks, aged_payables):
            try:
                method(doc)
            except (IndexError, AttributeError, RuntimeError, ValueError) as exc:
                import logging

                logging.getLogger(__name__).warning("native grid unavailable %s %s", method.__name__, type(exc).__name__)
        for row in doc.results.values():
            row["subject"] = doc.results["company_name"]["value"]
        return {
            "version": VERSION,
            "file_hash": hashlib.sha256(binary).hexdigest(),
            "page_count": len(pdf),
            "period": doc.period,
            "indicators": list(doc.results.values()),
        }
