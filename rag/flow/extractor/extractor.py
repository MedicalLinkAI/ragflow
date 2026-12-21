#
#  Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
import base64
import asyncio
import json
import logging
import math
import os
import random
import re
from copy import deepcopy
from functools import partial
from io import BytesIO

import xxhash


def strip_markdown_json_fence(text: str) -> str:
    """Strip markdown code fences from LLM JSON output.

    LLMs sometimes wrap JSON in ```json ... ``` despite being told not to.
    This is a deterministic safeguard — prompt is probabilistic.
    """
    if not isinstance(text, str):
        return text
    stripped = text.strip()
    if stripped.startswith("```"):
        # Remove opening fence (```json, ```JSON, or just ```)
        stripped = re.sub(r"^```(?:json|JSON)?\s*\n?", "", stripped)
        # Remove closing fence
        stripped = re.sub(r"\n?```\s*$", "", stripped)
        return stripped.strip()
    return text

from agent.component.llm import LLMParam, LLM
from rag.flow.base import ProcessBase, ProcessParamBase
from rag.prompts.generator import run_toc_from_text
from rag.utils.base64_image import id2image
from common import settings
from rag.flow.extractor import qwen30b_ocr
from rag.flow.extractor import qwen_vl_ocr
from rag.flow.extractor.vl_rate_limit import derived_sub_concurrency, resolve_vl_limit


class ExtractorParam(ProcessParamBase, LLMParam):
    def __init__(self):
        super().__init__()
        self.field_name = ""

    def check(self):
        super().check()
        self.check_empty(self.field_name, "Result Destination")

    def gen_conf(self):
        # Force greedy decoding regardless of DSL settings: structured extraction
        # requires fully deterministic output, so ignore temperatureEnabled switch.
        conf = super().gen_conf()
        conf["temperature"] = 0.0
        return conf


