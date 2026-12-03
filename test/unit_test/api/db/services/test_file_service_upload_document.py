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
import importlib.util
import sys
import types
import warnings
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

warnings.filterwarnings(
    "ignore",
    message="pkg_resources is deprecated as an API.*",
    category=UserWarning,
)


def _install_cv2_stub_if_unavailable():
    try:
        importlib.import_module("cv2")
        return
    except Exception:
        pass

    stub = types.ModuleType("cv2")
    stub.INTER_LINEAR = 1
    stub.INTER_CUBIC = 2
    stub.BORDER_CONSTANT = 0
    stub.BORDER_REPLICATE = 1

    def _missing(*_args, **_kwargs):
        raise RuntimeError("cv2 runtime call is unavailable in this test environment")

    def _module_getattr(name):
        if name.isupper():
            return 0
        return _missing

    stub.__getattr__ = _module_getattr
    sys.modules["cv2"] = stub


def _install_xgboost_stub_if_unavailable():
    if "xgboost" in sys.modules:
        return
    if importlib.util.find_spec("xgboost") is not None:
        return
    sys.modules["xgboost"] = types.ModuleType("xgboost")


_install_cv2_stub_if_unavailable()
_install_xgboost_stub_if_unavailable()

from api.db.services import file_service as file_service_module  # noqa: E402
from api.db.services.file_service import FileService  # noqa: E402
from api.constants import FILE_NAME_LEN_LIMIT  # noqa: E402


class _DummyUploadFile:
    def __init__(self, filename, doc_id):
        self.filename = filename
        self.id = doc_id

    def read(self):
        raise AssertionError("read() should not be called for cross-KB collision path")


def _unwrapped_upload_document():
    return FileService.upload_document.__func__.__wrapped__


@pytest.mark.p2
def test_upload_document_skips_cross_kb_document_id_collision(monkeypatch):
    kb = SimpleNamespace(
        id="kb-target",
        tenant_id="tenant-1",
        name="Target KB",
        parser_id="default",
        pipeline_id=None,
        parser_config={},
    )
    existing_doc = SimpleNamespace(
        id="doc-1",
        kb_id="kb-other",
        location="old-location.txt",
        content_hash="old-hash",
        to_dict=lambda: {"id": "doc-1"},
    )

    monkeypatch.setattr(FileService, "get_root_folder", classmethod(lambda cls, _uid: {"id": "root"}))
    monkeypatch.setattr(FileService, "init_knowledgebase_docs", classmethod(lambda cls, _pf_id, _uid: None))
    monkeypatch.setattr(FileService, "get_kb_folder", classmethod(lambda cls, _uid: {"id": "kb-root"}))
    monkeypatch.setattr(
        FileService,
        "new_a_file_from_kb",
        classmethod(lambda cls, _tenant_id, _name, _parent_id: {"id": "kb-folder"}),
    )
    monkeypatch.setattr(file_service_module.DocumentService, "get_by_id", lambda _doc_id: (True, existing_doc))

    err, files = _unwrapped_upload_document()(
        FileService,
        kb,
        [_DummyUploadFile(filename="collision.txt", doc_id="doc-1")],
        "user-1",
    )

    assert files == []
    assert len(err) == 1
    assert err[0].startswith("collision.txt: ")
    assert "Existing document id collision with another knowledge base; skipping update." in err[0]


