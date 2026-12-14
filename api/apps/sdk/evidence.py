"""Authenticated, versioned DeepDoc evidence primitives for application workflows."""

import asyncio
import inspect
import json
import logging
import os
import threading

from quart import request

from api.db.db_models import DB
from api.db.services.document_service import DocumentService
from api.db.services.file2document_service import File2DocumentService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.utils.api_utils import get_result, token_required
from common import settings
from common.constants import RetCode
from rag.evidence.service import EvidenceService
from rag.utils.redis_conn import REDIS_CONN

_HEAVY_WORK = threading.BoundedSemaphore(1)


def _model_capacity():
    """Financial v2 requests per API process; match Med's request budget.

    Default 1 preserves existing deployments. Restart to change the limit;
    parsing keeps its independent single-worker gate.
    """
    capacity = int(os.getenv("DOCFLOWAI_FIN_MODEL_CONCURRENCY", "1"))
    if not 1 <= capacity <= 4:
        raise ValueError("DOCFLOWAI_FIN_MODEL_CONCURRENCY must be an integer from 1 to 4")
    return capacity


_MODEL_WORK = threading.BoundedSemaphore(_model_capacity())


class EvidenceBusy(Exception):
    pass


def _source(tenant_id, dataset_id, document_id):
    with DB.connection_context():
        if not KnowledgebaseService.query(id=dataset_id, tenant_id=tenant_id):
            raise PermissionError("dataset_not_owned")
        documents = DocumentService.query(kb_id=dataset_id, id=document_id)
        if not documents:
            raise PermissionError("document_not_in_dataset")
        if not str(documents[0].name).lower().endswith(".pdf"):
            raise ValueError("PDF documents only")
        bucket, key = File2DocumentService.get_storage_address(doc_id=document_id)
    binary = settings.STORAGE_IMPL.get(bucket, key)
    if not binary or not binary.lstrip().startswith(b"%PDF-"):
        raise ValueError("PDF source unavailable or invalid")
    if len(binary) > 100 * 1024 * 1024:
        raise ValueError("PDF exceeds 100 MB evidence limit")
    return binary


def _selector(tenant_id, model_name):
    if not model_name:
        return None
    if not isinstance(model_name, str) or len(model_name) > 192:
        raise ValueError("invalid semantic_model")
    from api.db.services.tenant_llm_service import TenantLLMService
    from common.constants import LLMType

    config = TenantLLMService.get_model_config(tenant_id, LLMType.CHAT.value, model_name)
    model = TenantLLMService.model_instance(config)
    if model is None:
        raise ValueError("semantic_model_not_available")

    def select(spec, candidates):
        if not candidates:
            return None
        prompt = {"metric": spec, "candidates": candidates}
        reply = model.chat(
            '依据指标定义、期间、范围和原文事实选择一个候选。只返回JSON {"fact_id":"已有ID"}，无法确认返回 {"fact_id":null}。不得生成数值、坐标或候选之外的ID。',
            [{"role": "user", "content": json.dumps(prompt, ensure_ascii=False)}],
            {"temperature": 0, "max_tokens": 1200},
        )
        if inspect.isawaitable(reply):
            reply = asyncio.run(reply)
        from json_repair import loads

        parsed = loads(reply[0] if isinstance(reply, tuple) else reply)
        return parsed.get("fact_id") if isinstance(parsed, dict) else None

    return select


