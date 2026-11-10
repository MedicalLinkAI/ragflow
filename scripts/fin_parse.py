#!/usr/bin/env python3
"""
DocFlowAI 金融场景 — DeepDoc 解析适配器（RAGflow 侧解析原语）

职责（边界见 MedLinkAI docs/plans/2026-10-28-001-.../design.md）：
  读入 PDF 路径 → 调 RAGFlowPdfParser.parse_into_bboxes → 清洗文本 → dump 结构化 JSON。

只做「解析原语」，不做任何指标提取 / 业务编排。指标映射在 MedLinkAI 侧完成。

依赖（最小集，见同目录 fin_parse.requirements.txt）：
  parse_into_bboxes 只用 OCR/layout/table 解析，不依赖 RAGflow 的存储/向量库
  （infinity-sdk/datrie、elasticsearch、minio、redis、s3/oss…）与服务 SDK。
  这些依赖经由 common.settings 与 rag.nlp.rag_tokenizer 的顶层 import 才被拖入；
  本脚本在 import DeepDoc 前用轻量 stub 顶替它们，避免为一个解析旁路拉入一整套
  需要 MSVC 编译的依赖。

用法：
  <ragflow>/.venv/Scripts/python.exe scripts/fin_parse.py <pdf_path> [--out out.json]

输出：结构化 JSON（stdout 或 --out），stderr 打印进度。
"""

import argparse
import json
import os
import sys
import tempfile
import types
from pathlib import Path

# 项目根加入 sys.path，保证 `from deepdoc...` 可用
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# 轻量 stub：把 DeepDoc 解析用不到的 RAGflow 存储/向量库层隔离开
# ---------------------------------------------------------------------------
def _stub_module(name):
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


def _install_stubs():
    # (1) infinity 向量库 SDK —— DeepDoc 经 rag.nlp.rag_tokenizer -> infinity.rag_tokenizer
    #     引入。分词只在 __call__（切块）阶段用，parse_into_bboxes 用不到，给最小实现即可。
    _infinity = _stub_module("infinity")
    _infinity.__path__ = []  # 声明为 package，使 import infinity.rag_tokenizer 可解析
    _inf_rt = _stub_module("infinity.rag_tokenizer")
    _infinity.rag_tokenizer = _inf_rt  # 手动注入 sys.modules 不会自动挂父包属性，需显式挂载

    class _RagTokenizer:
        def __init__(self):
            self.tag = lambda *a, **k: ""
            self.freq = lambda *a, **k: 0
            self._tradi2simp = lambda s: s
            self._strQ2B = lambda s: s

        def tokenize(self, line):
            return line

        def fine_grained_tokenize(self, tks):
            return tks

    _inf_rt.RagTokenizer = _RagTokenizer
    _inf_rt.is_chinese = lambda s: any("一" <= c <= "鿿" for c in s)
    _inf_rt.is_number = lambda s: False
    _inf_rt.is_alphabet = lambda s: False
    _inf_rt.naive_qie = lambda t: [t]

    # (2) common.settings —— DeepDoc 解析路径只读 settings.PARALLEL_DEVICES（分词还会读
    #     DOC_ENGINE_INFINITY）。真实 settings 会 eager import 全部存储后端，这里用最小 stub 顶替。
    class _Settings(types.ModuleType):
        PARALLEL_DEVICES = 0
        DOC_ENGINE_INFINITY = False

        def __getattr__(self, name):
            sys.stderr.write(f"[stub] settings.{name} -> None (unexpected access)\n")
            return None

    sys.modules["common.settings"] = _Settings("common.settings")


_install_stubs()


