"""Build source-backed facts; a logical row never replaces its original lines."""

from __future__ import annotations

from collections import Counter, defaultdict
from statistics import median
from decimal import Decimal, InvalidOperation
import hashlib
import re
import unicodedata

MONEY_UNITS = {"元": Decimal(1), "千元": Decimal(1000), "万元": Decimal(10000), "亿元": Decimal(100000000)}
MISSING = {"-", "—", "--", "/", "未披露"}
NOT_APPLICABLE = {"不适用", "N/A", "n/a"}
REPORT_TITLE = re.compile(r"(20\d{2})年?(?:年度|半年度|(?:第?[一二三四1234])?季度)(?:财务)?报告")


def normalize(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or "")))


def label_key(text):
    text = normalize(text)
    text = re.sub(r"^(?:[一二三四五六七八九十百]+[、.]|\d+[、.]|\([一二三四五六七八九十百\d]+\)|其中:|其中|加:|减:)", "", text)
    # Presentation instructions do not change the accounting concept. Other
    # parentheses (e.g. 扣除非经常性损益后) remain semantically significant.
    text = re.sub(r"""\((?:净亏损|亏损|损失)以["'“”‘’]?[-−－]["'“”‘’]?号填列\)$""", "", text)
    return re.sub(r"\((?:人民币)?(?:%|元[/／]股|元|千元|万元|亿元)\)$", "", text)


def numeric(text):
    text = normalize(text).replace("−", "-").replace("－", "-")
    if not text or text in {"-", "—", "--", "不适用", "未披露", "/"}:
        return None
    percent = text.endswith("%")
    if percent:
        text = text[:-1]
    if re.fullmatch(r"\(\d[\d,]*(?:\.\d+)?\)", text):
        text = "-" + text[1:-1]
    if not re.fullmatch(r"[+-]?\d[\d,]*(?:\.\d+)?", text) or len(text) > 100:
        return None
    try:
        value = Decimal(text.replace(",", ""))
        return value if value.is_finite() else None
    except InvalidOperation:
        return None


def center(box):
    return ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)


def rectangle(lines):
    boxes = [x["bbox"] for x in lines]
    return [min(x[0] for x in boxes), min(x[1] for x in boxes), max(x[2] for x in boxes), max(x[3] for x in boxes)]


def region(page, box, **extra):
    return {
        "page_index": page["page_index"],
        "page": page["page_index"] + 1,
        "bbox": [float(x) for x in box],
        "page_width": page["width"],
        "page_height": page["height"],
        "coordinate_space": "display_points",
        **extra,
    }


def report_year(pages):
    years = []
    for page in pages[:5]:
        for line in page.get("lines", []):
            years.extend(int(x) for x in REPORT_TITLE.findall(normalize(line["text"])))
    return Counter(years).most_common(1)[0][0] if years else None


def _groups(lines):
    groups = defaultdict(list)
    fallback = []
    for line in sorted(lines, key=lambda x: (x["bbox"][1], x["bbox"][0])):
        key = line.get("row")
        if key is None:
            cy = center(line["bbox"])[1]
            match = next((i for i, y in enumerate(fallback) if abs(cy - y) <= max(3, (line["bbox"][3] - line["bbox"][1]) * 0.5)), None)
            if match is None:
                match = len(fallback)
                fallback.append(cy)
            key = "geometry:" + str(match)
        groups[key].append(line)
    refined = []
    for group in groups.values():
        anchors = []
        for item in sorted((x for x in group if numeric(x["text"]) is not None), key=lambda x: center(x["bbox"])[1]):
            cy = center(item["bbox"])[1]
            tolerance = max(3, (item["bbox"][3] - item["bbox"][1]) * 0.5)
            if not anchors or abs(cy - median(anchors[-1])) > tolerance:
                anchors.append([])
            anchors[-1].append(cy)
        if len(anchors) < 2:
            refined.append(group)
            continue
        # TSR can place adjacent physical value rows in the same R. Numeric
        # baselines separate them while single-value rows retain wrapped labels.
        centers = [median(a) for a in anchors]
        physical = [[] for _ in centers]
        for item in group:
            physical[min(range(len(centers)), key=lambda i: abs(center(item["bbox"])[1] - centers[i]))].append(item)
        refined.extend(physical)
    return sorted(refined, key=lambda xs: min(x["bbox"][1] for x in xs))