def _perform(tenant_id, dataset_id, document_id, operation, body):
    if body.get("version") is not None and body.get("version") != 2:
        raise ValueError("unsupported_evidence_contract_version")
    binary = _source(tenant_id, dataset_id, document_id)
    options = body.get("options") or {}
    if not isinstance(options, dict):
        raise ValueError("options must be an object")
    service = EvidenceService(settings.STORAGE_IMPL, tenant_id, dataset_id, binary, options)
    if operation == "status":
        return {
            **service.status(),
            "capabilities": {
                "contracts": [1, 2],
                "single_indicator": True,
                "native_report": 1,
                "native_model": True,
                "typed_model_configured": bool(os.getenv("DOCFLOWAI_FIN_MODEL_BASE_URL") and os.getenv("DOCFLOWAI_FIN_MODEL_API_KEY")),
            },
        }
    if operation == "extract" and body.get("version") == 2:
        from rag.evidence.v2_contract import digest, validate_request

        spec = validate_request(body)
        if not _MODEL_WORK.acquire(timeout=1):
            raise EvidenceBusy()
        lock = None
        acquired = False
        try:
            lock = REDIS_CONN.REDIS.lock(f"evidence:typed:{tenant_id}:{dataset_id}:{service.parse_version}:{digest(spec)}", timeout=600, blocking_timeout=1, thread_local=False)
            acquired = lock.acquire()
            if not acquired:
                raise EvidenceBusy()
            service.mutation_guard = lock.owned
            return service.extract_single(body)
        finally:
            if acquired:
                try:
                    lock.release()
                except Exception:
                    logging.warning("Evidence typed lock expired before release")
            _MODEL_WORK.release()
    if not _HEAVY_WORK.acquire(timeout=1):
        raise EvidenceBusy()
    try:
        if operation == "native-report":
            from rag.evidence.native_report import extract_report, review_sources

            if body.get("stage") == "lookup":
                if body.get("file_hash") != service.document_hash:
                    raise ValueError("review_source_changed")
                return {"matches": review_sources(binary, body.get("query"), body.get("page"))}

            if body.get("parse_version") != service.parse_version or body.get("stage") not in ("priority", "full"):
                raise ValueError("native_report_request_mismatch")
            result = extract_report(binary, priority=body["stage"] == "priority")
            return {"parse_version": service.parse_version, "report": result}
        if operation == "parse":
            lock = REDIS_CONN.REDIS.lock(f"evidence:{tenant_id}:{dataset_id}:{service.parse_version}", timeout=900, blocking_timeout=1, thread_local=False)
            if not lock.acquire():
                raise EvidenceBusy()
            try:
                service.mutation_guard = lock.owned
                return service.parse_batch(body.get("page_from", 0), body.get("page_size", 10))
            finally:
                try:
                    lock.release()
                except Exception:
                    logging.warning("Evidence parse lock expired before release")
        return service.extract(
            body.get("parse_version"),
            body.get("metrics"),
            selector=_selector(tenant_id, body.get("semantic_model")),
            selector_version=body.get("semantic_model"),
            review_choices=body.get("review_choices"),
        )
    finally:
        _HEAVY_WORK.release()


async def _invoke(tenant_id, dataset_id, document_id, operation):
    try:
        if operation == "status":
            body = {"options": {"zoomin": int(request.args.get("zoomin", 3)), "generation": request.args.get("generation", "")}}
        else:
            body = await request.get_json(silent=True)
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
        result = await asyncio.to_thread(_perform, tenant_id, dataset_id, document_id, operation, body)
        return get_result(data=result)
    except PermissionError as error:
        return get_result(code=RetCode.AUTHENTICATION_ERROR, message=str(error)), 403
    except EvidenceBusy:
        return get_result(code=RetCode.DATA_ERROR, message="evidence_worker_busy"), 429, {"Retry-After": "3"}
    except ValueError as error:
        return get_result(code=RetCode.ARGUMENT_ERROR, message=str(error)), 400
    except Exception:
        logging.exception("Evidence %s failed for document %s", operation, document_id)
        return get_result(code=RetCode.DATA_ERROR, message="evidence_processing_failed"), 500


@manager.route("/datasets/<dataset_id>/documents/<document_id>/evidence", methods=["GET"])  # noqa: F821
@token_required
async def evidence_status(tenant_id, dataset_id, document_id):
    return await _invoke(tenant_id, dataset_id, document_id, "status")


@manager.route("/datasets/<dataset_id>/documents/<document_id>/evidence/parse", methods=["POST"])  # noqa: F821
@token_required
async def evidence_parse(tenant_id, dataset_id, document_id):
    return await _invoke(tenant_id, dataset_id, document_id, "parse")


@manager.route("/datasets/<dataset_id>/documents/<document_id>/evidence/extract", methods=["POST"])  # noqa: F821
@token_required
async def evidence_extract(tenant_id, dataset_id, document_id):
    return await _invoke(tenant_id, dataset_id, document_id, "extract")


@manager.route("/datasets/<dataset_id>/documents/<document_id>/evidence/native-report", methods=["POST"])  # noqa: F821
@token_required
async def native_report(tenant_id, dataset_id, document_id):
    return await _invoke(tenant_id, dataset_id, document_id, "native-report")
