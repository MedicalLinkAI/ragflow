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
    for p in range(heading.page, min(len(doc.pdf), heading.page + 2) + 1):
        for table in grid(doc, p):
            for cells in table:
                words = [c.text for c in cells]
                if not started:
                    started = "期末持股数量" in "".join(words) and "质押" in "".join(words)
                    continue
                if "前十名无限售" in words[0] or "前10名无限售" in words[0]:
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


def restricted_assets(doc):
    """Use the end-of-period carrying value, allowing a table to continue on the next page."""
    title = doc.find(r"(所有权或使用权受(?:到限制的|限)资产(?:√适用□不适用)?单位:(?:人民币)?元(?:币种:人民币)?项目期末(?:期初)?账面余额账面价值受限类型)")
    if not title:
        return
    started = False
    pieces, refs = [], []
    value_x = None
    for p in range(title.page, min(title.page + 3, len(doc.pdf)) + 1):
        for table in grid(doc, p):
            for row in table:
                s = [c.text for c in row]
                if s[:4] == ["账面余额", "账面价值", "受限类型", "受限情况"]:
                    value_x = (row[1].rect[0] + row[1].rect[2]) / 2
                    started = True
                    continue
                if not started or len(s) < 3:
                    continue
                if not row[2].rect[0] <= value_x <= row[2].rect[2]:
                    continue
                if not all(re.fullmatch(r"[\d,]+\.\d{2}", a) for a in s[1:3]):
                    continue
                if s[0] == "合计":
                    total = row[2]
                    # Report explicit totals even if a wrapped or blank cell
                    # prevents a reliable breakdown. Never add the opening column.
                    value = "期末账面价值合计 " + total.text + " 元"
                    if refs and sum(Decimal(c.text.replace(",", "")) for c in refs) == Decimal(total.text.replace(",", "")):
                        value += "，" + "、".join(pieces)
                    else:
                        refs = []
                    doc.put("restricted_assets", value, total, *refs, headers=[title], note="" if refs else "仅确认期末合计，明细请查原表。")
                    return
                if len(s) >= 4 and re.search(r"抵押|质押|冻结|保证金|贴现|其他|受限|监管", s[3]):
                    pieces.append(f"{s[0]} {s[2]} 元（{s[3]}）")
                    refs.append(row[2])
