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

import ast
import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def _load_list_chunks(chunk):
    # The SDK routes are dynamically registered by the full Quart app. Exercise
    # the handler body with only its document and index dependencies.
    source_path = Path(__file__).resolve().parents[5] / "api/apps/sdk/doc.py"
    module = ast.parse(source_path.read_text(encoding="utf-8"))
    handler = next(node for node in module.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "list_chunks")
    handler.decorator_list = []
    index = Mock()
    index.get.return_value = chunk
    namespace = {
        "Chunk": lambda **values: values,
        "DocumentService": SimpleNamespace(query=lambda **_: [SimpleNamespace(to_dict=lambda: {"id": "document-a"})]),
        "KnowledgebaseService": SimpleNamespace(accessible=lambda **_: True),
        "RetCode": SimpleNamespace(NOT_FOUND="not_found"),
        "get_result": lambda **response: response,
        "re": re,
        "request": SimpleNamespace(args={"id": "chunk-1"}),
        "search": SimpleNamespace(index_name=lambda _: "index"),
        "settings": SimpleNamespace(docStoreConn=index),
    }
    exec(compile(ast.Module(body=[handler], type_ignores=[]), str(source_path), "exec"), namespace)
    return namespace["list_chunks"], index


@pytest.mark.p2
@pytest.mark.parametrize("source_field", ["doc_id", "document_id"])
def test_exact_chunk_query_returns_a_chunk_from_the_requested_document(source_field):
    handler, _ = _load_list_chunks({"id": "chunk-1", source_field: "document-a", "kb_id": ["kb"], "content_with_weight": "text", "docnm_kwd": "same.pdf"})

    response = asyncio.run(handler("tenant", "kb", "document-a"))

    assert response["data"]["total"] == 1
    assert response["data"]["chunks"][0]["document_id"] == "document-a"


@pytest.mark.p2
def test_exact_chunk_query_rejects_a_response_from_another_document():
    handler, index = _load_list_chunks({"id": "chunk-1", "doc_id": "document-b"})

    response = asyncio.run(handler("tenant", "kb", "document-a"))

    assert response["code"] == "not_found"
    assert "data" not in response
    index.get.assert_called_once_with("chunk-1", "index", ["kb"])
