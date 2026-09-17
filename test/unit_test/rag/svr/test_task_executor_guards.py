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
import importlib
import sys
import types
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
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


def _install_xgboost_stub_if_unavailable():
    if "xgboost" in sys.modules:
        return
    try:
        importlib.import_module("xgboost")
        sys.modules["xgboost"] = types.ModuleType("xgboost")
    except Exception:
        sys.modules["xgboost"] = types.ModuleType("xgboost")


_install_xgboost_stub_if_unavailable()

# task_executor transitively imports third-party packages (scholarly,
# graspologic, ...) that contain invalid escape sequences. deepdoc's
# beartype claw import hook recompiles them while pytest's
# filterwarnings=["error"] is active, turning SyntaxWarning into
# SyntaxError. Downgrade warnings for the whole import chain.
with warnings.catch_warnings():
    warnings.simplefilter("default")
    from rag.svr import task_executor


def test_build_raptor_chunk_skips_missing_vector():
    assert task_executor._build_raptor_chunk({"content_with_weight": "demo"}, "q_768_vec", "doc-1") is None


def test_build_raptor_chunk_returns_content_and_vector_array():
    chunk = task_executor._build_raptor_chunk(
        {"content_with_weight": "demo", "q_768_vec": [1.0, 2.0]},
        "q_768_vec",
        "doc-1",
    )

    assert chunk[0] == "demo"
    assert np.array_equal(chunk[1], np.array([1.0, 2.0]))


@pytest.mark.asyncio
async def test_cleanup_canceled_task_doc_uses_index_exist(monkeypatch):
    calls = []
    monkeypatch.setattr(task_executor.search, "index_name", lambda tenant_id: f"idx-{tenant_id}")
    monkeypatch.setattr(
        task_executor.settings,
        "docStoreConn",
        SimpleNamespace(
            index_exist=lambda index_name, kb_id: calls.append(("index_exist", index_name, kb_id)) or True,
            delete=lambda query, index_name, kb_id: calls.append(("delete", query, index_name, kb_id)),
        ),
    )

    await task_executor._cleanup_canceled_task_doc("task-1", "tenant-1", "kb-1", "doc-1")

    assert calls == [
        ("index_exist", "idx-tenant-1", "kb-1"),
        ("delete", {"doc_id": "doc-1"}, "idx-tenant-1", "kb-1"),
    ]


class _FakePipeline:
    next_output = None
    next_error = ""

    def __init__(self, *args, **kwargs):
        self.error = self.next_error
        self.globals = {}

    async def run(self, **kwargs):
        return self.next_output

    def __str__(self):
        return "{}"


def _dataflow_task():
    return {
        "id": "task-1",
        "doc_id": "doc-1",
        "kb_id": "kb-1",
        "dataflow_id": "flow-1",
        "tenant_id": "tenant-1",
        "task_type": "dataflow",
        "file": None,
    }


def _patch_dataflow_dependencies(monkeypatch, *, dsl=None):
    from api.db.services import canvas_service
    from rag.flow import pipeline as pipeline_module

    monkeypatch.setattr(
        canvas_service.UserCanvasService,
        "get_by_id",
        lambda _flow_id: (True, SimpleNamespace(dsl=dsl or {})),
    )
    monkeypatch.setattr(pipeline_module, "Pipeline", _FakePipeline)
    monkeypatch.setattr(task_executor.DocumentService, "increment_chunk_num", lambda *args, **kwargs: None)
    monkeypatch.setattr(task_executor.PipelineOperationLogService, "create", lambda *args, **kwargs: None)


@pytest.mark.asyncio
async def test_run_dataflow_preserves_pipeline_component_failure(monkeypatch):
    _FakePipeline.next_output = {}
    _FakePipeline.next_error = "[ERROR]SMART_SPLITTER_EMPTY_SEGMENTS: no segments"
    _patch_dataflow_dependencies(monkeypatch)
    progress_updates = []
    monkeypatch.setattr(
        task_executor,
        "set_progress",
        lambda task_id, **kwargs: progress_updates.append((task_id, kwargs)),
    )

    succeeded = await task_executor.run_dataflow(_dataflow_task())

    assert succeeded is False
    assert progress_updates
    assert all(update[1].get("prog") != 1 for update in progress_updates)
    assert progress_updates[-1][1]["prog"] == -1
    assert "SMART_SPLITTER_EMPTY_SEGMENTS" in progress_updates[-1][1]["msg"]


@pytest.mark.asyncio
async def test_run_dataflow_treats_zero_chunks_as_failure(monkeypatch):
    _FakePipeline.next_output = {"chunks": []}
    _FakePipeline.next_error = ""
    _patch_dataflow_dependencies(
        monkeypatch,
        dsl={
            "components": {
                "SmartSplitter:MedLink": {
                    "obj": {"component_name": "SmartSplitter", "params": {}},
                }
            }
        },
    )
    progress_updates = []
    monkeypatch.setattr(
        task_executor,
        "set_progress",
        lambda task_id, **kwargs: progress_updates.append((task_id, kwargs)),
    )

    succeeded = await task_executor.run_dataflow(_dataflow_task())

    assert succeeded is False
    assert progress_updates[-1][1]["prog"] == -1
    assert "zero chunks" in progress_updates[-1][1]["msg"].lower()


@pytest.mark.asyncio
async def test_run_dataflow_preserves_explicitly_allowed_empty_output(monkeypatch):
    _FakePipeline.next_output = {"chunks": []}
    _FakePipeline.next_error = ""
    _patch_dataflow_dependencies(
        monkeypatch,
        dsl={
            "require_non_empty_chunks": False,
            "components": {
                "SmartSplitter:Optional": {
                    "obj": {"component_name": "SmartSplitter", "params": {}},
                }
            },
        },
    )
    progress_updates = []
    chunk_updates = []
    monkeypatch.setattr(
        task_executor,
        "set_progress",
        lambda task_id, **kwargs: progress_updates.append((task_id, kwargs)),
    )
    monkeypatch.setattr(
        task_executor.DocumentService,
        "increment_chunk_num",
        lambda *args: chunk_updates.append(args),
    )

    succeeded = await task_executor.run_dataflow(_dataflow_task())

    assert succeeded is True
    assert progress_updates[-1][1]["prog"] == 1
    assert len(chunk_updates) == 1
    assert chunk_updates[0][:4] == ("doc-1", "kb-1", 0, 0)
    assert chunk_updates[0][4] >= 0


@pytest.mark.asyncio
async def test_handle_task_counts_reported_dataflow_failure_and_still_acks(monkeypatch):
    class _Message:
        def __init__(self):
            self.acked = False

        def ack(self):
            self.acked = True

    message = _Message()
    task = {
        "id": "task-1",
        "doc_id": "doc-1",
        "task_type": "dataflow",
        "dataflow_id": "flow-1",
    }
    monkeypatch.setattr(task_executor, "collect", AsyncMock(return_value=(message, task)))
    monkeypatch.setattr(task_executor, "do_handle_task", AsyncMock(return_value=False))
    monkeypatch.setattr(task_executor, "clear_trace_context", lambda: None)
    monkeypatch.setattr(task_executor, "_release_task_memory", lambda: None)
    monkeypatch.setattr(task_executor, "DONE_TASKS", 0)
    monkeypatch.setattr(task_executor, "FAILED_TASKS", 0)
    task_executor.CURRENT_TASKS.clear()

    await task_executor.handle_task()

    assert task_executor.DONE_TASKS == 0
    assert task_executor.FAILED_TASKS == 1
    assert message.acked is True
