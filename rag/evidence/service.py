"""Checkpointed, tenant-scoped evidence artifacts on RAGflow object storage.

Callers serialize mutations for the same parse version. Each completed page has
its own checksum; extraction never consumes a partially published document.
"""

from __future__ import annotations

from datetime import datetime, timezone
from collections import OrderedDict
import threading
from functools import lru_cache
import hashlib
from io import BytesIO
import json
import importlib.metadata
import os
from pathlib import Path
import re

from rag.evidence.engine import extract_metrics
from rag.evidence.schema import validate_metrics

REPO = Path(__file__).resolve().parents[2]
_TYPED_DOCUMENTS = OrderedDict()
_TYPED_DOCUMENT_LOCK = threading.Lock()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=lambda x: x.item()).encode("utf-8")


@lru_cache(maxsize=1)
def parser_signature():
    files = [
        "deepdoc/parser/pdf_parser.py",
        "deepdoc/parser/evidence_parser.py",
        "rag/evidence/geometry.py",
        "deepdoc/vision/ocr.py",
        "deepdoc/vision/layout_recognizer.py",
        "deepdoc/vision/recognizer.py",
        "deepdoc/vision/table_structure_recognizer.py",
    ]
    files += ["rag/res/deepdoc/" + name for name in ("det.onnx", "rec.onnx", "layout.onnx", "tsr.onnx", "ocr.res")]
    hashes = {name: hashlib.sha256((REPO / name).read_bytes()).hexdigest() for name in files}
    for package in ("onnxruntime", "pypdf", "pdfplumber", "numpy", "opencv-python", "xgboost"):
        try:
            hashes["runtime:" + package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            hashes["runtime:" + package] = "unavailable"
    hashes["layout_recognizer_type"] = os.getenv("LAYOUT_RECOGNIZER_TYPE", "onnx").lower()
    return hashlib.sha256(encoded(hashes)).hexdigest()


def extraction_signature():
    return hashlib.sha256(b"".join((Path(__file__).parent / name).read_bytes() for name in ("schema.py", "facts.py", "engine.py", "native_refinement.py"))).hexdigest()


class EvidenceService:
    def __init__(self, storage, tenant_id, dataset_id, binary, options=None, *, signature=None, page_count=None, parser=None, mutation_guard=None):
        for identifier in (tenant_id, dataset_id):
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identifier):
                raise ValueError("invalid evidence namespace")
        self.storage, self.tenant_id, self.dataset_id, self.binary = storage, tenant_id, dataset_id, binary
        options = options or {}
        if set(options) - {"zoomin", "generation"}:
            raise ValueError("unknown parse options")
        self.zoomin = options.get("zoomin", 3)
        generation = options.get("generation", "")
        if self.zoomin not in (2, 3, 4) or not isinstance(generation, str) or len(generation) > 64:
            raise ValueError("invalid parse options")
        self.options = {"zoomin": self.zoomin, "generation": generation}
        self.document_hash = hashlib.sha256(binary).hexdigest()
        self.signature = signature or parser_signature()
        self.parse_version = hashlib.sha256(encoded([self.document_hash, self.signature, self.options])).hexdigest()
        self.prefix = f"evidence/v1/{dataset_id}/{self.parse_version}"
        self.parser = parser
        self.mutation_guard = mutation_guard
        self._page_count = page_count

    def _read(self, key):
        if not self.storage.obj_exist(self.tenant_id, key):
            return None
        binary = self.storage.get(self.tenant_id, key)
        if not binary:
            raise IOError("evidence_object_unreadable")
        return binary

    def _write(self, key, data):
        if self.mutation_guard is not None and not self.mutation_guard():
            raise IOError("evidence_parse_lock_lost")
        if self.storage.put(self.tenant_id, key, data) is None:
            raise IOError("evidence_object_write_failed")
        # Some storage adapters swallow errors. Verify before publishing a pointer.
        saved = self.storage.get(self.tenant_id, key)
        if saved is None or hashlib.sha256(saved).digest() != hashlib.sha256(data).digest():
            raise IOError("evidence_object_checksum_mismatch")

    def _manifest(self):
        binary = self._read(self.prefix + "/manifest.json")
        if binary:
            result = json.loads(binary)
            if result.get("parse_version") != self.parse_version or result.get("document_hash") != self.document_hash:
                raise ValueError("evidence_manifest_identity_mismatch")
            return result
        count = self._page_count
        if count is None:
            from pypdf import PdfReader

            reader = PdfReader(BytesIO(self.binary), strict=False)
            if reader.is_encrypted and not reader.decrypt(""):
                raise ValueError("password_protected_pdf")
            count = len(reader.pages)
        if not 1 <= count <= 10000:
            raise ValueError("invalid_document_page_count")
        return {
            "schema_version": 1,
            "parse_version": self.parse_version,
            "document_hash": self.document_hash,
            "parser_signature": self.signature,
            "options": self.options,
            "page_count": count,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "pages": {},
        }

    @staticmethod
    def _status(manifest):
        total = manifest["page_count"]
        complete = {int(x) for x in manifest["pages"]}
        if not complete.issubset(set(range(total))):
            raise ValueError("evidence_manifest_page_out_of_range")
        return {key: manifest[key] for key in ("schema_version", "parse_version", "document_hash", "page_count", "parser_signature")} | {
            "completed_pages": len(complete),
            "progress": len(complete) / total,
            "complete": len(complete) == total,
            "next_page": next((i for i in range(total) if i not in complete), total),
        }

    def status(self):
        return self._status(self._manifest())

    def parse_batch(self, page_from=0, page_size=10):
        if isinstance(page_from, bool) or not isinstance(page_from, int) or page_from < 0:
            raise ValueError("invalid page_from")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 10:
            raise ValueError("invalid page_size")
        manifest = self._manifest()
        if page_from >= manifest["page_count"]:
            raise ValueError("page_from_out_of_range")
        end = min(page_from + page_size, manifest["page_count"])
        missing = [i for i in range(page_from, end) if str(i) not in manifest["pages"]]
        groups = []
        for index in missing:
            if not groups or index != groups[-1][-1] + 1:
                groups.append([])
            groups[-1].append(index)
        parse = self.parser
        if groups and parse is None:
            from deepdoc.parser.evidence_parser import parse_evidence_pages

            parse = parse_evidence_pages
        for group in groups:
            artifact = parse(self.binary, self.parse_version, page_from=group[0], page_size=len(group), zoomin=self.zoomin)
            if artifact["page_count"] != manifest["page_count"] or [p["page_index"] for p in artifact["pages"]] != group:
                raise ValueError("parsed_page_coverage_mismatch")
            for page in artifact["pages"]:
                index = page["page_index"]
                key = f"{self.prefix}/pages/{index}.json"
                data = encoded(page)
                self._write(key, data)
                manifest["pages"][str(index)] = {"key": key, "sha256": hashlib.sha256(data).hexdigest()}
                self._write(self.prefix + "/manifest.json", encoded(manifest))
        return self._status(manifest)

    def document(self, expected_version):
        if expected_version != self.parse_version:
            raise ValueError("parse_version_mismatch")
        manifest = self._manifest()
        if not self._status(manifest)["complete"]:
            raise ValueError("evidence_document_incomplete")
        pages = []
        for index in range(manifest["page_count"]):
            entry = manifest["pages"][str(index)]
            binary = self._read(entry["key"])
            if binary is None or hashlib.sha256(binary).hexdigest() != entry["sha256"]:
                raise IOError("evidence_page_checksum_mismatch")
            page = json.loads(binary)
            if page["page_index"] != index:
                raise ValueError("evidence_page_identity_mismatch")
            pages.append(page)
        return {"schema_version": 1, "parse_version": self.parse_version, "document_hash": self.document_hash, "page_count": manifest["page_count"], "pages": pages}

    def extract(self, expected_version, metrics, selector=None, selector_version=None, review_choices=None):
        specs = validate_metrics(metrics)
        signature = extraction_signature()
        key_hash = hashlib.sha256(encoded([self.parse_version, signature, [s.to_dict() for s in specs], selector_version, review_choices])).hexdigest()
        key = self.prefix + f"/extractions/{key_hash}.json"
        cached = self._read(key)
        if cached:
            if expected_version != self.parse_version:
                raise ValueError("parse_version_mismatch")
            result = json.loads(cached)
            if result.get("extraction_version") != key_hash or result.get("parse_version") != self.parse_version or result.get("document_hash") != self.document_hash or not self.status()["complete"]:
                raise ValueError("cached_extraction_identity_mismatch")
            return result
        document = self.document(expected_version)
        from rag.evidence.native_refinement import refine_merged_values

        document, refinements = refine_merged_values(document, self.binary)
        result = extract_metrics(document, specs, selector=selector, review_choices=review_choices)
        if refinements:
            result["source_refinements"] = refinements
        result.update(extraction_version=key_hash, engine_signature=signature, document_hash=self.document_hash, page_count=document["page_count"], artifact_key=key, selector_version=selector_version)
        self._write(key, encoded(result))
        return result

    def extract_single(self, body, complete=None, token_counter=None):
        """One model attempt. SDK owns the distributed execution lock."""
        import time
        from rag.evidence.v2_contract import VERSION, digest, validate_request
        from rag.evidence.model_client import MiniMaxEvidenceClient, ModelFailure
        from rag.evidence.retrieval import build_packet
        from rag.evidence.typed import extract_typed
        from rag.evidence.engine import _blank
        from rag.evidence.schema import MetricSpec

        spec = validate_request(body)
        if body["parse_version"] != self.parse_version:
            raise ValueError("parse_version_mismatch")
        manifest = self._manifest()
        native_model = body.get("native_model", False)
        native_deadline = body.get("native_deadline_at")
        if not native_model and not self._status(manifest)["complete"]:
            raise ValueError("evidence_document_incomplete")
        source_file = "native_lines.py" if native_model else "native_refinement.py"
        native_signature = hashlib.sha256((Path(__file__).parent / source_file).read_bytes()).hexdigest()
        document_key = (self.tenant_id, self.dataset_id, self.parse_version, digest(manifest), native_signature)
        with _TYPED_DOCUMENT_LOCK:
            saved_document = _TYPED_DOCUMENTS.get(document_key)
            if saved_document is not None:
                _TYPED_DOCUMENTS.move_to_end(document_key)
        if saved_document is not None:
            document, refinements = json.loads(saved_document)
        else:
            refinements = []
            if native_model:
                from rag.evidence.native_lines import native_pages

                document = {
                    "schema_version": 1,
                    "parse_version": self.parse_version,
                    "document_hash": self.document_hash,
                    "page_count": manifest["page_count"],
                    "pages": native_pages(self.binary, manifest["page_count"]),
                }
            else:
                document = self.document(body["parse_version"])
                if self.binary.lstrip().startswith(b"%PDF-"):
                    from rag.evidence.native_refinement import refine_merged_values

                    document, refinements = refine_merged_values(document, self.binary)
            saved_document = encoded([document, refinements])
            if len(saved_document) <= 32 * 1024 * 1024:
                with _TYPED_DOCUMENT_LOCK:
                    _TYPED_DOCUMENTS[document_key] = saved_document
                    while len(_TYPED_DOCUMENTS) > 2:
                        _TYPED_DOCUMENTS.popitem(last=False)
        request_hash = digest(body)
        attempt_key = self.prefix + "/typed/attempts/" + body["attempt_id"] + ".json"
        saved = self._read(attempt_key)
        if saved:
            attempt = json.loads(saved)
            if attempt["request_hash"] != request_hash:
                raise ValueError("attempt_identity_conflict")
            return attempt["result"]
        marker = self._read(attempt_key + ".started.json")
        if marker and json.loads(marker).get("request_hash") != request_hash:
            raise ValueError("attempt_identity_conflict")
        prepared = build_packet(document, spec, body.get("retrieval_round", 0), token_counter=token_counter, compact_native=native_deadline is not None)
        packet = prepared[0]
        signature = hashlib.sha256(
            b"".join((Path(__file__).parent / name).read_bytes() for name in ("typed.py", "v2_contract.py", "retrieval.py", "model_client.py", "engine.py", "facts.py", "native_refinement.py"))
        ).hexdigest()
        if native_model:
            signature = digest([signature, "native_model", native_signature])
        if native_deadline is not None:
            signature = digest([signature, "bounded_native_recovery"])
        execution_hash = digest([self.parse_version, signature, VERSION, spec, body["execution_profile"], packet["packet_hash"]])
        key = self.prefix + "/typed/results/" + execution_hash + ".json"
        cached = self._read(key) if not body.get("bypass_cache") else None
        if cached:
            result = json.loads(cached)
            result = {
                **result,
                "cache_hit": True,
                "source_attempt_id": result["attempt_id"],
                "attempt_id": body["attempt_id"],
                "source_model_meta": result.get("model_meta"),
                "model_meta": {"usage": None, "finish_reason": "cache_hit"},
                "seconds": 0,
            }
        else:
            started = datetime.now(timezone.utc).isoformat()
            clock = time.monotonic()

            def guarded_complete(value):
                marker_key = attempt_key + ".started.json"
                if self._read(marker_key):
                    # A previous paid call may have completed while publishing
                    # failed. Never charge the same attempt again without a
                    # known outcome, even after its Redis lease is released.
                    raise ModelFailure("attempt_outcome_unknown", retryable=False)
                if native_deadline is not None and native_deadline - time.time() <= 2:
                    raise ModelFailure("native_model_deadline")
                self._write(marker_key, encoded({"request_hash": request_hash, "packet_hash": packet["packet_hash"], "started_at": started}))
                if complete is not None:
                    return complete(value)
                return MiniMaxEvidenceClient(native_deadline_at=native_deadline)(value)

            try:
                result = extract_typed(document, spec, guarded_complete, retrieval_round=body.get("retrieval_round", 0), token_counter=token_counter, prepared=prepared, force_model=native_model)
                if native_model and result["indicator"].get("status") == "verified":
                    result["indicator"]["source"] = "PDF 原文 / " + body["execution_profile"]["model"]
            except ModelFailure as error:
                metric = MetricSpec.from_dict(spec)
                row = _blank(metric, "failed", error.reason)
                result = {
                    "schema_version": 2,
                    "parse_version": self.parse_version,
                    "document_hash": self.document_hash,
                    "page_count": document["page_count"],
                    "spec_version": digest(spec),
                    "indicator": row,
                    "model_meta": error.meta,
                    "retryable": error.retryable,
                    "packet": packet,
                }
            except ValueError as error:
                # Invalid model content is a recorded terminal attempt, never a
                # partly usable result. Request/spec errors were validated above.
                metric = MetricSpec.from_dict(spec)
                result = {
                    "schema_version": 2,
                    "parse_version": self.parse_version,
                    "document_hash": self.document_hash,
                    "page_count": document["page_count"],
                    "spec_version": digest(spec),
                    "indicator": _blank(metric, "failed", "model_response_invalid"),
                    "retryable": True,
                    "validation_error": str(error)[:256],
                    "packet": packet,
                }
            packet_key = self.prefix + "/typed/packets/" + packet["packet_hash"] + ".json"
            self._write(packet_key, encoded(packet))
            response = result.pop("model_response", None)
            result.pop("packet", None)
            result.update(
                attempt_id=body["attempt_id"],
                execution_version=VERSION,
                extraction_version=execution_hash,
                artifact_key=key,
                packet_key=packet_key,
                packet_hash=packet["packet_hash"],
                coverage=result.get("coverage", packet["coverage"]),
                started_at=started,
                completed_at=datetime.now(timezone.utc).isoformat(),
                seconds=round(time.monotonic() - clock, 3),
                execution_profile=body["execution_profile"],
            )
            if refinements:
                result["source_refinements"] = refinements
            if response is not None:
                self._write(attempt_key + ".model.json", encoded(response))
            if result["indicator"]["status"] != "failed":
                self._write(key, encoded(result))
        self._write(attempt_key, encoded({"request_hash": request_hash, "result": result}))
        return result
