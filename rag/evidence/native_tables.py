"""Grid recovery for native annual-report tables. No issuer-specific coordinates."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from decimal import Decimal

# PyMuPDF's table finder has process-level working state.
_table_lock = threading.Lock()


@dataclass(frozen=True)
class Cell:
    page: int
    text: str
    rect: tuple


def grid(doc, p):
    import pymupdf as fitz
    from rag.evidence.native_report import clean

    page = doc.pdf[p - 1]
    with _table_lock:
        tables = page.find_tables()
        result = []
        for t in tables.tables:
            if t.col_count < 3:
                continue
            rows = []
            for boxes, strings in zip(t.rows, t.extract()):
                row = []
                for rect, text in zip(boxes.cells, strings):
                    if rect and text and clean(text):
                        row.append(Cell(p, clean(text), tuple(fitz.Rect(rect))))
                if row:
                    rows.append(row)
            result.append(rows)
    return result


def shareholder_rows(doc, heading):
    """Map holdings by the adjacent percentage column, not an offset from pledge."""
    states = {"质押", "无", "冻结", "司法冻结", "标记", "-", "未知", "不适用"}
    started = False
    rows = []
    quantity_x = state_x = None
    for p in range(heading.page, min(len(doc.pdf), heading.page + 2) + 1):
        for table in grid(doc, p):
            header = ""
            for cells in table:
                words = [c.text for c in cells]
                if not started:
                    header = (header + "".join(words))[-270:]
                    started = ("期末持股数量" in header and "质押" in header) or ("质押" in header and "期末持" in header and "股数量" in header and "股份状态" in header)
                    if not started:
                        continue
                if "数量" in words and words.index("数量") > 0:
                    idx = words.index("数量")
                    state, q = cells[idx - 1 : idx + 1]
                    if "股份" in state.text or "状态" in state.text:
                        state_x = (state.rect[0] + state.rect[2]) / 2
                        quantity_x = (q.rect[0] + q.rect[2]) / 2
                if "前十名无限售" in words[0] or "前10名无限售" in words[0] or "上述股东关联关系" in words[0]:
                    return rows
                if len(cells) == 1 and rows and re.fullmatch(r"[\u4e00-\u9fff]{1,20}", words[0]):
                    rows[-1]["name"] += words[0]
                    continue
                for i, word in enumerate(words):
                    if not re.fullmatch(r"\d{1,3}\.\d{1,4}%?", word) or not 0 < Decimal(word.rstrip("%")) <= 100:
                        continue
                    held = i + 1 if word.endswith("%") else i - 1
                    if not 0 < held < len(words) or not re.fullmatch(r"[\d,]+", words[held]):
                        continue
                    # The status is followed by a count (possibly blank) and
                    # sometimes a final shareholder classification.
                    idx = next((j for j in range(max(i, held) + 1, len(words)) if words[j] in states - {"-"}), None)
                    if idx is None and quantity_x is not None and words[-1] == "0" and cells[-1].rect[0] <= quantity_x <= cells[-1].rect[2]:
                        # A missing state has meaning only with an explicit zero under the quantity header.
                        zero = cells[-1]
                        state = next((c for c in cells[:-1] if c.rect[0] <= state_x <= c.rect[2]), None)
                        if state is None or state.text == "-":
                            rows.append(dict(name=words[0], held=cells[held], state=state or zero, qty=zero))
                            break
                    if idx is None and len(words) >= 3 and words[-3:-1] == ["-", "-"]:
                        idx = len(words) - 3
                    if idx is None:
                        continue
                    qty = cells[idx + 1] if idx + 1 < len(cells) and re.fullmatch(r"[\d,]+|-", words[idx + 1]) else None
                    rows.append(dict(name=words[0], held=cells[held], state=cells[idx], qty=qty))
                    break
                if len(rows) == 10:
                    return rows
    return rows


def aligned_rows(table):
    """Some table engines detach a vertically centered label from its amounts."""
    rows = []
    for row in table:
        if rows and len(row) == 1 and len(rows[-1]) > 1:
            label = row[0]
            prev = rows[-1][0]
            if label.rect[2] <= prev.rect[0] + 1 and prev.rect[1] <= (label.rect[1] + label.rect[3]) / 2 <= prev.rect[3] and re.fullmatch(r"[\d,]+\.\d{2}", prev.text):
                rows[-1] = row + rows[-1]
                continue
        rows.append(row)
    return rows


def restricted_assets(doc):
    """Use the end-of-period carrying value, allowing a table to continue on the next page."""
    title = doc.find(r"(所有权或使用权受(?:到限制的|限)资产(?:√适用□不适用)?单位:(?:人民币)?元(?:币种:人民币)?项目期末(?:期初)?(?:账面余额)?账面价值受限(?:类型|(?=受限情况)))")
    unit = None
    if not title:
        title = doc.find(r"(所有权或使用权受(?:到限制的|限)资产项目期末账面余额账面价值受限类型受限情况)")
        if not title:
            return
        unit = doc.find(r"(本财务报表附注除特别注明外,均以人民币元列示)", [title.page])
        if not unit or unit.start >= title.start:
            return
    started = False
    pieces, refs = [], []
    value_x = left = right = None
    compact = False
    for p in range(title.page, min(title.page + 3, len(doc.pdf)) + 1):
        for table in grid(doc, p):
            # Do not let a missing total spill into the next financial note.
            if started and table and any(c.text in ("期末余额", "期初余额", "期末数", "上年年末余额") for c in table[0]):
                return
            if started and not any("账面价值" in c.text or abs(c.rect[0] - left) < 8 and abs(c.rect[2] - right) < 8 for row in table for c in row):
                return
            rows = aligned_rows(table)
            for index, row in enumerate(rows):
                s = [c.text for c in row]
                if s[:2] == ["项目", "期末账面价值"] and len(s) > 2 and s[2].startswith("受限类型"):
                    left, right = row[1].rect[0], row[1].rect[2]
                    value_x = (row[1].rect[0] + row[1].rect[2]) / 2
                    started = compact = True
                    continue
                if "期初账面价值" in s:
                    return
                if len(s) > 3 and s[:2] == ["账面余额", "账面价值"] and s[2] in ("受限类型", "受限") and s[3] in ("受限情况", "受限"):
                    left, right = row[1].rect[0], row[1].rect[2]
                    value_x = (row[1].rect[0] + row[1].rect[2]) / 2
                    started = True
                    continue
                if not started or len(s) < 2:
                    continue
                amount = next((c for c in row[1:] if c.rect[0] <= value_x <= c.rect[2]), None)
                if amount is None or not re.fullmatch(r"[\d,]+\.\d{2}", amount.text):
                    continue
                if s[0] == "合计":
                    total = amount
                    # Report explicit totals even if a wrapped or blank cell
                    # prevents a reliable breakdown. Never add the opening column.
                    value = "期末账面价值合计 " + total.text + " 元"
                    if refs and sum(Decimal(c.text.replace(",", "")) for c in refs) == Decimal(total.text.replace(",", "")):
                        value += "，" + "、".join(pieces)
                    else:
                        refs = []
                    doc.put("restricted_assets", value, total, *refs, headers=[title, unit] if unit else [title], note="" if refs else "仅确认期末合计，明细请查原表。")
                    return
                desc = row.index(amount) + 1
                if desc < len(s) and (compact or re.search(r"抵押|质押|冻结|保证金|贴现|资产转移|其他|受限|监管|法定准备金", s[desc])):
                    label = s[0]
                    if label in ("固定", "无形") and index + 1 < len(rows):
                        continuation = rows[index + 1]
                        if len(continuation) == 1 and continuation[0].text == "资产" and abs(continuation[0].rect[0] - row[0].rect[0]) < 2:
                            label += continuation[0].text
                    pieces.append(f"{label} {amount.text} 元（{s[desc]}）")
                    refs.append(amount)


def aged_payables(doc):
    from rag.evidence.native_report import MONEY, number

    if "other_payables_aging" in doc.results:
        return
    title = doc.find(r"(账龄超过(?:1|一)年(?:或逾期)?的重要其他应付款单位:(?:人民币)?元(?:币种:人民币)?项目期末余额未偿还或结转的原因)")
    if not title:
        return
    body = doc.read(title.page)[title.start + len(title.text) :]
    for table in grid(doc, title.page):
        if len(table) < 2 or [x.text for x in table[0]] != ["项目", "期末余额", "未偿还或结转的原因"]:
            continue
        # Both trade payables and other payables can have the same header on the same page.
        if not body.startswith("".join(c.text for row in table[1:] for c in row)):
            continue
        hits = []
        items = []
        for row in table[1:]:
            if len(row) < 2 or not re.fullmatch(MONEY, row[1].text):
                break
            if row[0].text == "合计":
                if items and sum(number(x.text) for x in hits[1::3]) == number(row[1].text):
                    doc.put("other_payables_aging", "合计 " + row[1].text + " 元，" + "、".join(items), row[1], *hits, headers=[title])
                    return
                break
            if len(row) != 3:
                break
            items.append(f"{row[0].text} {row[1].text} 元（{row[2].text}）")
            hits.extend(row)
    doc.missing("other_payables_aging", "已找到其他应付款账龄表，未能确认期末金额与原因，请核对表内数据及附注。", title, status="not_found")


def closing_shares(doc):
    """Use only the quantity under the closing column of a share movement table."""
    from rag.evidence.native_report import SHARES, number

    existing = doc.results.get("total_share_capital", {})
    if existing.get("value") and not re.search(r"\.\d+", existing.get("raw_value") or ""):
        return
    title = doc.find(r"(单位:股(?:项目)?本次变动前.{0,50}本次变动后)")
    if not title:
        return
    column = None
    for p in range(title.page, min(title.page + 1, len(doc.pdf)) + 1):
        for table in grid(doc, p):
            for index, row in enumerate(table):
                for c in row:
                    if c.text == "本次变动后":
                        column = c.rect[0], c.rect[2]
                if not column:
                    continue
                labels = [row[0]]
                if re.fullmatch(r"(?:三、)?股份总", row[0].text) and index + 1 < len(table):
                    tail = table[index + 1]
                    if len(tail) == 1 and tail[0].text == "数" and abs(tail[0].rect[0] - row[0].rect[0]) < 2:
                        labels.append(tail[0])
                if not re.fullmatch(r"(?:三、)?股份总数", "".join(cell.text for cell in labels)):
                    continue
                closing = [c for c in row[1:] if column[0] <= (c.rect[0] + c.rect[2]) / 2 <= column[1]]
                if len(closing) == 2 and re.fullmatch(SHARES + r"(?:\.0+)?", closing[0].text) and re.fullmatch(r"100(?:\.0+)?%?", closing[1].text):
                    doc.put("total_share_capital", str(int(number(closing[0].text))), closing[0], headers=[title, *labels])
                    return


def guarantees(doc):
    """Bind the combined balance to the unit in the same guarantee section."""
    from rag.evidence.native_report import Hit

    total = doc.find(r"(报告期末(?:实际|全部)担保余额合计\(A4\+B4\+C4\)(?:人民币)?[\d,.]+(?:万元|亿元|元)?(?:实际担保总额|全部担保余额)\(即A4\+B4\+C4\)占公司净资产的比例[\d.]+%)")
    if not total:
        return
    match = re.search(r"\)(?:人民币)?([\d,.]+)(万元|亿元|元)?(?:实际担保总额|全部担保余额).+?比例([\d.]+)%", total.text)
    value, inline, ratio = match.groups()
    unit = Hit(total.page, total.start + match.start(2), inline) if inline else doc.find(r"重大担保.{0,20}?单位:(万元|亿元|元)公司(?:及其子公司对外|对子公司的)担保情况", range(total.page, 0, -1))
    if not unit and total.page > 1:
        unit = doc.find(r"重大担保.{0,20}?单位:(万元|亿元|元)$", range(total.page - 1, max(0, total.page - 6), -1))
    if not unit or (not inline and unit.page == total.page and unit.start > total.start):
        return
    summary = f"期末实际担保余额 {value} {unit.text}，占净资产 {ratio}%"
    hits = [total]
    offset = total.start + len(total.text)
    related = re.match(r"其中:为股东、实际控制人及其关联方提供担保的余额\(D\)([\d,]+(?:\.\d+)?)(?=直接或间接|担保总额|上述)", doc.read(total.page)[offset:])
    if related and (not inline or Decimal(related[1].replace(",", "")) == 0):
        hits.append(Hit(total.page, offset + related.start(1), related[1]))
        summary += f"，其中为股东、实际控制人及其关联方提供担保 {related[1]} {unit.text}"
    doc.put("external_guarantee", summary, *hits, headers=[unit])