class Extractor(ProcessBase, LLM):
    component_name = "Extractor"

    # chunk 级并发度：同时在飞的 chunk 数上限。坐标定位走 VL 卡、结构化提取走
    # 27B 文本模型，两端实测 6 并发零排队，与 QwenVLParser.PAGE_CONCURRENCY 对齐。
    CHUNK_CONCURRENCY = 4

    def _sys_prompt_and_msg(self, msg, args):
        msg, system_prompt = super()._sys_prompt_and_msg(msg, args)
        common_prompt = getattr(self._canvas, "extractor_common_prompt", "")
        if common_prompt:
            system_prompt = f"{system_prompt}\n\n{common_prompt}"
        return msg, system_prompt

    async def _build_TOC(self, docs):
        self.callback(0.2,message="Start to generate table of content ...")
        docs = sorted(docs, key=lambda d:(
            d.get("page_num_int", 0)[0] if isinstance(d.get("page_num_int", 0), list) else d.get("page_num_int", 0),
            d.get("top_int", 0)[0] if isinstance(d.get("top_int", 0), list) else d.get("top_int", 0)
        ))
        toc = await run_toc_from_text([d["text"] for d in docs], self.chat_mdl)
        logging.info("------------ T O C -------------\n"+json.dumps(toc, ensure_ascii=False, indent='  '))
        ii = 0
        while ii < len(toc):
            try:
                idx = int(toc[ii]["chunk_id"])
                del toc[ii]["chunk_id"]
                toc[ii]["ids"] = [docs[idx]["id"]]
                if ii == len(toc) -1:
                    break
                for jj in range(idx+1, int(toc[ii+1]["chunk_id"])+1):
                    toc[ii]["ids"].append(docs[jj]["id"])
            except Exception as e:
                logging.exception(e)
            ii += 1

        if toc:
            d = deepcopy(docs[-1])
            d["doc_id"] = self._canvas._doc_id
            d["content_with_weight"] = json.dumps(toc, ensure_ascii=False)
            d["toc_kwd"] = "toc"
            d["available_int"] = 0
            d["page_num_int"] = [100000000]
            d["id"] = xxhash.xxh64((d["content_with_weight"] + str(d["doc_id"])).encode("utf-8", "surrogatepass")).hexdigest()
            return d
        return None

    async def _invoke(self, **kwargs):
        self.set_output("output_format", "chunks")
        self.callback(random.randint(1, 5) / 100.0, "Start to generate.")
        inputs = self.get_input_elements()
        chunks = []
        chunks_key = ""
        args = {}
        for k, v in inputs.items():
            args[k] = v["value"]
            if isinstance(args[k], list):
                chunks = deepcopy(args[k])
                chunks_key = k

        if chunks:
            if self._param.field_name == "toc":
                for ck in chunks:
                    ck["doc_id"] = self._canvas._doc_id
                    ck["id"] = xxhash.xxh64((ck["text"] + str(ck["doc_id"])).encode("utf-8")).hexdigest()
                toc =await self._build_TOC(chunks)
                chunks.append(toc)
                self.set_output("chunks", chunks)
                return

            # Read Parser's parse_method from DSL (instead of env var)
            _parser_method = "paddleocr"  # default
            _vl_raw = None
            for _cid, _cpn in self._canvas.components.items():
                _obj = _cpn.get("obj")
                if _obj and getattr(_obj, "component_name", "") in ("Parser", "parser", "OCRParser", "ocr_parser"):
                    _param = getattr(_obj, "_param", None)
                    _setups = getattr(_param, "setups", None) if _param else None
                    _setups = _setups or {}
                    _pdf = _setups.get("pdf", {}) if isinstance(_setups, dict) else {}
                    _pm = _pdf.get("parse_method", "")
                    if _pm:
                        _parser_method = _pm
                    _vl_raw = _pdf.get("vl_global_concurrency")
                    break

            # chunk 级并发：各 chunk 互相独立（各自持有 positions/img_id），
            # 结果原地写回各自的 ck，输出顺序天然与输入一致；信号量限流。
            # 并发度由 DSL vl_global_concurrency 派生（闸值一半）；未配置时保持类默认。
            _chunk_conc = (
                derived_sub_concurrency(resolve_vl_limit(_vl_raw))
                if _vl_raw is not None
                else self.CHUNK_CONCURRENCY
            )
            logging.info(
                f"[vl-rate-limit] chunk concurrency: dsl vl_global_concurrency={_vl_raw!r} -> "
                f"chunk_concurrency={_chunk_conc} (doc={getattr(self._canvas, '_doc_id', '')})"
            )
            sem = asyncio.Semaphore(_chunk_conc)
            done_count = 0

            async def _process_chunk(ck):
                nonlocal done_count
                ck_args = dict(args)
                ck_args[chunks_key] = ck["text"]
                # Pass through upstream business fields so downstream prompts can reference them via {field_name}
                for _fn, _fv in ck.items():
                    if _fn not in ("text", "image", "positions", "img_id", "id", "doc_id", "mom"):
                        ck_args[_fn] = _fv

                # OCR 处理模式选择（由 DSL parse_method 控制，大小写敏感）
                # - parse_method=Qwen/Qwen3-VL-30B-A3B-Instruct-FP8: QwenVLParser 路径，文本已提取，仅做坐标定位
                # - parse_method=paddleocr（默认）: EXTRACTOR_TYPE 控制子路径
                #   - ENABLE_QWEN30B_OCR: qwen3-vl-30b-instruct
                #   - ENABLE_OCR_VL（paddleocr 默认）: qwen-vl-ocr
                #   - ENABLE_NONE: 不做 OCR 处理
                ocr_parser = _parser_method
                extractor_type = "ENABLE_QWEN30B_OCR" if ocr_parser.lower().startswith("paddleocr") else "NONE"

                logging.info(f"extractor ocr_parser={ocr_parser}, extractor_type={extractor_type}, chunk_type={ck.get('type', '')}, chunk_id={ck.get('chunk_id', '')}")

                async with sem:
                    if ocr_parser.startswith("Qwen/Qwen3-VL-30B-A3B-Instruct-FP8"):
                        # QwenVLParser 路径：文本已由 QwenVLParser 提取，仅做 LLM 提取 + 坐标定位
                        classify_raw = ck.get("classify_result_tks", "")
                        classify_data = json.loads(classify_raw) if isinstance(classify_raw, str) and classify_raw else {}
                        rec_type = classify_data.get("type", "")
                        is_lab_report = rec_type == "LabReport"

                        if is_lab_report:
                            await qwen_vl_ocr.process_table(self, ck, ocr_parser)
                        else:
                            await qwen_vl_ocr.process_text(self, ck, ocr_parser)

                    elif extractor_type == "ENABLE_NONE":
                        # 无 OCR：直接用上游 LLM 提取结构化数据
                        msg, sys_prompt = self._sys_prompt_and_msg([], ck_args)
                        msg.insert(0, {"role": "system", "content": sys_prompt})
                        ck[self._param.field_name] = strip_markdown_json_fence(await self._generate_async(msg))
                        # 走上游 LLM 提取
                    elif extractor_type == "ENABLE_QWEN30B_OCR":
                        # 判断类型：LabReport 走 table，其他走 text
                        classify_raw = ck.get("classify_result_tks", "")
                        classify_data = json.loads(classify_raw) if isinstance(classify_raw, str) and classify_raw else {}
                        rec_type = classify_data.get("type", "")
                        is_lab_report = rec_type == "LabReport"

                        if is_lab_report:
                            await qwen30b_ocr.process_table(self, ck, 'Qwen/Qwen3-VL-30B-A3B-Instruct-FP8___OpenAI-API')
                        else:
                            await qwen30b_ocr.process_text(self, ck, 'Qwen/Qwen3-VL-30B-A3B-Instruct-FP8___OpenAI-API')

                # 进度回调：按完成数推进（顺序不确定，但进度单调递增）
                done_count += 1
                self.callback(done_count / len(chunks), f"[Extractor] {done_count}/{len(chunks)} chunks done")

            # gather 按提交顺序收集；任一 chunk 异常原样上抛，与串行版行为一致
            await asyncio.gather(*[_process_chunk(ck) for ck in chunks])
            self.set_output("chunks", chunks)
        else:
            msg, sys_prompt = self._sys_prompt_and_msg([], args)
            msg.insert(0, {"role": "system", "content": sys_prompt})
            self.set_output("chunks", [{self._param.field_name: strip_markdown_json_fence(await self._generate_async(msg))}])

