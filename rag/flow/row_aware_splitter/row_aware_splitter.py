#
#  Custom Operator: RowAwareSplitter
#  NOT a RAGflow official component — custom extension for MedLinkAI (finance pipeline v1)
#
#  Purpose: Deterministic (non-LLM) chunking that PRESERVES row_positions for table bboxes.
#  The stock Splitter drops row_positions (rag/flow/splitter/splitter.py:124-127 only keeps
#  text + position_tag), so row-level highlight (row_position_int) is lost for table-heavy
#  financial documents. This splitter mirrors the stock token-count merge but tracks
#  row_positions per chunk, so downstream task_executor.py can convert
#  row_positions -> row_position_int.
#
#  Auto-discovered by rag/flow/__init__.py via pkgutil.walk_packages
#
import asyncio
import logging
import random
from functools import partial

from common import settings
from common.misc_utils import get_uuid
from common.token_utils import num_tokens_from_string
from deepdoc.parser.pdf_parser import RAGFlowPdfParser
from rag.flow.base import ProcessBase, ProcessParamBase
from rag.flow.splitter.schema import SplitterFromUpstream
from rag.nlp import concat_img
from rag.utils.base64_image import id2image, image2id


class RowAwareSplitterParam(ProcessParamBase):
    def __init__(self):
        super().__init__()
        self.chunk_token_size = 512
        self.delimiters = ["\n"]
        self.overlapped_percent = 0

    def check(self):
        self.check_empty(self.delimiters, "Delimiters.")
        self.check_positive_integer(self.chunk_token_size, "Chunk token size.")
        self.check_decimal_float(self.overlapped_percent, "Overlapped percentage: [0, 1)")

    def get_input_form(self) -> dict[str, dict]:
        return {}


class RowAwareSplitter(ProcessBase):
    """
    Deterministic row-aware splitter.

    Input:  Parser output (json bboxes with text + position_tag + img_id + row_positions)
    Output: Token-count-merged chunks, each preserving block-level positions and,
            for chunks containing table bboxes, row-level row_positions.

    Each bbox is treated as an atomic unit (never split mid-bbox), matching the stock
    Splitter's merge semantics, so a table's row_positions always map 1:1 to the <tr>
    rows inside its chunk.
    """

    component_name = "RowAwareSplitter"

    async def _invoke(self, **kwargs):
        try:
            from_upstream = SplitterFromUpstream.model_validate(kwargs)
        except Exception as e:
            self.set_output("_ERROR", f"Input error: {str(e)}")
            return

        if from_upstream.output_format != "json":
            self.set_output(
                "_ERROR",
                f"RowAwareSplitter only supports JSON (OCR bbox) input, got: {from_upstream.output_format}",
            )
            return

        self.set_output("output_format", "chunks")
        self.callback(random.randint(1, 5) / 100.0, "Start row-aware split.")

        json_result = from_upstream.json_result or []
        if not json_result:
            self.set_output("chunks", [])
            self.callback(1, "No input bboxes.")
            return

        sections = []
        for o in json_result:
            pos_tag = o.get("position_tag", "")
            # Fallback: table/figure bboxes from Parser have positions but no position_tag.
            # Reconstruct position_tag from positions using the same format as _line_tag().
            if not pos_tag and o.get("positions"):
                p = o["positions"][0]  # [page, x0, x1, top, bottom]
                pos_tag = "@@{}\t{:.1f}\t{:.1f}\t{:.1f}\t{:.1f}##".format(*p)
            sections.append(
                {
                    "text": o.get("text", "") or "",
                    "position_tag": pos_tag,
                    "image": id2image(
                        o.get("img_id"),
                        partial(settings.STORAGE_IMPL.get, tenant_id=self._canvas._tenant_id),
                    ),
                    "row_positions": o.get("row_positions"),
                }
            )

        chunks = self._merge(sections)

        tasks = []
        for d in chunks:
            tasks.append(
                asyncio.create_task(
                    image2id(
                        d,
                        partial(settings.STORAGE_IMPL.put, tenant_id=self._canvas._tenant_id),
                        get_uuid(),
                    )
                )
            )
        try:
            await asyncio.gather(*tasks, return_exceptions=False)
        except Exception as e:
            logging.error(f"[RowAwareSplitter] error saving images: {e}")
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        self.set_output("chunks", chunks)
        self.callback(1, f"RowAwareSplitter done: {len(chunks)} chunks.")

    def _merge(self, sections):
        """Token-count merge mirroring naive_merge_with_images, tracking row_positions."""
        threshold = self._param.chunk_token_size
        chunks = []

        cur_text = ""
        cur_image = None
        cur_rows = []
        cur_tokens = 0

        for sec in sections:
            t = "\n" + sec["text"]
            pos = sec["position_tag"] or ""
            tnum = num_tokens_from_string(t)
            if tnum < 8:
                # Very short section: drop its position tag (noise), same as naive_merge.
                pos = ""

            if not cur_text or cur_tokens > threshold:
                # Start a new chunk.
                if cur_text:
                    self._emit(chunks, self._finalize(cur_text, cur_image, cur_rows))
                if pos and t.find(pos) < 0:
                    t += pos
                cur_text = t
                cur_image = sec["image"]
                cur_rows = list(sec["row_positions"]) if sec["row_positions"] else []
                cur_tokens = tnum
            else:
                if pos and cur_text.find(pos) < 0:
                    t += pos
                cur_text += t
                cur_image = concat_img(cur_image, sec["image"])
                if sec["row_positions"]:
                    cur_rows.extend(sec["row_positions"])
                cur_tokens += tnum

        if cur_text:
            self._emit(chunks, self._finalize(cur_text, cur_image, cur_rows))
        return chunks

    @staticmethod
    def _emit(chunks, chunk):
        if chunk is not None:
            chunks.append(chunk)

    def _finalize(self, merged_text, image, row_positions):
        text = RAGFlowPdfParser.remove_tag(merged_text)
        if not text.strip():
            # Drop empty chunks (same as stock Splitter's `if c.strip()` filter).
            return None
        chunk = {
            "text": text,
            "image": image,
            "positions": [
                [pos[0][-1], *pos[1:]] for pos in RAGFlowPdfParser.extract_positions(merged_text)
            ],
        }
        if row_positions:
            chunk["row_positions"] = row_positions
        return chunk