def _period(path, fiscal_year, context):
    text = normalize(" ".join(x["text"] for x in path))
    role = "change" if any(x in text for x in ("增减", "同比", "变动", "增长")) else "actual"
    years = re.findall(r"(?<!\d)(20\d{2})(?!\d)", text)
    year = int(years[-1]) if years else None
    if year is None and fiscal_year:
        if any(x in text for x in ("上期", "上年", "去年", "期初")):
            year = fiscal_year - 1
        elif any(x in text for x in ("本期", "本年", "当期", "期末")):
            year = fiscal_year
    instant = bool(re.search(r"\d{1,2}月\d{1,2}日|年末|期末|期初|余额", text)) or "资产负债表" in context
    return year, "instant" if instant else "duration", role


def _header_path(headers, value):
    # One choice per physical header level; spanning header regions are retained.
    levels = _groups(headers)
    result = []
    cx = center(value["bbox"])[0]
    for level in levels:
        candidates = [x for x in level if x.get("column") is not None and x.get("column") == value.get("column")]
        if not candidates:
            candidates = [x for x in level if x.get("span_bbox") and x["span_bbox"][0] <= cx <= x["span_bbox"][2]]
        if not candidates:
            candidates = sorted(level, key=lambda x: abs(center(x["bbox"])[0] - cx))[:1]
        if candidates:
            result.append(min(candidates, key=lambda x: abs(center(x["bbox"])[0] - cx)))
    return result


def _column_signature(lines, width):
    # Right-aligned numbers have stable right edges even when their digit counts
    # differ. Text centers create spurious columns on real financial statements.
    edges = sorted(x["bbox"][2] / width for x in lines if numeric(x["text"]) is not None and not re.fullmatch(r"\d{1,3}|20\d{2}", normalize(x["text"])))
    groups = []
    for edge in edges:
        if not groups or abs(edge - median(groups[-1])) > 0.015:
            groups.append([])
        groups[-1].append(edge)
    threshold = max(1 if len(edges) <= 4 else 2, max(map(len, groups), default=0) * 0.2)
    return [median(group) for group in groups if len(group) >= threshold]


def _without_note_references(labels, headers, width):
    notes = [h for h in headers if normalize(h["text"]) in {"附注", "附注号", "注释"}]

    def note_reference(line):
        token = normalize(line["text"])
        return re.fullmatch(r"[一二三四五六七八九十百千\d]+(?:[、.\-][一二三四五六七八九十百千\d]+)*", token) and any(
            abs(center(line["bbox"])[0] - center(h["bbox"])[0]) <= max(width * 0.035, h["bbox"][2] - h["bbox"][0]) for h in notes
        )

    return [line for line in labels if not note_reference(line)]


def _statements(page):
    headings = []
    for line in page.get("lines", []):
        match = re.fullmatch(r"[一二三四五六七八九十百0-9()、.]*((?:合并|母公司|公司)(?:资产负债表|利润表|现金流量表))(?:\(续\))?", normalize(line["text"]))
        if match:
            headings.append({**line, "text": match[1]})
    return headings


def _unit(label, path, table):
    value = normalize(label)
    header = normalize("".join(x["text"] for x in path))
    if "%" in header or "百分点" in header:
        return "百分点" if "百分点" in header else "%"
    if "元/股" in value + header:
        return "元/股"
    if label_key(label) in {"基本每股收益", "稀释每股收益"} and table.get("unit") == "元":
        return "元/股"
    if "%" in value:
        return "%"
    explicit = re.search(r"\((?:人民币)?(亿元|万元|千元|元)\)", value + header)
    if explicit:
        return explicit[1]
    return table.get("unit")