@pytest.fixture
def upload_store(monkeypatch):
    documents = {}
    blobs = {}

    def get_by_id(doc_id):
        row = documents.get(doc_id)
        return row is not None, row

    def query(*, name, kb_id):
        return [row for row in documents.values() if row["name"] == name and row["kb_id"] == kb_id]

    monkeypatch.setattr(FileService, "get_root_folder", lambda _uid: {"id": "root"})
    monkeypatch.setattr(FileService, "init_knowledgebase_docs", lambda *_args: None)
    monkeypatch.setattr(FileService, "get_kb_folder", lambda _uid: {"id": "kb-root"})
    monkeypatch.setattr(FileService, "new_a_file_from_kb", lambda *_args: {"id": "kb-folder"})
    monkeypatch.setattr(FileService, "add_file_from_kb", lambda *_args: None)
    monkeypatch.setattr(file_service_module.DocumentService, "get_by_id", get_by_id)
    monkeypatch.setattr(file_service_module.DocumentService, "query", query)
    monkeypatch.setattr(file_service_module.DocumentService, "check_doc_health", lambda *_args: None)
    monkeypatch.setattr(file_service_module.DocumentService, "insert", lambda doc: documents.update({doc["id"]: doc}))
    monkeypatch.setattr(file_service_module, "read_potential_broken_pdf", lambda content: content)
    monkeypatch.setattr(file_service_module, "thumbnail_img", lambda *_args: None)
    monkeypatch.setattr(
        file_service_module.settings,
        "STORAGE_IMPL",
        SimpleNamespace(
            obj_exist=lambda kb_id, key: (kb_id, key) in blobs,
            put=lambda kb_id, key, content: blobs.update({(kb_id, key): content}),
        ),
    )
    kb = SimpleNamespace(id="kb", tenant_id="tenant", name="KB", parser_id="naive", pipeline_id=None, parser_config={})

    def upload(filename, content, **options):
        file = SimpleNamespace(filename=filename, read=lambda: content)
        errors, results = _unwrapped_upload_document()(FileService, kb, [file], "owner", **options)
        assert not errors
        return results[0][0]

    return SimpleNamespace(documents=documents, blobs=blobs, upload=upload)


@pytest.mark.p2
def test_isolated_uploads_store_concurrent_same_names_separately(upload_store):
    original_name = "病例-系统性红斑狼疮（SLE).pdf"
    start = Barrier(2)

    def upload(content):
        start.wait(timeout=5)
        return upload_store.upload(original_name, content, isolate_storage=True)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.map(upload, (b"first", b"second"))

    assert first["name"] == second["name"] == original_name
    assert first["id"] != second["id"]
    assert first["location"] == f"_sdk_documents/{first['id']}"
    assert second["location"] == f"_sdk_documents/{second['id']}"
    assert upload_store.blobs[("kb", first["location"])] == b"first"
    assert upload_store.blobs[("kb", second["location"])] == b"second"


@pytest.mark.p2
@pytest.mark.parametrize("character", ["a", "病"])
def test_isolated_upload_keeps_long_duplicate_names_valid(upload_store, character):
    stem_bytes = FILE_NAME_LEN_LIMIT - len(".pdf")
    count, remainder = divmod(stem_bytes, len(character.encode("utf-8")))
    filename = character * count + "x" * remainder + ".pdf"

    first = upload_store.upload(filename, b"same", isolate_storage=True)
    second = upload_store.upload(filename, b"same", isolate_storage=True)

    assert first["name"] == second["name"] == filename
    assert first["content_hash"] == second["content_hash"]
    assert first["id"] != second["id"]


@pytest.mark.p2
def test_isolated_upload_skips_existing_generated_id(monkeypatch, upload_store):
    first = upload_store.upload("same.pdf", b"original", isolate_storage=True)
    ids = iter([first["id"], "replacement-id"])
    monkeypatch.setattr(file_service_module, "get_uuid", lambda: next(ids))

    second = upload_store.upload("same.pdf", b"new", isolate_storage=True)

    assert second["id"] == "replacement-id"
    assert second["name"] == "same.pdf"
    assert upload_store.blobs[("kb", first["location"])] == b"original"


@pytest.mark.p2
@pytest.mark.parametrize(
    ("options", "location"),
    [({}, "same.pdf"), ({"isolate_storage": True, "parent_path": "folder/subfolder"}, "folder/subfolder/same.pdf")],
)
def test_other_uploads_keep_the_existing_storage_path(upload_store, options, location):
    doc = upload_store.upload("same.pdf", b"original", **options)
    second = upload_store.upload("same.pdf", b"duplicate", **options)

    assert doc["location"] == location
    assert second["name"] == "same(1).pdf"
    assert second["location"] == location.replace("same.pdf", "same(1).pdf")