def _clean_box(box: dict, page_offset: int = 0) -> dict:
    """把 DeepDoc 内部 box 转成 JSON 安全、提取器够用的最小结构。

    丢弃不可序列化的 image / ndarray，去掉 text 内的 @@...## 位置标记，
    位置信息用 box["positions"]（页面相对坐标）承载。
    page_offset 用于分块解析：块内页码从 1 起，加偏移得到原始 PDF 页码。
    """
    from deepdoc.parser.pdf_parser import RAGFlowPdfParser

    positions = box.get("positions") or []
    if page_offset:
        # positions 形如 [[page, x0, x1, top, bottom], ...]；分块解析时首元素（页号）
        # 是块内页码（从 1 起），同样加偏移得到原始 PDF 页码，与 row_positions 对齐。
        clean_positions = []
        for pos in positions:
            clean = []
            for idx, v in enumerate(pos):
                if idx == 0 and isinstance(v, (int, float)):
                    clean.append(int(v) + page_offset)
                else:
                    clean.append(v)
            clean_positions.append(clean)
        positions = clean_positions

    out = {
        "page_number": int(box.get("page_number") or 1) + page_offset,
        "layout_type": box.get("layout_type") or "text",
        "text": RAGFlowPdfParser.remove_tag(box.get("text") or ""),
        "positions": positions,
    }
    row_positions = box.get("row_positions")
    if row_positions:
        # row_positions 形如 [[page, x0, x1, top, bottom], ...]，已页面相对；
        # 分块时首元素（页号）同样加偏移
        clean_rows = []
        for row in row_positions:
            clean = []
            for idx, v in enumerate(row):
                if isinstance(v, (int, float)):
                    clean.append(int(v) + (page_offset if idx == 0 else 0))
                else:
                    clean.append(v)
            clean_rows.append(clean)
        out["row_positions"] = clean_rows
    return out


def _write_page_slice(reader, start: int, end: int) -> str:
    """把 PdfReader 的第 [start, end) 页写成临时 PDF，返回其路径。"""
    from pypdf import PdfWriter

    writer = PdfWriter()
    for i in range(start, end):
        writer.add_page(reader.pages[i])
    tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
    tmp.close()
    with open(tmp.name, "wb") as f:
        writer.write(f)
    return tmp.name


# ---------------------------------------------------------------------------
# 定向解析（targeted 模式）：先用 pypdf 直读定位财报页，再只对命中页跑 DeepDoc
# ---------------------------------------------------------------------------
SUMMARY_KEYWORDS = ["主要会计数据", "主要财务指标"]

# 优先用带「合并 / 母公司」前缀的完整报表标题，能精准命中报表正文而避开附注页
# （附注里常散落「资产负债表」字样）。全文无任何前缀命中时，退回裸标题兜底，
# 以兼容非合并报表 / 母公司报表。
STATEMENT_TITLES_PREFIXED = [
    "合并资产负债表", "母公司资产负债表",
    "合并利润表", "母公司利润表",
    "合并现金流量表", "母公司现金流量表",
    "合并所有者权益变动表", "母公司所有者权益变动表",
    "合并股东权益变动表", "母公司股东权益变动表",
]
STATEMENT_TITLES_BARE = [
    "资产负债表", "利润表", "现金流量表", "所有者权益变动表", "股东权益变动表",
]


def _locate_target_pages(reader, lookahead: int = 2) -> list[int]:
    """返回要定向解析的 0-based 页码（升序）。

    规则：
      1. 始终包含第 1 页（身份字段：公司名 / 股票代码 / 报告年度）；
      2. 命中「主要会计数据 / 主要财务指标」的摘要页；
      3. 命中报表标题页（优先合并/母公司前缀，退回裸标题）；
      4. 每个命中页向后并入 lookahead 页，覆盖跨页报表正文。
    """
    texts = []
    for i in range(len(reader.pages)):
        try:
            texts.append(reader.pages[i].extract_text() or "")
        except Exception:
            texts.append("")

    prefixed_hit = any(
        any(k in t for k in STATEMENT_TITLES_PREFIXED) for t in texts
    )
    stmt_kw = STATEMENT_TITLES_PREFIXED if prefixed_hit else STATEMENT_TITLES_BARE

    matched = []
    for i, t in enumerate(texts):
        if any(k in t for k in SUMMARY_KEYWORDS) or any(k in t for k in stmt_kw):
            matched.append(i)

    selected = {0}
    for p in matched:
        for j in range(p, min(p + 1 + lookahead, len(reader.pages))):
            selected.add(j)
    return sorted(selected)