def _fact(page, table, labels, values, headers, fiscal_year, context):
    label = "".join(x["text"] for x in sorted(labels, key=lambda x: (x["bbox"][1], x["bbox"][0])))
    raw = "".join(x["text"] for x in sorted(values, key=lambda x: (x["bbox"][1], x["bbox"][0])))
    path = _header_path(headers, values[0]) if headers else []
    year, kind, role = _period(path, fiscal_year, context)
    source_ids = [x["id"] for x in values]
    key = hashlib.sha256((table["id"] + "|" + "|".join(source_ids)).encode()).hexdigest()[:24]
    row_region = region(page, rectangle(labels + values))
    return {
        "id": key,
        "label": label,
        "raw_value": raw,
        "number": numeric(raw),
        "year": year,
        "value_state": "not_applicable" if normalize(raw) in NOT_APPLICABLE else "missing" if normalize(raw) in MISSING else "value",
        "period_kind": kind,
        "period_role": role,
        "scope": table.get("scope") or "report",
        "unit": "%" if normalize(raw).endswith("%") else _unit(label, path, table),
        "currency": table.get("currency"),
        "context": context,
        "column_path": [x["text"] for x in path],
        "evidence": {
            "level": "line",
            "regions": [row_region],
            "value_regions": [region(page, rectangle(values))],
            "label_regions": [region(page, rectangle(labels))],
            "header_regions": [region(x.get("_page", page), x["bbox"]) for x in path],
            "context_regions": table.get("_context_regions", []),
            "value_line_ids": source_ids,
            "label_line_ids": [x["id"] for x in labels],
            "header_line_ids": [x["id"] for x in path],
            "block_regions": [region(page, table["bbox"], block_id=table["id"])],
        },
    }


def _report_currency(pages):
    declarations = []
    for page in pages:
        for line in page.get("lines", []):
            text = normalize(line["text"])
            if re.search(r"(?:编制本财务报表所采用的货币|本财务报表的?列报(?:货币|币种))(?:均)?(?:为|是|采用)人民币", text) or re.search(
                r"除(?:有)?(?:特别|另有)说明外[,，]?(?:均)?以人民币(?:元|千元|万元|亿元)为单位", text
            ):
                declarations.append(region(page, line["bbox"], line_id=line["id"]))
    return declarations


def _column_metric_facts(page, table, lines, fiscal_year, context):
    # This ordinary matrix explicitly labels its rows as reporting-period profit.
    # Other unperiodized matrices are not assigned an assumed current year.
    axis = next((x for x in lines if normalize(x["text"]) == "报告期利润"), None)
    if axis is None or fiscal_year is None:
        return []
    values = [x for x in lines if numeric(x["text"]) is not None and x["bbox"][1] > axis["bbox"][1]]
    if not values:
        return []
    first_y = min(x["bbox"][1] for x in values)
    headers = [x for x in lines if x["bbox"][3] <= first_y and x["bbox"][0] > axis["bbox"][2] and numeric(x["text"]) is None]
    if not headers:
        return []
    bottom = max(x["bbox"][3] for x in headers)
    headers = sorted((x for x in headers if bottom - x["bbox"][3] <= x["bbox"][3] - x["bbox"][1]), key=lambda x: x["bbox"][0])
    if len(headers) < 2:
        return []
    period_lines = [x for x in page.get("lines", []) if any(int(y) == fiscal_year for y in REPORT_TITLE.findall(normalize(x["text"])))]
    table = {**table, "_context_regions": [*table.get("_context_regions", []), region(page, axis["bbox"], line_id=axis["id"]), *(region(page, x["bbox"], line_id=x["id"]) for x in period_lines)]}
    facts = []
    for row in _groups([x for x in lines if x["bbox"][1] >= bottom]):
        numbers = sorted((x for x in row if numeric(x["text"]) is not None), key=lambda x: x["bbox"][0])
        if len(numbers) != len(headers):
            continue
        labels = [x for x in row if x["bbox"][0] < numbers[0]["bbox"][0] and x not in numbers]
        if not labels:
            continue
        for header, value in zip(headers, numbers):
            fact = _fact(page, table, labels, [value], [header], fiscal_year, context)
            fact.update(row_label=fact["label"], label=header["text"], year=fiscal_year, period_kind="duration")
            facts.append(fact)
    return facts


