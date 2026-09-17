#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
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
#
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

warnings.filterwarnings(
    "ignore",
    message="pkg_resources is deprecated as an API.*",
    category=UserWarning,
)
warnings.filterwarnings(
    "ignore",
    message="Tensorflow not installed; ParametricUMAP will be unavailable",
    category=ImportWarning,
)

from rag.flow.smart_splitter import smart_splitter as smart_splitter_module


def _make_splitter(llm_responses):
    splitter = smart_splitter_module.SmartSplitter.__new__(smart_splitter_module.SmartSplitter)
    splitter._canvas = SimpleNamespace(_tenant_id="tenant-1")
    splitter._param = SimpleNamespace(
        sys_prompt="Return a JSON array.",
        classify_field="classify_result_tks",
        outputs={},
    )
    splitter._id = "smart-splitter-test"
    splitter.callback = lambda *args, **kwargs: None
    splitter._generate_async = AsyncMock(side_effect=llm_responses)
    return splitter


@pytest.mark.parametrize(
    ("response", "error_code", "detail"),
    [
        ("not-json", "SMART_SPLITTER_INVALID_JSON", "invalid JSON"),
        ("{}", "SMART_SPLITTER_INVALID_TOP_LEVEL", "expected JSON array"),
        ("[{}]", "SMART_SPLITTER_INVALID_SEGMENT_SCHEMA", "segment[0].type"),
        ('[{"type":"AdmissionRecord"}]', "SMART_SPLITTER_INVALID_SEGMENT_SCHEMA", "bbox_start/bbox_end"),
        (
            '[{"type":"AdmissionRecord","bbox_start":null,"bbox_end":null}]',
            "SMART_SPLITTER_INVALID_SEGMENT_SCHEMA",
            "integer bbox_start/bbox_end",
        ),
        (
            '[{"type":"AdmissionRecord","bbox_start":true,"bbox_end":false}]',
            "SMART_SPLITTER_INVALID_SEGMENT_SCHEMA",
            "integer bbox_start/bbox_end",
        ),
    ],
)
def test_segment_response_requires_array_and_minimum_segment_schema(response, error_code, detail):
    with pytest.raises(smart_splitter_module._SegmentResponseError) as exc_info:
        smart_splitter_module._parse_and_validate_segments(response)
    assert exc_info.value.code == error_code
    assert detail in str(exc_info.value)


def test_segment_response_accepts_integer_like_bbox_strings_for_backward_compatibility():
    segments = smart_splitter_module._parse_and_validate_segments(
        '[{"type":"AdmissionRecord","bbox_start":"0","bbox_end":"1"}]'
    )

    assert segments[0]["bbox_start"] == "0"


def test_segment_response_normalizes_integral_float_bbox_values():
    segments = smart_splitter_module._parse_and_validate_segments(
        '[{"type":"AdmissionRecord","bbox_start":0.0,"bbox_end":1.0}]',
        section_count=2,
    )

    assert segments[0]["bbox_start"] == 0
    assert segments[0]["bbox_end"] == 1


@pytest.mark.parametrize(
    "response",
    [
        '[{"type":"AdmissionRecord","bbox_start":-1,"bbox_end":0}]',
        '[{"type":"AdmissionRecord","bbox_start":1,"bbox_end":0}]',
        '[{"type":"AdmissionRecord","bbox_start":0,"bbox_end":2}]',
    ],
)
def test_segment_response_rejects_invalid_bbox_ranges_without_fallback(response):
    with pytest.raises(smart_splitter_module._SegmentResponseError) as exc_info:
        smart_splitter_module._parse_and_validate_segments(response, section_count=2)

    assert exc_info.value.code == "SMART_SPLITTER_INVALID_SEGMENT_SCHEMA"
    assert "bbox range" in str(exc_info.value)


@pytest.mark.asyncio
async def test_empty_ocr_input_remains_a_legitimate_empty_document():
    splitter = _make_splitter([])

    await splitter._invoke(name="empty.pdf", output_format="json", json=[])

    assert splitter.error() in ("", None)
    assert splitter.output("chunks") == []
    splitter._generate_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_empty_ocr_and_repeated_empty_llm_segments_fail_explicitly(monkeypatch):
    splitter = _make_splitter(["[]", "[]"])
    monkeypatch.setattr(
        smart_splitter_module.settings,
        "STORAGE_IMPL",
        SimpleNamespace(get=lambda *args, **kwargs: None, put=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(smart_splitter_module, "id2image", lambda *args, **kwargs: None)

    await splitter._invoke(
        name="badcase.pdf",
        output_format="json",
        json=[
            {
                "text": "入院记录：患者因腹痛入院。",
                "position_tag": "@@1\t0.0\t100.0\t0.0\t20.0##",
                "img_id": None,
            }
        ],
    )

    assert splitter._generate_async.await_count == 2
    assert splitter.error().startswith("SMART_SPLITTER_EMPTY_SEGMENTS:")
    assert splitter.output("chunks") in ("", None)


@pytest.mark.asyncio
async def test_empty_first_response_can_recover_to_valid_segments(monkeypatch):
    splitter = _make_splitter(
        [
            "[]",
            '[{"type":"AdmissionRecord","bbox_start":0,"bbox_end":0}]',
        ]
    )
    monkeypatch.setattr(
        smart_splitter_module.settings,
        "STORAGE_IMPL",
        SimpleNamespace(get=lambda *args, **kwargs: None, put=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(smart_splitter_module, "id2image", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        smart_splitter_module.RAGFlowPdfParser,
        "extract_positions",
        lambda _text: [(("ignored", 1), 0.0, 100.0, 0.0, 20.0)],
    )
    monkeypatch.setattr(smart_splitter_module, "image2id", AsyncMock(return_value=None))

    await splitter._invoke(
        name="recoverable.pdf",
        output_format="json",
        json=[
            {
                "text": "入院记录：患者因腹痛入院。",
                "position_tag": "@@1\t0.0\t100.0\t0.0\t20.0##",
                "img_id": None,
            }
        ],
    )

    assert splitter.error() in ("", None)
    assert len(splitter.output("chunks")) == 1
    assert splitter._generate_async.await_count == 2


@pytest.mark.asyncio
async def test_valid_segment_metadata_that_cuts_no_text_fails_with_zero_chunk_code(monkeypatch):
    splitter = _make_splitter(
        ['[{"type":"AdmissionRecord","bbox_start":0,"bbox_end":0}]']
    )
    monkeypatch.setattr(
        smart_splitter_module.settings,
        "STORAGE_IMPL",
        SimpleNamespace(get=lambda *args, **kwargs: None, put=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(smart_splitter_module, "id2image", lambda *args, **kwargs: None)

    await splitter._invoke(
        name="empty-segment.pdf",
        output_format="json",
        json=[
            {
                "text": "",
                "position_tag": "@@1\t0.0\t100.0\t0.0\t20.0##",
                "img_id": None,
            },
            {
                "text": "该文档其余位置存在有效 OCR 文本。",
                "position_tag": "@@1\t0.0\t100.0\t20.0\t40.0##",
                "img_id": None,
            },
        ],
    )

    assert splitter.error().startswith("SMART_SPLITTER_ZERO_CHUNKS_AFTER_VALIDATION:")
    assert splitter.output("chunks") in ("", None)