def _contiguous_ranges(pages: list[int]) -> list[tuple[int, int]]:
    """把 0-based 页码列表按连续性合并为 [(start, end), ...]（end 开区间）。"""
    pages = sorted(set(pages))
    if not pages:
        return []
    ranges = []
    start = prev = pages[0]
    for p in pages[1:]:
        if p == prev + 1:
            prev = p
        else:
            ranges.append((start, prev + 1))
            start = prev = p
    ranges.append((start, prev + 1))
    return ranges


def main() -> int:
    ap = argparse.ArgumentParser(description="DocFlowAI DeepDoc parse adapter")
    ap.add_argument("pdf", help="PDF 文件路径")
    ap.add_argument("--out", help="输出 JSON 文件路径（缺省写 stdout）")
    ap.add_argument("--zoomin", type=int, default=2, help="OCR 缩放系数（1=72dpi,2=144dpi,3=216dpi）")
    ap.add_argument("--max-pages", type=int, default=0, help="只解析前 N 页（0=全部）")
    ap.add_argument("--page-chunk", type=int, default=20, help="分块大小：每次只渲染 N 页进内存，避免几百页全量驻留 OOM（<=0 表示不限制）")
    ap.add_argument("--mode", choices=["full", "targeted"], default="full",
                    help="解析模式：full=全量分块解析；targeted=先定位财报页再定向解析（配合 --lookahead）")
    ap.add_argument("--lookahead", type=int, default=2,
                    help="targeted 模式下，命中关键词页后额外向后并入的页数（应对跨页报表）")
    args = ap.parse_args()

    pdf_path = Path(args.pdf)
    if not pdf_path.exists():
        sys.stderr.write(f"PDF not found: {pdf_path}\n")
        return 2

    doc_name = pdf_path.name
    doc_size = pdf_path.stat().st_size

    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    total_pages = len(reader.pages)

    # 计算要解析的页区间（0-based，end 开区间）
    if args.mode == "targeted":
        target_pages = _locate_target_pages(reader, lookahead=args.lookahead)
        if args.max_pages > 0:
            target_pages = target_pages[: args.max_pages]
        ranges = _contiguous_ranges(target_pages)
        sys.stderr.write(
            f"targeted mode: {len(target_pages)} pages selected -> "
            f"{len(ranges)} range(s) {ranges}\n"
        )
    else:
        limit = min(args.max_pages if args.max_pages > 0 else total_pages, total_pages)
        chunk = args.page_chunk if args.page_chunk > 0 else limit
        ranges = [(start, min(start + chunk, limit)) for start in range(0, limit, chunk)]

    pages_parsed = sum(end - start for start, end in ranges)

    sys.stderr.write("Loading DeepDoc parser (OCR/layout/table models)...\n")
    from deepdoc.parser.pdf_parser import RAGFlowPdfParser

    parser = RAGFlowPdfParser()
    sys.stderr.write(f"Parsing {doc_name} ({pages_parsed}/{total_pages} pages, mode={args.mode}) ...\n")

    cleaned: list[dict] = []
    for start, end in ranges:
        slice_path = _write_page_slice(reader, start, end)
        try:
            boxes = parser.parse_into_bboxes(slice_path, zoomin=args.zoomin)
        finally:
            try:
                os.unlink(slice_path)
            except OSError:
                pass
        cleaned.extend(_clean_box(b, page_offset=start) for b in boxes if isinstance(b, dict))
        sys.stderr.write(f"  range pages {start + 1}-{end}: {len(boxes)} boxes\n")

    result = {
        "doc": {
            "name": doc_name,
            "size": doc_size,
            "pages_parsed": pages_parsed,
            "total_pages": total_pages,
            "mode": args.mode,
        },
        "boxes": cleaned,
    }

    payload = json.dumps(result, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8")
        sys.stderr.write(f"Wrote {len(cleaned)} boxes -> {args.out}\n")
    else:
        sys.stdout.write(payload)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