def build_facts(document):
    pages = sorted(document.get("pages", []), key=lambda x: x["page_index"])
    fiscal_year = document.get("report_year") or report_year(pages)
    currency_regions = _report_currency(pages)
    facts, previous = [], None
    active_title, active_scope = "", "report"
    for page in pages:
        lookup = {x["id"]: x for x in page.get("lines", [])}
        # Generic body key/value facts and explicit report-title metadata. These
        # use original lines, never reconstructed numeric offsets or guessed boxes.
        occupied = {key for table in page.get("tables", []) for key in table.get("line_ids", [])}
        body = [x for x in lookup.values() if x["id"] not in occupied]
        statements = sorted(_statements(page), key=lambda x: x["bbox"][1])
        pseudo = {"id": f"body:{page['page_index']}", "bbox": [0, 0, page["width"], page["height"]], "scope": "report"}
        for line in body:
            match = re.match(r"^(.{1,64}?)[：:]\s*(\S.{0,255})$", line["text"].strip())
            if match:
                label = {**line, "text": match[1]}
                value = {**line, "text": match[2]}
                facts.append(_fact(page, {**pseudo, "bbox": line["bbox"]}, [label], [value], [], fiscal_year, "正文"))
        for row in _groups(body):
            row = sorted(row, key=lambda x: x["bbox"][0])
            if len(row) == 2 and len(normalize(row[0]["text"])) <= 30 and row[0]["bbox"][2] < row[1]["bbox"][0]:
                facts.append(_fact(page, {**pseudo, "bbox": rectangle(row)}, row[:1], row[1:], [], fiscal_year, "正文"))
        titles = [x for x in lookup.values() if REPORT_TITLE.search(normalize(x["text"]))]
        bound_titles = [x for x in titles if re.search(r"(?:股份有限公司|有限责任公司|有限公司)$", normalize(x["text"])[: REPORT_TITLE.search(normalize(x["text"])).start()])]
        # Prefer a title explicitly bound to the issuer when a page repeats the
        # report heading. Retain its original line rather than combining boxes.
        for line in bound_titles or titles:
            match = REPORT_TITLE.search(normalize(line["text"]))
            if match and int(match[1]) == fiscal_year:
                facts.append(
                    _fact(page, {**pseudo, "id": f"report-title:{line['id']}", "bbox": line["bbox"]}, [{**line, "text": "报告年度"}], [{**line, "text": match[1]}], [], fiscal_year, "报告标题")
                )
        for source_table in sorted(page.get("tables", []), key=lambda x: x["bbox"][1]):
            table = dict(source_table)
            table["_context_regions"] = [region(page, lookup[key]["bbox"]) for key in table.get("context_line_ids", []) if key in lookup]
            preceding = [x for x in statements if x["bbox"][3] <= table["bbox"][1] + 3]
            if preceding:
                heading = preceding[-1]
                table["title"] = normalize(heading["text"])
                table["scope"] = "consolidated" if table["title"].startswith("合并") else "parent"
                table["_context_regions"].append(region(page, heading["bbox"]))
            title = table.get("title") or ""
            if title:
                active_title = title
            if table.get("scope") in ("consolidated", "parent"):
                active_scope = table["scope"]
            elif "母公司" in title or re.fullmatch(r"公司(?:资产负债表|利润表|现金流量表)(?:\(续\))?", normalize(title)):
                active_scope = "parent"
            elif "合并" in title:
                active_scope = "consolidated"
            table["scope"] = table.get("scope") if table.get("scope") not in (None, "report") else active_scope
            context = " ".join([active_title, title, table.get("caption", "")])
            lines = [lookup[x] for x in table.get("line_ids", []) if x in lookup]
            matrix = _column_metric_facts(page, table, lines, fiscal_year, context)
            if matrix:
                facts.extend(matrix)
                previous = None
                continue
            headers = []
            value_columns = _column_signature(lines, page["width"])
            if previous and previous["page"] == page["page_index"] - 1 and table["bbox"][1] < page["height"] * 0.3:
                columns_match = (
                    value_columns
                    and previous["value_columns"]
                    and len(value_columns) == len(previous["value_columns"])
                    and all(abs(a - b) <= 0.035 for a, b in zip(value_columns, previous["value_columns"]))
                )
                if columns_match and previous["bottom_fraction"] > 0.75 and previous["scope"] == table["scope"] and (not title or title == previous["title"]):
                    headers = previous["headers"]
                    if not table.get("unit"):
                        table["unit"], table["currency"] = previous["unit"], previous["currency"]
                        table["_context_regions"].extend(previous["context_regions"])
            # Continued tables acquire their unit/currency with the carried header.
            if not table.get("currency") and table.get("unit") in MONEY_UNITS and currency_regions and not re.search(r"外币|原币|美元|欧元|港元|港币|日元|韩元|印尼盾|USD|EUR|HKD", context, re.I):
                table["currency"] = "CNY"
                table["_context_regions"].extend(currency_regions)
            header_band = False
            for row in _groups(lines):
                row = sorted(row, key=lambda x: (x["bbox"][0], x["bbox"][1]))
                has_period = any(re.search(r"20\d{2}|本期|上期|本年|上年|期末|期初", normalize(x["text"])) for x in row)
                values = [x for x in row if numeric(x["text"]) is not None or normalize(x["text"]) in MISSING | NOT_APPLICABLE]
                nonnumeric = [x for x in row if x not in values]
                is_period_header = has_period and (
                    not values
                    or all(re.fullmatch(r"20\d{2}", normalize(x["text"])) for x in values)
                    and all(normalize(x["text"]) in {"项目", "指标", "附注", "主要会计数据"} or re.search(r"20\d{2}|本期|上期|本年|上年|期末|期初", normalize(x["text"])) for x in nonnumeric)
                )
                if is_period_header:
                    if not header_band:
                        headers = []
                    headers.extend({**x, "_page": page} for x in row)
                    header_band = True
                    continue
                if header_band and not values and all(normalize(x["text"]) in {"项目", "收入", "成本", "金额", "附注"} for x in row):
                    headers.extend({**x, "_page": page} for x in row)
                    continue
                # Ordinary multi-pair identity tables (label/value/label/value).
                # Require distinct TSR columns and no financial period headers.
                if (
                    not headers
                    and not has_period
                    and len(row) >= 4
                    and len(row) % 2 == 0
                    and all(x.get("column") is not None for x in row)
                    and len({x["column"] for x in row}) == len(row)
                    and all(numeric(row[i]["text"]) is None and len(normalize(row[i]["text"])) <= 30 for i in range(0, len(row), 2))
                ):
                    for i in range(0, len(row), 2):
                        facts.append(_fact(page, table, row[i : i + 1], row[i + 1 : i + 2], [], fiscal_year, context))
                    continue
                if not values:
                    # Text/date fields in key/value tables; section labels alone are ignored.
                    if len(row) >= 2 and not has_period:
                        labels, text_values = row[:1], row[1:]
                        one_value_column = max(x["bbox"][0] for x in text_values) - min(x["bbox"][0] for x in text_values) <= page["width"] * 0.025
                        if one_value_column and labels[0]["bbox"][2] < text_values[0]["bbox"][0]:
                            facts.append(_fact(page, table, labels, text_values, [], fiscal_year, context))
                    continue
                header_band = False
                left_value = min(x["bbox"][0] for x in values)
                labels = [x for x in row if x not in values and x["bbox"][0] < left_value]
                labels = _without_note_references(labels, headers, page["width"])
                if not labels:
                    continue
                for value in values:
                    facts.append(_fact(page, table, labels, [value], headers, fiscal_year, context))
            previous = {
                "page": page["page_index"],
                "headers": headers,
                "scope": table["scope"],
                "title": title or active_title,
                "unit": table.get("unit"),
                "currency": table.get("currency"),
                "context_regions": table["_context_regions"],
                "bottom_fraction": table["bbox"][3] / page["height"],
                "value_columns": value_columns,
            }
        # A statement heading can start at the foot of a page while its table
        # begins on the following page. Preserve that explicit boundary.
        last_bottom = max((t["bbox"][3] for t in page.get("tables", [])), default=0)
        trailing = [x for x in statements if x["bbox"][1] >= last_bottom]
        if trailing:
            active_title = normalize(trailing[-1]["text"])
            active_scope = "consolidated" if active_title.startswith("合并") else "parent"
            previous = None
    company_labels = {"企业名称", "公司名称", "公司的中文名称", "公司中文名称"}
    if pages and not any(label_key(f["label"]) in company_labels for f in facts):
        cover = pages[0]
        titles = [x for x in cover.get("lines", []) if REPORT_TITLE.search(normalize(x["text"]))]
        issuers = [
            x
            for x in cover.get("lines", [])
            if x.get("layout_type") == "title" and re.fullmatch(r".{2,80}(?:股份有限公司|有限责任公司|有限公司)", normalize(x["text"])) and any(x["bbox"][3] <= t["bbox"][1] for t in titles)
        ]
        if len(issuers) == 1:
            line = issuers[0]
            labeled = [f for f in facts if label_key(f["label"]) in {"编制单位", "编制单位名称"} and normalize(f["raw_value"]) == normalize(line["text"])]
            if labeled:
                fact = labeled[0]
                facts.append({**fact, "id": "issuer:" + fact["id"], "label": "企业名称", "context": "编制单位 公司信息"})
                return facts, fiscal_year
            pseudo = {"id": "cover-issuer", "bbox": line["bbox"], "scope": "report"}
            facts.append(_fact(cover, pseudo, [{**line, "text": "企业名称"}], [line], [], fiscal_year, "报告封面 公司信息"))
    return facts, fiscal_year
