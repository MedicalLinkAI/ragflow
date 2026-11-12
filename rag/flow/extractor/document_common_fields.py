"""Preserve document headers when lab pages are converted to item tables."""

from datetime import datetime
import re


def merge_page_common_fields(pages):
    """Merge only consistent, nonempty facts within one report chunk."""
    merged = {}
    for key in ("dm_age", "dm_gender", "record_date", "report_date"):
        values = set()
        for page in pages:
            value = page.get(key)
            if key == "record_date" and key not in page:
                value = page.get("report_date")
            if value is None or value == "":
                continue
            if key == "dm_age":
                if isinstance(value, bool) or not re.fullmatch(r"\d{1,3}\s*(?:周岁|岁)?", str(value).strip()):
                    continue
                value = int(re.search(r"\d+", str(value)).group())
                if not 0 <= value <= 150:
                    continue
            elif key == "dm_gender":
                value = {"男": "男", "女": "女", "m": "男", "male": "男", "f": "女", "female": "女", "未知": "未知", "不详": "未知"}.get(str(value).strip().lower())
                if value is None:
                    continue
            else:
                try:
                    value = datetime.fromisoformat(str(value).strip()).date().isoformat()
                except ValueError:
                    continue
            values.add(value)
        merged[key] = next(iter(values)) if len(values) == 1 else None
    return merged


def table_header_text(page_text_map):
    """Keep original header lines and page attribution, outside tabular rows."""
    headers = []
    for page, text in sorted(page_text_map.items()):
        in_table = False
        for line in text.splitlines():
            line = re.sub(r"\[BBOX-\d+(?:-R\d+)?\]", "", line).strip()
            if r"\begin{tabular}" in line:
                in_table = True
            elif r"\end{tabular}" in line:
                in_table = False
            elif not in_table and line and re.search(r"年龄|性别|姓名|报告|检验|检测|审核", line):
                headers.append(f"[第{page + 1}页] {line}")
    return "\n".join(headers)
