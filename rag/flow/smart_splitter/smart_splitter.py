#
#  Custom Operator: SmartSplitter
#  NOT a RAGflow official component — custom extension for MedLinkAI Pipeline v3.0
#
#  Purpose: LLM-based semantic splitting + classification in one step.
#  Replaces Splitter + Classify (Extractor) — zero mixed-type chunks.
#
#  Auto-discovered by rag/flow/__init__.py via pkgutil.walk_packages
#
import asyncio
import hashlib
import json
import logging
import math
import random
import re
from copy import deepcopy
from functools import partial
from typing import Any

from agent.component.llm import LLM, LLMParam
from common import settings
from common.misc_utils import get_uuid
from deepdoc.parser.pdf_parser import RAGFlowPdfParser
from rag.flow.base import ProcessBase, ProcessParamBase
from rag.flow.splitter.schema import SplitterFromUpstream
from rag.nlp import concat_img
from rag.utils.base64_image import id2image, image2id


def strip_markdown_json_fence(text: str) -> str:
    """Strip markdown code fences (```json ... ```) from LLM output."""
    if not isinstance(text, str):
        return text
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json|JSON)?\s*\n?", "", stripped)
        stripped = re.sub(r"\n?```\s*$", "", stripped)
        return stripped.strip()
    return text


def _add_row_markers(html_text: str, bbox_idx: int) -> str:
    """在表格 HTML 的每个 <tr> 前插入行号标记 [BBOX-{idx}-R{n}]，供 LLM 引用。

    仅用于构建发给 LLM 的 user_message，不影响最终 chunk content。
    """
    counter = [0]

    def replacer(match):
        rn = counter[0]
        counter[0] += 1
        return f"[BBOX-{bbox_idx}-R{rn}]{match.group(0)}"

    return re.sub(r"<tr>", replacer, html_text, flags=re.IGNORECASE)


def _trim_table_rows(html_text: str, row_start: int, row_end: int) -> str:
    """从表格 HTML 中提取 [row_start, row_end] 范围的 <tr> 行，保留 <table> 包裹。

    同时去掉行号标记 [BBOX-N-Rn]（它们只是给 LLM 看的，不应出现在最终 content 中）。
    """
    # 去掉行号标记
    clean = re.sub(r"\[BBOX-\d+-R\d+\]", "", html_text)

    rows = re.findall(r"<tr>[\s\S]*?</tr>", clean, re.IGNORECASE)
    if not rows:
        return html_text  # 无 <tr>，原样返回

    # 裁剪行范围
    selected = rows[row_start : row_end + 1]
    if not selected:
        return html_text  # 范围无效，原样返回

    # 保留 <caption>（如果有）
    caption = ""
    cap_match = re.search(r"<caption>[\s\S]*?</caption>", clean, re.IGNORECASE)
    if cap_match:
        caption = cap_match.group(0) + "\n"

    return f"<table>\n{caption}" + "\n".join(selected) + "\n</table>"


# ─── Default prompt ──────────────────────────────────────────────
DEFAULT_SMART_SPLIT_PROMPT = ""  # Will be set via DSL sys_prompt

SMART_SPLITTER_EMPTY_SEGMENTS = "SMART_SPLITTER_EMPTY_SEGMENTS"
SMART_SPLITTER_INVALID_JSON = "SMART_SPLITTER_INVALID_JSON"
SMART_SPLITTER_INVALID_TOP_LEVEL = "SMART_SPLITTER_INVALID_TOP_LEVEL"
SMART_SPLITTER_INVALID_SEGMENT_SCHEMA = "SMART_SPLITTER_INVALID_SEGMENT_SCHEMA"
SMART_SPLITTER_ZERO_CHUNKS_AFTER_VALIDATION = "SMART_SPLITTER_ZERO_CHUNKS_AFTER_VALIDATION"
SMART_SPLITTER_INCOMPLETE_COVERAGE = "SMART_SPLITTER_INCOMPLETE_COVERAGE"
# Compatibility alias for code that imported the first hotfix draft constant.
SMART_SPLITTER_INVALID_SEGMENTS = SMART_SPLITTER_INVALID_SEGMENT_SCHEMA
_RECOVERY_INSTRUCTION = """

Your previous response was unusable. Return only a non-empty JSON array. Every
array item must be an object with a non-empty `type` and either integer
`bbox_start`/`bbox_end` fields or a non-empty `first_line`. Do not return an
empty array, prose, markdown, or an object wrapper. When using bbox ranges, every
non-empty input bbox `[BBOX-n]` must be assigned to a segment; do not skip pages,
tables, reports, or small-print results.
""".strip()


