"""Opt-in DeepDoc evidence output. Legacy PDF parsing remains unchanged.

Coordinates are PDF points on the displayed CropBox (rotation already applied),
matching a normal PDF viewer's rendered page. Every original page is independent.
"""
from __future__ import annotations

import re

from rag.evidence.geometry import normalize_window


def _clip(box, page):
    x0, y0, x1, y1 = map(float, box)
    return [max(0., min(x0, page["width"])), max(0., min(y0, page["height"])),
            max(0., min(x1, page["width"])), max(0., min(y1, page["height"]))]


def _valid(box):
    return box[0] < box[2] and box[1] < box[3]


def parse_evidence_pages(binary: bytes, parse_version: str, page_from=0, page_size=10, zoomin=3, callback=None):
    """Run native OCR/Layout/TSR, exporting evidence BEFORE destructive merges."""
    if zoomin not in (2, 3, 4):
        raise ValueError("supported zoomin values: 2, 3, 4")
    normalized, pages, total = normalize_window(binary, page_from, page_size)
    # Deliberately lazy: schema/geometry tests do not import storage/model SDKs.
    from deepdoc.parser.pdf_parser import RAGFlowPdfParser

    parser = RAGFlowPdfParser()
    parser.__images__(normalized, zoomin=zoomin, callback=callback)
    if len(parser.page_images) != len(pages) or len(parser.boxes) != len(pages):
        raise RuntimeError("DeepDoc page coverage mismatch")
    raw = []
    for local_index, boxes in enumerate(parser.boxes):
        rows = []
        for index, box in enumerate(boxes):
            identifier = f"{parse_version[:20]}:p{pages[local_index]['page_index']}:l{index}"
            box["_evidence_id"] = identifier
            rect = _clip([box["x0"], box["top"], box["x1"], box["bottom"]], pages[local_index])
            if not _valid(rect):
                continue
            rows.append({"id": identifier, "text": box["text"], "bbox": rect,
                         "page_index": pages[local_index]["page_index"], "layout_type": "text",
                         "row": None, "column": None, "source": "deepdoc_native_or_ocr"})
        raw.append(rows)
    parser._layouts_rec(zoomin)
    # Inputs have been normalized to the viewer's orientation. Do not introduce
    # untracked table rotations; OCR text orientation remains available natively.
    parser._table_transformer_job(zoomin, auto_rotate=False)
    raw_lookup = {line["id"]: line for group in raw for line in group}
    for box in parser.boxes:
        line = raw_lookup.get(box.get("_evidence_id"))
        if line is None:
            continue
        local_index = int(box["page_number"]) - 1
        offset = float(parser.page_cum_height[local_index])
        line.update(layout_type=box.get("layout_type") or "text", row=box.get("R"),
                    column=box.get("C"), table_layout=box.get("layoutno"),
                    is_header=box.get("H") is not None)
        if box.get("SP") is not None:
            line["span_bbox"] = _clip([box["H_left"], box["H_top"] - offset,
                                       box["H_right"], box["H_bott"] - offset], pages[local_index])
    for local_index, page in enumerate(pages):
        lines = raw[local_index]
        page["lines"] = lines
        page["tables"] = []
        layouts = [x for x in parser.page_layout[local_index] if x.get("type") == "table"]
        for index, layout in enumerate(layouts):
            rect = _clip([layout["x0"], layout["top"], layout["x1"], layout["bottom"]], page)
            if not _valid(rect):
                continue
            members = [line for line in lines if line.get("layout_type") == "table"
                       and line.get("table_layout") == f"table-{index}"]
            if not members:
                members = [line for line in lines if line.get("layout_type") == "table"
                           and rect[0] <= (line["bbox"][0] + line["bbox"][2]) / 2 <= rect[2]
                           and rect[1] <= (line["bbox"][1] + line["bbox"][3]) / 2 <= rect[3]]
            if not members:
                continue
            candidates = [line for line in lines if line["bbox"][1] < rect[1]
                          and (line["layout_type"] == "title" or re.search(r"(?:合并|母公司).*(?:资产负债表|利润表|现金流量表)", line["text"]))]
            candidates.sort(key=lambda x: x["bbox"][1])
            statement = [x for x in candidates if re.search(r"(?:合并|母公司).*(?:资产负债表|利润表|现金流量表)", x["text"])]
            title = (statement[-1] if statement else candidates[-1])["text"] if candidates else ""
            near = [x for x in lines if rect[1] - 100 <= x["bbox"][1] <= rect[1] + 20]
            captions = " ".join(x["text"] for x in near if re.search(r"单位\s*[:：]|币种\s*[:：]", x["text"]))
            unit = re.search(r"单位\s*[:：]\s*(?:人民币)?\s*(亿元|万元|千元|元)", captions)
            scope = "parent" if "母公司" in title else "consolidated" if "合并" in title else None
            page["tables"].append({"id": f"{parse_version[:20]}:p{page['page_index']}:t{index}",
                                   "bbox": rect, "title": title, "caption": captions,
                                   "scope": scope, "unit": unit[1] if unit else None,
                                   "currency": "CNY" if "人民币" in captions else None,
                                   "context_line_ids": list(dict.fromkeys(
                                       ([statement[-1]["id"]] if statement else [candidates[-1]["id"]] if candidates else [])
                                       + [x["id"] for x in near if re.search(r"单位\s*[:：]|币种\s*[:：]", x["text"])])),
                                   "line_ids": [x["id"] for x in members]})
        page["warnings"] = [] if lines else ["no_text_detected"]
    return {"schema_version": 1, "parse_version": parse_version, "page_count": total, "pages": pages}