class _SegmentResponseError(ValueError):
    def __init__(self, code: str, detail: str, missing_bboxes: list[int] | None = None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.missing_bboxes = missing_bboxes or []


def _coerce_bbox_index(value: Any) -> int | str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            return stripped
    return None


def _bbox_index_as_int(value: int | str) -> int:
    return int(value)


def _response_fingerprint(response: Any) -> tuple[str, int, str]:
    if isinstance(response, str):
        payload = response.encode("utf-8", "replace")
        response_type = "str"
    else:
        payload = repr(response).encode("utf-8", "replace")
        response_type = type(response).__name__
    return response_type, len(payload), hashlib.sha256(payload).hexdigest()[:16]


def _parse_and_validate_segments(llm_response: str, *, section_count: int | None = None) -> list[dict[str, Any]]:
    try:
        segments = json.loads(llm_response)
    except (json.JSONDecodeError, TypeError) as e:
        raise _SegmentResponseError(
            SMART_SPLITTER_INVALID_JSON,
            f"invalid JSON: {e}",
        ) from e

    if not isinstance(segments, list):
        raise _SegmentResponseError(
            SMART_SPLITTER_INVALID_TOP_LEVEL,
            f"expected JSON array, got {type(segments).__name__}",
        )
    if not segments:
        raise _SegmentResponseError(
            SMART_SPLITTER_EMPTY_SEGMENTS,
            "non-empty OCR input produced zero segments",
        )

    normalized_segments = []
    for idx, segment in enumerate(segments):
        if not isinstance(segment, dict):
            raise _SegmentResponseError(
                SMART_SPLITTER_INVALID_SEGMENT_SCHEMA,
                f"segment[{idx}] must be an object, got {type(segment).__name__}",
            )
        if not isinstance(segment.get("type"), str) or not segment["type"].strip():
            raise _SegmentResponseError(
                SMART_SPLITTER_INVALID_SEGMENT_SCHEMA,
                f"segment[{idx}].type must be a non-empty string",
            )
        normalized_segment = dict(segment)
        bbox_start = _coerce_bbox_index(segment.get("bbox_start"))
        bbox_end = _coerce_bbox_index(segment.get("bbox_end"))
        has_bbox_fields = "bbox_start" in segment and "bbox_end" in segment
        has_first_line = isinstance(segment.get("first_line"), str) and bool(segment["first_line"].strip())

        has_bbox_range = has_bbox_fields and bbox_start is not None and bbox_end is not None
        if has_bbox_range:
            start_index = _bbox_index_as_int(bbox_start)
            end_index = _bbox_index_as_int(bbox_end)
            valid_range = 0 <= start_index <= end_index
            if section_count is not None:
                valid_range = valid_range and end_index < section_count
            if valid_range:
                normalized_segment["bbox_start"] = bbox_start
                normalized_segment["bbox_end"] = bbox_end
            elif has_first_line:
                normalized_segment.pop("bbox_start", None)
                normalized_segment.pop("bbox_end", None)
            else:
                raise _SegmentResponseError(
                    SMART_SPLITTER_INVALID_SEGMENT_SCHEMA,
                    f"segment[{idx}] has invalid bbox range [{start_index}, {end_index}] for {section_count or 'unknown'} sections",
                )
        elif has_first_line:
            normalized_segment.pop("bbox_start", None)
            normalized_segment.pop("bbox_end", None)
        else:
            raise _SegmentResponseError(
                SMART_SPLITTER_INVALID_SEGMENT_SCHEMA,
                f"segment[{idx}] must contain integer bbox_start/bbox_end or a non-empty first_line",
            )
        normalized_segments.append(normalized_segment)

    return normalized_segments


def _uncovered_bboxes(
    sections: list[tuple[str, str]],
    segments: list[dict[str, Any]],
    section_row_positions: list[Any] | None = None,
) -> list[int]:
    """Return non-empty bbox indexes that the segment ranges do not cover.

    A bbox is one coverage unit. Table bboxes carrying ``row_positions`` are
    finer-grained: a segment with a valid row range covers only those rows, so
    splitting a table across segments is supported while dropping some of its
    rows is not. Empty OCR bboxes are not required to appear in any segment.
    """
    row_positions = section_row_positions or []
    remaining: dict[int, set[int] | None] = {}
    for idx, (text, _pos_tag) in enumerate(sections):
        clean = (text or "").strip()
        if not clean:
            continue
        rows = row_positions[idx] if idx < len(row_positions) else None
        if rows and "<tr>" in clean.lower():
            remaining[idx] = set(range(len(rows)))
        else:
            remaining[idx] = None

    for segment in segments:
        bbox_start = _coerce_bbox_index(segment.get("bbox_start"))
        bbox_end = _coerce_bbox_index(segment.get("bbox_end"))
        if bbox_start is None or bbox_end is None:
            # first_line segments do not describe a deterministic bbox range.
            continue
        start = _bbox_index_as_int(bbox_start)
        end = _bbox_index_as_int(bbox_end)
        if not (0 <= start <= end < len(sections)):
            continue
        row_start = segment.get("row_start")
        row_end = segment.get("row_end")
        has_valid_row_range = row_start is not None and row_end is not None and isinstance(row_start, int) and isinstance(row_end, int)
        for idx in range(start, end + 1):
            if idx not in remaining:
                continue
            text = sections[idx][0] or ""
            rows = row_positions[idx] if idx < len(row_positions) else None
            if has_valid_row_range and rows and "<tr>" in text.lower():
                selected = set(range(len(rows))[row_start : row_end + 1])
                if selected:
                    current = remaining[idx]
                    if current is None:
                        continue
                    current.difference_update(selected)
                    if not current:
                        remaining.pop(idx)
                    continue
                # _trim_table_rows falls back to the complete table when the
                # requested slice selects no rows.
            remaining.pop(idx, None)

    return sorted(idx for idx, rows in remaining.items() if rows is None or bool(rows))


def _format_bbox_ranges(indexes: list[int]) -> str:
    """Compact sorted bbox indexes into ranges for the recovery instruction."""
    ranges: list[str] = []
    start = previous = indexes[0]
    for idx in indexes[1:]:
        if idx == previous + 1:
            previous = idx
            continue
        ranges.append(f"BBOX-{start}" if start == previous else f"BBOX-{start}..BBOX-{previous}")
        start = previous = idx
    ranges.append(f"BBOX-{start}" if start == previous else f"BBOX-{start}..BBOX-{previous}")
    return ", ".join(ranges)


# ─── bbox inference helpers ──────────────────────────────────────
def _infer_bbox_end(b_start: int, seg_idx: int, segments: list, total: int) -> int:
    """Dynamically infer bbox_end from the next segment's bbox_start."""
    if seg_idx + 1 < len(segments):
        next_seg = segments[seg_idx + 1]
        ns = next_seg.get("bbox_start")
        if isinstance(ns, str):
            try:
                ns = int(ns)
            except (ValueError, TypeError):
                ns = -1
        if isinstance(ns, int) and ns > b_start:
            return min(ns - 1, total - 1)
    return total - 1


def _infer_bbox_start(b_end: int, seg_idx: int, segments: list) -> int:
    """Dynamically infer bbox_start from the previous segment's bbox_end."""
    if seg_idx > 0:
        prev_seg = segments[seg_idx - 1]
        pe = prev_seg.get("bbox_end")
        if isinstance(pe, str):
            try:
                pe = int(pe)
            except (ValueError, TypeError):
                pe = -1
        if isinstance(pe, int) and 0 <= pe < b_end:
            return pe + 1
    return 0


class SmartSplitterParam(ProcessParamBase, LLMParam):
    """SmartSplitter parameters — combines Splitter + LLM (Classify)."""

    def __init__(self):
        super().__init__()
        self.classify_field = "classify_result_tks"

    def check(self):
        super().check()
        self.check_empty(self.classify_field, "Classify field name")

    def gen_conf(self):
        # Force greedy decoding regardless of DSL settings: bbox splitting
        # requires fully deterministic output, so ignore temperatureEnabled switch.
        conf = super().gen_conf()
        conf["temperature"] = 0.0
        logging.info(f"[SmartSplitter] gen_conf: forced deterministic sampling -> {conf}")
        return conf


class SmartSplitter(ProcessBase, LLM):
    """
    LLM-based semantic splitter + classifier for medical documents.

    NOT a RAGflow official component — custom extension for MedLinkAI project.

    Replaces: Splitter (token-counting) + Extractor:Classify (LLM labeling)
    Into:     One operator that does both in a single LLM call.

    Input:  Parser output (json bboxes with text + position_tag + img_id)
    Output: Semantically-split chunks, each with classify_result_tks attached.
            Format is identical to Splitter + Classify combined output.
    """

    component_name = "SmartSplitter"

    async def _invoke(self, **kwargs):
        try:
            from_upstream = SplitterFromUpstream.model_validate(kwargs)
        except Exception as e:
            self.set_output("_ERROR", f"Input error: {str(e)}")
            return

        self.set_output("output_format", "chunks")
        self.callback(random.randint(1, 5) / 100.0, "Start SmartSplitter: semantic split + classify.")

        # ── Step 0: Only handle JSON (OCR bbox) input ──
        if from_upstream.output_format != "json":
            self.set_output("_ERROR", f"SmartSplitter only supports JSON (OCR bbox) input, got: {from_upstream.output_format}")
            return

        json_result = from_upstream.json_result or []
        if not json_result:
            self.set_output("chunks", [])
            self.callback(1, "No input bboxes.")
            return

        # ── Step 1: Build sections from bboxes (same as Splitter) ──
        sections = []  # [(text, position_tag), ...]
        section_images = []
        # ── 增强：收集每个 bbox 的 row_positions（仅表格 bbox 有） ──
        section_row_positions = []
        for o in json_result:
            pos_tag = o.get("position_tag", "")
            # Fallback: table/figure bboxes from Parser have positions but no position_tag.
            # Reconstruct position_tag from positions using the same format as _line_tag().
            if not pos_tag and o.get("positions"):
                p = o["positions"][0]  # [page, x0, x1, top, bottom]
                pos_tag = "@@{}\t{:.1f}\t{:.1f}\t{:.1f}\t{:.1f}##".format(*p)
            sections.append((o.get("text", ""), pos_tag))
            section_images.append(id2image(o.get("img_id"), partial(settings.STORAGE_IMPL.get, tenant_id=self._canvas._tenant_id)))
            section_row_positions.append(o.get("row_positions"))  # ← 增强：透传 row_positions

        self.callback(0.1, f"Loaded {len(sections)} OCR bboxes.")

        # ── Step 2: Concatenate all bbox text into full document text ──
        #    Keep track of each bbox's char range in the full text
        #    ✨ Enhancement: Add bbox index prefix for LLM to reference
        bbox_ranges = []  # [(start_char, end_char), ...] for each bbox
        full_text_parts = []
        char_offset = 0
        for i, (text, _pos_tag) in enumerate(sections):
            clean_text = text.strip()
            if not clean_text:
                bbox_ranges.append((char_offset, char_offset))
                continue
            start = char_offset
            # ✨ Enhancement: Add row markers [BBOX-N-Rn] for table bboxes with row_positions
            display_text = clean_text
            if "<tr>" in clean_text.lower() and section_row_positions[i]:
                display_text = _add_row_markers(clean_text, i)
            # ✨ Add bbox index prefix: [BBOX-0], [BBOX-1], ...
            indexed_text = f"[BBOX-{i}] {display_text}"
            full_text_parts.append(indexed_text)
            char_offset += len(indexed_text) + 1  # +1 for \n separator
            bbox_ranges.append((start, char_offset - 1))  # end is exclusive of \n

        full_text = "\n".join(full_text_parts)
        self.callback(0.15, f"Full document: {len(full_text)} chars, {len(sections)} bboxes.")

        if not full_text.strip():
            self.set_output("chunks", [])
            self.callback(1, "Empty document text.")
            return

        # ── Step 3: Call LLM for semantic splitting + classification ──
        sys_prompt = self._param.sys_prompt
        if not sys_prompt or not sys_prompt.strip():
            self.set_output("_ERROR", "SmartSplitter sys_prompt is empty. Configure it in DSL.")
            return

        msg = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": full_text}]

        self.callback(0.2, "Calling LLM for semantic splitting...")
        # NOTE: Do NOT use response_format={"type": "json_object"} here.
        # vLLM's json_object mode forces output as a single dict, not an array.
        # The prompt already instructs the model to return a JSON array.
        segments = None
        last_segment_error = None
        current_msg = msg
        for attempt in range(2):
            llm_response = await self._generate_async(current_msg)
            llm_response = strip_markdown_json_fence(llm_response)

            self.callback(0.45 + attempt * 0.05, "LLM responded. Parsing segments...")

            # Backend failures already exhausted the LLM client's transport retries.
            # Retrying the same request here would only duplicate that retry policy.
            if isinstance(llm_response, str) and llm_response.startswith("**ERROR**"):
                logging.error(f"[SmartSplitter] LLM backend error: {llm_response[:500]}")
                self.set_output("_ERROR", llm_response)
                return

            try:
                candidate_segments = _parse_and_validate_segments(llm_response, section_count=len(sections))
                nonempty_bboxes = [idx for idx, (text, _pos_tag) in enumerate(sections) if (text or "").strip()]
                # first_line has no declared range, so it cannot prove bbox
                # coverage. Leave that compatibility path unchanged and enforce
                # coverage for deterministic bbox responses only.
                if all("bbox_start" in segment and "bbox_end" in segment for segment in candidate_segments):
                    missing_bboxes = _uncovered_bboxes(sections, candidate_segments, section_row_positions)
                    # Preserve the established ZERO_CHUNKS contract when the
                    # response covers no non-empty OCR text at all (for example
                    # validated metadata that slices only an empty bbox).
                    if missing_bboxes and len(missing_bboxes) < len(nonempty_bboxes):
                        missing_ranges = _format_bbox_ranges(missing_bboxes)
                        detail = f"response covers {len(nonempty_bboxes) - len(missing_bboxes)}/{len(nonempty_bboxes)} non-empty OCR bboxes; missing {len(missing_bboxes)} bboxes: {missing_ranges}"
                        if attempt == 0:
                            raise _SegmentResponseError(
                                SMART_SPLITTER_INCOMPLETE_COVERAGE,
                                detail,
                                missing_bboxes=missing_bboxes,
                            )
                        # Coverage is advisory after the recovery retry: keep the
                        # validated partial result instead of failing the task.
                        logging.warning(
                            "[SmartSplitter] accepting partial LLM response after coverage recovery attempt=2 code=%s detail=%s",
                            SMART_SPLITTER_INCOMPLETE_COVERAGE,
                            detail,
                        )
                segments = candidate_segments
                break
            except _SegmentResponseError as e:
                last_segment_error = e
                response_type, response_size, response_hash = _response_fingerprint(llm_response)
                logging.warning(
                    "[SmartSplitter] unusable LLM response attempt=%s code=%s detail=%s response_type=%s response_bytes=%s response_sha256=%s",
                    attempt + 1,
                    e.code,
                    e.detail,
                    response_type,
                    response_size,
                    response_hash,
                )
                if attempt == 0:
                    self.callback(0.48, f"{e.code}; retrying once with a stricter output instruction.")
                    current_msg = deepcopy(msg)
                    recovery_instruction = _RECOVERY_INSTRUCTION
                    if e.code == SMART_SPLITTER_INCOMPLETE_COVERAGE and e.missing_bboxes:
                        recovery_instruction += (
                            "\n\nCOVERAGE CHECK FAILED. Your previous JSON array left these "
                            f"non-empty OCR bboxes uncovered: {_format_bbox_ranges(e.missing_bboxes)} "
                            f"({len(e.missing_bboxes)} bboxes). Return a complete corrected JSON "
                            "array using integer bbox_start/bbox_end for every segment. Assign "
                            "every original [BBOX-n] from BBOX-0 through "
                            f"BBOX-{len(sections) - 1} to exactly one segment. Do not omit or "
                            "summarize unseen pages, tables, or small-print laboratory results; "
                            "splitting them into more segments is allowed."
                        )
                    current_msg[0]["content"] = f"{current_msg[0]['content']}\n\n{recovery_instruction}"

        if segments is None:
            self.set_output(
                "_ERROR",
                f"{last_segment_error.code}: {last_segment_error.detail} after 1 recovery attempt",
            )
            return

        self.callback(0.55, f"LLM returned {len(segments)} segments. Cutting text...")

        # ── Step 4: Cut by bbox_id (priority) or first_line (fallback) ──
        #    ✨ Enhancement: If LLM returns bbox_start/bbox_end, use direct bbox slicing.
        #    Otherwise, fallback to first_line matching (existing logic).

        chunks = []
        segments_using_bbox = 0
        segments_using_firstline = 0

        for seg_idx, seg in enumerate(segments):
            # ✨ Priority path: bbox_id-based slicing
            if "bbox_start" in seg and "bbox_end" in seg:
                b_start = seg.get("bbox_start")
                b_end = seg.get("bbox_end")

                # 类型转换：如果是字符串，尝试转换为整数
                if isinstance(b_start, str):
                    try:
                        b_start = int(b_start)
                    except (ValueError, TypeError):
                        b_start = -1
                elif not isinstance(b_start, int) or isinstance(b_start, bool):
                    b_start = -1
                if isinstance(b_end, str):
                    try:
                        b_end = int(b_end)
                    except (ValueError, TypeError):
                        b_end = -1
                elif not isinstance(b_end, int) or isinstance(b_end, bool):
                    b_end = -1

                # Validate bbox_id range
                if not isinstance(b_start, int) or not isinstance(b_end, int):
                    logging.warning(f"[SmartSplitter] Segment {seg_idx} has non-integer bbox_id: start={b_start}, end={b_end}, fallback to first_line")
                elif b_start < 0 or b_end < 0 or b_end >= len(sections) or b_start > b_end:
                    # ✨ 增强：bbox_id 无效时，尝试智能推断 bbox 范围
                    first_line = seg.get("first_line", "").strip()
                    doc_type = seg.get("type", "").strip()

                    # 策略1：如果有 first_line，优先使用精确匹配
                    if first_line:
                        for i, (text, _) in enumerate(sections):
                            if first_line in text or text.startswith(first_line[:20]):
                                if b_start < 0:
                                    b_start = i
                                if b_end < 0:
                                    b_end = _infer_bbox_end(i, seg_idx, segments, len(sections))
                                logging.warning(f"[SmartSplitter] Segment {seg_idx} type={doc_type} bbox_id invalid, matched first_line at bbox {i}, inferred range: [{b_start}, {b_end}]")
                                break

                    # 策略2：如果b_start有效但b_end无效，或反之，尝试推断
                    if b_start >= 0 and b_end < 0:
                        # b_start有效，从下一个segment推断b_end
                        b_end = _infer_bbox_end(b_start, seg_idx, segments, len(sections))
                        logging.warning(f"[SmartSplitter] Segment {seg_idx} type={doc_type}, bbox_start={b_start} valid but bbox_end=-1, inferred bbox_end={b_end}")
                    elif b_end >= 0 and b_start < 0:
                        # b_end有效，从上一个segment反向推断b_start
                        b_start = _infer_bbox_start(b_end, seg_idx, segments)
                        logging.warning(f"[SmartSplitter] Segment {seg_idx} type={doc_type}, bbox_end={b_end} valid but bbox_start=-1, inferred bbox_start={b_start}")

                    # 如果仍然无法修正，记录警告
                    if b_start < 0 or b_end < 0:
                        logging.warning(f"[SmartSplitter] Segment {seg_idx} type={doc_type} bbox_id invalid [{b_start}, {b_end}], no match found, fallback to first_line path")

                # 再次验证修正后的范围（增强：bbox_end 越界时截断容错，不丢弃整个 segment）
                if b_end >= len(sections) and 0 <= b_start < len(sections):
                    # LLM 返回的 bbox_end 可能超出最后一个 section 索引（如长文本末页），截断而非丢弃
                    logging.warning(f"[SmartSplitter] Segment {seg_idx} type={seg.get('type', '?')} bbox_end={b_end} out of range (len(sections)={len(sections)}), truncated to {len(sections) - 1}")
                    b_end = len(sections) - 1

                if not (0 <= b_start <= b_end < len(sections)):
                    # 仍然无效，走 fallback
                    continue

                # ✅ Valid bbox_id range — direct slicing
                chunk_text_parts = []
                chunk_position_tags = []
                chunk_images = []

                # ── 增强：读取 LLM 返回的行范围（二级索引，可选） ──
                row_start = seg.get("row_start")
                row_end = seg.get("row_end")
                has_valid_row_range = row_start is not None and row_end is not None and isinstance(row_start, int) and isinstance(row_end, int)

                for i in range(b_start, b_end + 1):
                    text, pos_tag = sections[i]
                    clean = text.strip()
                    if not clean:
                        if pos_tag:
                            chunk_position_tags.append(pos_tag)
                        continue

                    # ── 增强：表格 bbox + 有效行范围 → 按行裁剪 content ──
                    if has_valid_row_range and "<tr>" in clean.lower() and section_row_positions[i]:
                        trimmed = _trim_table_rows(clean, row_start, row_end)
                        chunk_text_parts.append(trimmed)
                    else:
                        chunk_text_parts.append(clean)

                    if pos_tag:
                        chunk_position_tags.append(pos_tag)
                    if section_images[i] is not None:
                        chunk_images.append(section_images[i].copy())

                chunk_text = "\n".join(chunk_text_parts)
                if not chunk_text.strip():
                    logging.warning(
                        "[SmartSplitter] Segment %s resolved to an empty bbox slice [%s, %s]; skipped",
                        seg_idx,
                        b_start,
                        b_end,
                    )
                    continue

                # Build position-tagged text
                tagged_parts = []
                for i in range(b_start, b_end + 1):
                    text, pos_tag = sections[i]
                    if text.strip():
                        tagged_parts.append(f"{pos_tag}{text.strip()}")
                tagged_text = "\n".join(tagged_parts)

                # Extract positions
                positions = [[pos[0][-1], *pos[1:]] for pos in RAGFlowPdfParser.extract_positions(tagged_text)]

                # ── 增强：将多行 OCR block 拆分为子位置 ──
                # V4 PaddleOCR 可能将多个物理行合并为一个 block，
                # 导致多行 content 共享同一个粗粒度 position。
                # 按文本长度比例分配 block 的 bbox 高度，使 positions 与 text_lines 1:1 对齐。
                # 原理：字符数越多的行在 PDF 中占据越多的物理垂直空间（自动换行），
                # 因此用字符数作为权重来分配高度，比等分更准确。
                expanded_positions = []
                expansion_applied = False
                for part_idx, part in enumerate(chunk_text_parts):
                    sub_lines = part.split("\n")
                    n_lines = len(sub_lines)
                    if part_idx >= len(positions):
                        pos_to_use = positions[-1] if positions else [1, 0, 0, 0, 0]
                        for _ in range(n_lines):
                            expanded_positions.append(list(pos_to_use))
                    elif n_lines <= 1:
                        expanded_positions.append(positions[part_idx])
                    else:
                        orig = positions[part_idx]
                        page, x0, x1, top, bottom = orig[0], orig[1], orig[2], orig[3], orig[4]
                        total_h = bottom - top
                        if total_h <= 0:
                            for _ in range(n_lines):
                                expanded_positions.append(list(orig))
                        else:
                            # 按字符数比例分配高度（空行最小权重 1）
                            char_weights = [max(len(sl.strip()), 1) for sl in sub_lines]
                            total_weight = sum(char_weights)
                            current_top = float(top)
                            for li in range(n_lines):
                                proportion = char_weights[li] / total_weight
                                sub_h = total_h * proportion
                                sub_top = round(current_top)
                                sub_bottom = round(current_top + sub_h)
                                expanded_positions.append([page, x0, x1, sub_top, sub_bottom])
                                current_top += sub_h
                        expansion_applied = True
                if expansion_applied:
                    logging.info(f"[SmartSplitter] position expansion: {len(positions)} blocks → {len(expanded_positions)} sub-positions")
                positions = expanded_positions

                # ── 构建 position_line_map（兼容保留） ──
                # 展开后 positions 与 text_lines 通常已 1:1 对齐，
                # position_line_map 不会被存储（条件 len(text_lines)!=len(positions) 为 false）。
                # 保留此逻辑作为边界情况的安全网。
                position_line_map = []
                for part_idx, part in enumerate(chunk_text_parts):
                    part_lines = part.split("\n")
                    for _ in part_lines:
                        position_line_map.append(part_idx)
                # 裁剪到 positions 长度范围内（防止越界）
                if positions:
                    position_line_map = [min(v, len(positions) - 1) for v in position_line_map]

                # Merge images
                merged_image = None
                for img in chunk_images:
                    merged_image = concat_img(merged_image, img)

                # ── 增强：按 row_start/row_end 裁剪 row_positions（二级索引） ──
                chunk_row_positions = []
                for i in range(b_start, b_end + 1):
                    rp = section_row_positions[i]
                    if not rp:
                        continue

                    if has_valid_row_range:
                        # 二级索引模式：只取 [row_start, row_end] 范围内的行
                        if 0 <= row_start <= row_end < len(rp):
                            chunk_row_positions.extend(rp[row_start : row_end + 1])
                        else:
                            # row 索引越界 → 降级：给全部
                            logging.warning(f"[SmartSplitter] Segment {seg_idx} row range [{row_start},{row_end}] out of bounds (total {len(rp)} rows), fallback to full row_positions")
                            chunk_row_positions.extend(rp)
                    else:
                        # 无二级索引 → 现有行为：全部给
                        chunk_row_positions.extend(rp)

                # Build chunk (same format as first_line path)
                chunk = {
                    "text": chunk_text,
                    "image": merged_image,
                    "positions": positions,
                    self._param.classify_field: json.dumps(seg, ensure_ascii=False),
                }
                if chunk_row_positions:
                    chunk["row_positions"] = chunk_row_positions
                    # ── DIAG-LOG-3: SmartSplitter chunk 输出 ──
                    logging.info(f"[DIAG-SPLITTER] chunk row_positions len={len(chunk_row_positions)} row[0]={chunk_row_positions[0]} row[-1]={chunk_row_positions[-1]}")
                # 当 lines 和 positions 不对齐时，加入映射字段
                text_lines = chunk_text.split("\n")
                if len(text_lines) != len(positions) and position_line_map:
                    chunk["position_line_map"] = position_line_map

                chunks.append(chunk)
                segments_using_bbox += 1
                continue  # Skip fallback

            # ── Fallback path: first_line matching (existing logic) ──
            segments_using_firstline += 1
            # (existing first_line matching code will be preserved below)

        # If all segments used bbox_id, skip the old first_line matching logic
        if segments_using_bbox == len(segments):
            self.callback(0.8, f"All {len(segments)} segments used bbox_id slicing. Saving images...")

            # Save images
            tasks = []
            for d in chunks:
                tasks.append(asyncio.create_task(image2id(d, partial(settings.STORAGE_IMPL.put, tenant_id=self._canvas._tenant_id), get_uuid())))
            try:
                await asyncio.gather(*tasks, return_exceptions=False)
            except Exception as e:
                logging.error(f"[SmartSplitter] Error saving images: {e}")
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

            self.set_output("chunks", chunks)

            # Log summary
            type_counts = {}
            for ck in chunks:
                try:
                    t = json.loads(ck[self._param.classify_field]).get("type", "?")
                except Exception:
                    t = "?"
                type_counts[t] = type_counts.get(t, 0) + 1

            summary = f"SmartSplitter done: {len(chunks)} chunks from {len(segments)} LLM segments (all bbox_id). Types: {type_counts}"
            logging.info(f"[SmartSplitter] {summary}")
            self.callback(1, summary)
            return

        # Otherwise, process segments that need first_line matching
        self.callback(0.6, f"{segments_using_bbox} segments used bbox_id, {segments_using_firstline} need first_line matching...")

        # ── Step 4 (original): Cut full_text by first_line anchors (sequential find) ──
        #    Enhanced matching: exact → strip-space → progressive shorten → backtrack
        def _normalize_for_search(s: str) -> str:
            """Remove spaces/punctuation for fuzzy matching."""
            return re.sub(r"[\s\u3000\-—.．。·、,，:：;；\(\)（）\[\]【】]", "", s)

        def _find_normalized(text: str, needle: str, start: int) -> int:
            """Find needle in text, ignoring whitespace/punctuation differences."""
            norm_needle = _normalize_for_search(needle)
            if not norm_needle:
                return -1
            # Character-by-character normalized search
            i = start
            while i <= len(text) - 1:
                j = i  # position in original text
                k = 0  # position in norm_needle
                while j < len(text) and k < len(norm_needle):
                    ch = text[j]
                    if re.match(r"[\s\u3000\-—.．。·、,，:：;；\(\)（）\[\]【】]", ch):
                        j += 1
                        continue
                    if ch == norm_needle[k]:
                        k += 1
                        j += 1
                    else:
                        break
                if k == len(norm_needle):
                    return i
                i += 1
            return -1

        cut_points = []  # [(start_char, segment_data), ...]
        search_from = 0
        for seg_idx, seg in enumerate(segments):
            # Skip segments that already used bbox_id
            if "bbox_start" in seg and "bbox_end" in seg:
                b_start = seg.get("bbox_start")
                b_end = seg.get("bbox_end")
                if isinstance(b_start, int) and isinstance(b_end, int) and 0 <= b_start <= b_end < len(sections):
                    continue  # Already processed in priority path

            first_line = seg.get("first_line", "").strip()
            if not first_line:
                logging.warning(f"[SmartSplitter] Segment {seg_idx} missing first_line: {seg}")
                continue

            pos = -1

            # Strategy 1: Exact match
            pos = full_text.find(first_line, search_from)

            # Strategy 2: Normalized match (ignore spaces/punctuation)
            if pos < 0:
                pos = _find_normalized(full_text, first_line, search_from)
                if pos >= 0:
                    logging.info(f"[SmartSplitter] Normalized match for '{first_line[:30]}' at pos={pos}")

            # Strategy 3: Progressive shortening (try first 20, 12, 8 chars)
            if pos < 0:
                for try_len in [20, 12, 8]:
                    short = first_line[:try_len]
                    pos = full_text.find(short, search_from)
                    if pos >= 0:
                        logging.info(f"[SmartSplitter] Short match ({try_len} chars) for '{short}' at pos={pos}")
                        break
                    # Also try normalized short
                    pos = _find_normalized(full_text, short, search_from)
                    if pos >= 0:
                        logging.info(f"[SmartSplitter] Norm-short match ({try_len}) for '{short}' at pos={pos}")
                        break

            # Strategy 4: Search from beginning (in case search_from is too far ahead)
            if pos < 0 and search_from > 0:
                pos = full_text.find(first_line, 0)
                if pos < 0:
                    pos = _find_normalized(full_text, first_line, 0)
                if pos >= 0:
                    logging.info(f"[SmartSplitter] Backtrack match for '{first_line[:30]}' at pos={pos}")

            if pos < 0:
                logging.warning(f"[SmartSplitter] Cannot locate segment {seg_idx} first_line='{first_line[:40]}' — skipped")
                continue

            cut_points.append((pos, seg))
            search_from = pos + 1

        if not cut_points:
            # If some segments were already processed via bbox_id, that's OK
            if chunks:
                logging.info(f"[SmartSplitter] No first_line segments located, but {len(chunks)} chunks already created via bbox_id.")
            else:
                logging.error("[SmartSplitter] No segments could be located in text!")
                self.set_output(
                    "_ERROR",
                    f"{SMART_SPLITTER_ZERO_CHUNKS_AFTER_VALIDATION}: no validated segment could be located in document text",
                )
                return

        # Debug: log final cut_points for diagnostics
        for i, (p, s) in enumerate(cut_points):
            logging.info(f"[SmartSplitter] cut_point[{i}]: pos={p}, type={s.get('type', '?')}, dates={s.get('encounter_dates', [])}, first_line='{s.get('first_line', '')[:30]}'")

        # ── Step 5: Extract text slices and assign bboxes/positions ──
        cks = []
        for idx, (start_char, seg_data) in enumerate(cut_points):
            # End = next segment start, or end of text
            if idx + 1 < len(cut_points):
                end_char = cut_points[idx + 1][0]
            else:
                end_char = len(full_text)

            chunk_text = full_text[start_char:end_char].strip()
            if not chunk_text:
                continue

            # Find which bboxes fall in [start_char, end_char)
            chunk_position_tags = []
            chunk_images = []
            for bi, (b_start, b_end) in enumerate(bbox_ranges):
                # bbox overlaps with chunk range
                if b_end > start_char and b_start < end_char:
                    _text, pos_tag = sections[bi]
                    if pos_tag:
                        chunk_position_tags.append(pos_tag)
                    if section_images[bi] is not None:
                        # CRITICAL: .copy() to avoid shared PIL Image reference across chunks.
                        # Without copy(), concurrent image2id threads would race on the same
                        # Image object's lazy-loaded fp, causing 'NoneType' has no attribute 'read'.
                        # See: JpegImagePlugin.load() sets self.fp = None after reading.
                        chunk_images.append(section_images[bi].copy())

            # Build position-tagged text (same format as naive_merge_with_images output)
            # Reconstruct text with position tags for RAGFlowPdfParser.extract_positions
            tagged_parts = []
            for bi, (b_start, b_end) in enumerate(bbox_ranges):
                if b_end > start_char and b_start < end_char:
                    _text, pos_tag = sections[bi]
                    if _text.strip():
                        tagged_parts.append(f"{pos_tag}{_text.strip()}")

            tagged_text = "\n".join(tagged_parts)

            # Extract positions using RAGFlow's standard method
            positions = [[pos[0][-1], *pos[1:]] for pos in RAGFlowPdfParser.extract_positions(tagged_text)]

            # Merge images — use concat_img (same as native Splitter's naive_merge_with_images)
            merged_image = None
            for img in chunk_images:
                merged_image = concat_img(merged_image, img)

            # Build classify_result_tks (same format as Extractor:Classify output)
            classify_data = {
                "type": seg_data.get("type", "Other"),
                "encounter_dates": seg_data.get("encounter_dates", []),
                "department": seg_data.get("department"),
                "record_count": seg_data.get("record_count", 1),
            }

            ck = {
                "text": chunk_text,
                "image": merged_image,
                "positions": positions,
                self._param.classify_field: json.dumps(classify_data, ensure_ascii=False),
            }

            # ── 增强：透传 row_positions（仅含表格 section 的 chunk 才有） ──
            # row_positions[i] 坐标对应 content 中第 i 个 <tr>
            # 精确裁剪：部分重叠时只取 chunk 文本范围内的 <tr> 对应坐标
            chunk_row_positions = []
            for bi, (b_start, b_end) in enumerate(bbox_ranges):
                if b_end > start_char and b_start < end_char:
                    if section_row_positions[bi]:
                        # Fast path: bbox 完全在 chunk 内 → 全部保留
                        if b_start >= start_char and b_end <= end_char:
                            chunk_row_positions.extend(section_row_positions[bi])
                        else:
                            # Partial overlap: 只取重叠区间内的 <tr> 坐标
                            bbox_text = full_text[b_start:b_end]
                            ov_start = max(b_start, start_char) - b_start
                            ov_end = min(b_end, end_char) - b_start
                            ov_text = bbox_text[ov_start:ov_end]
                            tr_in_ov = ov_text.lower().count("<tr")
                            if tr_in_ov > 0:
                                tr_before = bbox_text[:ov_start].lower().count("<tr")
                                chunk_row_positions.extend(section_row_positions[bi][tr_before : tr_before + tr_in_ov])
            if chunk_row_positions:
                ck["row_positions"] = chunk_row_positions
                # ── DIAG-LOG-3b: SmartSplitter first_line path 输出 ──
                logging.info(f"[DIAG-SPLITTER-FL] chunk row_positions len={len(chunk_row_positions)} row[0]={chunk_row_positions[0]} row[-1]={chunk_row_positions[-1]}")

            cks.append(ck)

        # ✨ Merge chunks from bbox_id path and first_line path
        all_chunks = chunks + cks  # bbox_id chunks first, then first_line chunks

        if not all_chunks:
            self.set_output(
                "_ERROR",
                f"{SMART_SPLITTER_ZERO_CHUNKS_AFTER_VALIDATION}: valid segment metadata produced zero chunks",
            )
            return

        self.callback(0.8, f"Built {len(all_chunks)} chunks ({len(chunks)} from bbox_id, {len(cks)} from first_line). Saving images...")

        # ── Step 6: Save images to storage (same as Splitter) ──
        tasks = []
        for d in all_chunks:
            tasks.append(asyncio.create_task(image2id(d, partial(settings.STORAGE_IMPL.put, tenant_id=self._canvas._tenant_id), get_uuid())))
        try:
            await asyncio.gather(*tasks, return_exceptions=False)
        except Exception as e:
            logging.error(f"[SmartSplitter] Error saving images: {e}")
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        self.set_output("chunks", all_chunks)

        # Log summary
        type_counts = {}
        for ck in all_chunks:
            try:
                t = json.loads(ck[self._param.classify_field]).get("type", "?")
            except Exception:
                t = "?"
            type_counts[t] = type_counts.get(t, 0) + 1

        summary = f"SmartSplitter done: {len(all_chunks)} chunks from {len(segments)} LLM segments ({len(chunks)} bbox_id, {len(cks)} first_line). Types: {type_counts}"
        logging.info(f"[SmartSplitter] {summary}")
        self.callback(1, summary)
