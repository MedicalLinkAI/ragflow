"""探测扩容后 MedLinkAI 病案解析每 25 分钟能完整交付多少页。

运行需要 Python 3.11+、requests 和 PyMuPDF。脚本可以单独复制到仓库外，
通过 --pdf-dir 指定样本 PDF 目录。

测试思路

1. 固定样本池。按文件内容去重，保留最长文档，将其余文档按页数分为短、中、长
   三组后交错轮转。现有 20 份样本默认测试 10、14、17、20 份在途，
   也可通过 --levels 指定档位。
2. 每档先预热 25 分钟，再连续计量三个 25 分钟窗口。每完成一份就补一份，
   最后一个窗口结束后停止补单，等当前任务收尾再进入下一档。
3. 文档解析达到 DONE、索引非空且临床结果可查时，先按首次可查时间将 PDF
   页数计入对应窗口。预热期间已交付和最后一个窗口之后才交付的页数单列。
4. 用 audit 读取已有的 RAGFlow worker 日志，逐页核对文档是否完整交付。
   同一档三个窗口平均完整交付至少 800 页即达标，等价于三窗累计至少 2,400 页。
   证据不足的页数标记为待核验。
5. 达标后继续测计划中的更高档位。未达标也测完计划档位，并在 summary.json
   中记录逐窗页数、最高实测平均吞吐及对应档位。若最高吞吐仍出现在最高测试档，
   结果可作为当前实测下界。测试和离线核验均无需采集 GPU 指标。

使用示例

  python benchmark_e2e_steady_expanded_testenv.py plan --pdf-dir ./samples
  python benchmark_e2e_steady_expanded_testenv.py run --pdf-dir ./samples --out ./result
  python benchmark_e2e_steady_expanded_testenv.py audit --out ./result --worker-log "./logs/task_executor*.log*"

测试环境模型扩容记录（北京时间）

扩容前（2026-11-28 12:46）
- 10.16.3.16（a800-116）有 8 张 NVIDIA A800-SXM4-80GB，合计 640 GiB。
- OCR qwen3-vl-30b 有 1 个 TP=2 实例，GPU 1、2，直连端口 8090。
- 文本模型 qwen3.8-27b 有 2 个 TP=2 实例。GPU 0、3 对应端口 42061，
  GPU 4、5 对应端口 42015。GPU 6、7 由 huatuogpt3-27b 使用。

扩容后（2026-12-05 19:28 核对）
- 节点仍有 8 张 GPU。OCR 增加 qwen3-vl-b 实例，GPU 6、7，直连端口 8091。
  现有两个 OCR 实例均为 TP=2、FP8 权重，最大上下文 65,536 token，
  每实例 max_num_seqs=256。两个直连端口的 /v1/models 均返回 HTTP 200。
- OCR 双副本代理入口为 http://10.16.3.16:8092/v1 和
  http://10.16.3.16:8093/vl/v1，两个代理均报告两路后端健康。
- 文本模型的两组 GPU 和端口与扩容前相同，流水线仍经原网关使用
  Futurefab-MiniMax-M2.7 别名。
- 当时 MedLinkAI 病案流水线的 OCR 注册地址仍为 http://10.16.3.16:8090/v1，
  抽查到的 109 条 RAGFlow 端点解析日志也均指向 8090。此时运行脚本仍测量
  单 OCR 副本路径的端到端耗时。双副本复测以开跑时的实际路由为准。
- RAGFlow 当时仍为 4 个 worker，每个 5 个文档任务槽，DSL 的
  vl_global_concurrency 仍为 26。

2026-12-03 历史端到端报告中，10、11 份在途的 API 可查 P95 分别为
26 分 08 秒和 27 分 00 秒。本次节点核对未测量双副本接入后的耗时。
扩容前部署和历史耗时来源见 docs/plans 下的 2026-11-28 GPU 部署基线和
2026-12-03 端到端压测报告。
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import random
import re
import shutil
import threading
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from glob import glob
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_PDF_DIR = SCRIPT_DIR / "badcase" / "docs"
RESULTS_ROOT = SCRIPT_DIR.parents[1] if SCRIPT_DIR.parts[-2:] == ("test", "document") else SCRIPT_DIR
DEFAULT_BASE = "http://10.16.3.16:3160"
DEFAULT_DATASET_ID = "fb850778372011f195bd2a5fbb884e34"
LABEL = "test-expanded"
WINDOW_SECONDS = 25 * 60
SLA_SECONDS = 25 * 60
DEFAULT_TARGET_PAGES = 800
PROBE_LEVELS = (10, 14, 17, 20, 24, 28, 32)
MAX_DOCUMENTS = 32
CASE_NAME = re.compile(r"-(男|女)-(\d+)岁-(.+?)(?:\s*\(\d+\))?$")
ILLNESS_FIELDS = {f"illness_{field}_l{level}" for level in range(1, 4) for field in ("code", "label")}
FINAL_RUNS = {"DONE", "FAIL", "CANCEL"}
UNVERIFIED = {"not_drained", "new_run_unverified", "observation_incomplete", "unverified_submission"}
LOG_STAMP = re.compile(rb"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\d+\b")
LOG_ID = re.compile(rb"\bdoc=([a-f0-9]{8}) task=([a-f0-9]{8})\b")
PAGE_RESULT = re.compile(rb"\bpage=(\d+) [a-z_]+: (\d+) sections\b")
PAGE_SKIPPED = re.compile(rb"\bpage=(\d+) extraction failed, skipping page\b")
PARSER_DONE = re.compile(rb"\bparse_pdf done: \d+ sections from (\d+) pages\b")
CLINICAL_KEY_TO_TYPE: dict[str, str] = {
    "outpatients": "OutpatientRecord",
    "admission_records": "AdmissionRecord",
    "discharge_summaries": "DischargeRecord",
    "medications": "MedicationRecord",
    "prescriptions": "PrescriptionRecord",
    "examination_reports": "ExaminationReport",
    "lab_reports": "LabReport",
    "progress_notes": "ProgressNote",
    "medical_orders": "MedicalOrder",
}


@dataclass(frozen=True)
class Sample:
    alias: str
    path: Path
    pages: int
    sha256: str


@dataclass
class PageEvidence:
    first: datetime
    last: datetime
    pages: set[int] = field(default_factory=set)
    gaps: set[int] = field(default_factory=set)
    total: set[int] = field(default_factory=set)


@dataclass(frozen=True)
class Prepared:
    sample: Sample
    doc_id: str
    case: dict
    reparse_patient_id: str | None = None
    previous_begin_at: str | None = None
    reparse: bool = False
    existing_file_name: str | None = None

    @property
    def is_reparse(self):
        return self.reparse or self.reparse_patient_id is not None


class ApiError(RuntimeError):
    def __init__(self, code, http_status=None):
        super().__init__(code)
        self.http_status = http_status


class DuplicateFile(ApiError):
    def __init__(self, doc_id, filename):
        super().__init__("DUPLICATE_FILE", 409)
        self.doc_id = doc_id
        self.filename = filename


def utc_now():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_samples(pdf_dir):
    import pymupdf

    samples = []
    seen = set()
    for path in sorted(pdf_dir.iterdir()):
        if not path.is_file() or path.suffix.lower() != ".pdf":
            continue
        digest = sha256(path)
        if digest in seen:
            continue
        seen.add(digest)
        with pymupdf.open(path) as pdf:
            if pdf.needs_pass or pdf.page_count < 1:
                raise ValueError(f"样本 D{len(seen):02d} 无法读取页数")
            samples.append(Sample(f"D{len(seen):02d}", path, pdf.page_count, digest))
    if not samples:
        raise ValueError("样本目录没有可用 PDF")
    return samples


def ordered_samples(samples, seed):
    """将最长的 PDF 排在首位，再从短、中、长三个页数组交错取样。"""
    ranked = sorted(samples, key=lambda sample: (sample.pages, sample.alias))
    longest = ranked.pop()
    groups = [ranked[i * len(ranked) // 3 : (i + 1) * len(ranked) // 3] for i in range(3)]
    rng = random.Random(seed)
    for group in groups:
        rng.shuffle(group)
    return [longest] + [group[i] for i in range(max(map(len, groups))) for group in groups if i < len(group)]


def copy_pdf(sample, dest, copy_id):
    import pymupdf

    shutil.copyfile(sample.path, dest)
    with pymupdf.open(dest) as pdf:
        metadata = {key: value for key, value in pdf.metadata.items() if key not in {"format", "encryption"}}
        metadata["subject"] = copy_id
        pdf.set_metadata(metadata)
        pdf.saveIncr()


class MedLink:
    def __init__(self, base, dataset_id):
        import requests

        self.requests = requests
        self.session = requests.Session()
        self.base = base
        self.params = {"dataset_id": dataset_id}
        if api_key := os.getenv("MLA_API_KEY"):
            self.session.headers["X-Api-Key"] = api_key
        if basic_auth := os.getenv("MLA_BASIC_AUTH"):
            user, separator, password = basic_auth.partition(":")
            if not separator:
                raise ValueError("MLA_BASIC_AUTH 应为 user:password")
            self.session.auth = (user, password)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.session.close()

    def request(self, method, path, timeout=10, **kwargs):
        try:
            response = self.session.request(method, f"{self.base}/api/v1/{path}", timeout=timeout, allow_redirects=False, **kwargs)
        except self.requests.RequestException as exc:
            raise ApiError(type(exc).__name__) from None
        if response.status_code == 409 and method == "POST" and path == "documents/upload_file":
            try:
                body = response.json()
            except ValueError:
                body = None
            detail = body.get("detail", body.get("error", body)) if isinstance(body, dict) else None
            if isinstance(detail, dict) and detail.get("code") == "DUPLICATE_FILE":
                doc_id = detail.get("existing_doc_id")
                if not isinstance(doc_id, str) or not re.fullmatch(r"[\w-]+", doc_id):
                    raise ApiError("duplicate_file_without_document_id", 409)
                filename = detail.get("existing_file_name")
                raise DuplicateFile(doc_id, filename if isinstance(filename, str) else None)
        if not 200 <= response.status_code < 300:
            raise ApiError(f"HTTP_{response.status_code}", response.status_code)
        try:
            data = response.json()
        except ValueError:
            raise ApiError("invalid_json") from None
        if not isinstance(data, dict):
            raise ApiError("invalid_json_object")
        return data

    def stage(self, path):
        with path.open("rb") as source:
            response = self.request("POST", "documents/upload_file", timeout=360, data=self.params, files={"file": (path.name, source, "application/pdf")})
        data = response.get("data")
        doc_id = data.get("doc_id") if isinstance(data, dict) else None
        if response.get("code") != 0 or not isinstance(doc_id, str) or not re.fullmatch(r"[\w-]+", doc_id):
            raise ApiError("invalid_upload_response")
        return doc_id

    def start(self, doc):
        if doc.is_reparse:
            return self.request("POST", f"documents/{doc.doc_id}/parse", timeout=60, params=self.params)
        return self.request("POST", "documents/upload", timeout=60, data={**self.params, **doc.case, "doc_id": doc.doc_id})

    def status(self, doc_id):
        status = self.request("GET", f"documents/{doc_id}/status", params=self.params)
        if status.get("doc_id") != doc_id or status.get("run") not in FINAL_RUNS | {"UNSTART", "RUNNING"}:
            raise ApiError("invalid_document_status")
        return status

    def document_patient_id(self, doc_id, filename):
        # 用文件名缩小查询范围，再按服务端返回的文档 ID 精确匹配。
        for keywords in (filename, None) if filename else (None,):
            params = {**self.params, "page": 1, "page_size": 100}
            if keywords:
                params["keywords"] = keywords
            while True:
                body = self.request("GET", "documents", params=params)
                documents, total = body.get("documents"), body.get("total")
                if not isinstance(documents, list) or type(total) is not int:
                    raise ApiError("invalid_document_list")
                for row in documents:
                    if isinstance(row, dict) and row.get("doc_id") == doc_id:
                        patient_id = row.get("patient_id")
                        return patient_id if isinstance(patient_id, str) and re.fullmatch(r"[\w-]+", patient_id) else None
                if not documents or params["page"] * params["page_size"] >= total:
                    break
                params["page"] += 1
        return None

    def clinical_counts(self, patient_id, doc_id):
        body = self.request("GET", f"patients/{patient_id}/clinical", params={"source_id": doc_id})
        encounters = body.get("encounters")
        if not isinstance(encounters, list) or any(not isinstance(row, dict) for row in encounters):
            raise ApiError("invalid_clinical_response")
        return {kind: sum(len(row.get(key) or []) for row in encounters) for key, kind in CLINICAL_KEY_TO_TYPE.items()}


def resolve_illness_from_folder(folder_name: str, entries: list[dict]) -> dict | None:
    """从文件夹名匹配三级疾病，并沿 parent_code 链推导 l2/l1。失败返回 None。"""
    by_code = {str(e.get("code")): e for e in entries if e.get("code")}
    l3_candidates = [e for e in entries if int(e.get("level") or 0) == 3 and e.get("label") and e["label"] in folder_name]
    if not l3_candidates:
        return None
    pick = max(l3_candidates, key=lambda e: len(e["label"]))
    chain: list[dict] = []
    cur = pick
    while cur and str(cur.get("code")) != "0":
        chain.append(cur)
        cur = by_code.get(str(cur.get("parent_code") or ""))
    chain.sort(key=lambda e: int(e.get("level") or 0))
    out: dict[str, str] = {}
    for e in chain:
        lv = int(e.get("level") or 0)
        if lv == 1:
            out["illness_code_l1"], out["illness_label_l1"] = e["code"], e["label"]
        elif lv == 2:
            out["illness_code_l2"], out["illness_label_l2"] = e["code"], e["label"]
        elif lv == 3:
            out["illness_code_l3"], out["illness_label_l3"] = e["code"], e["label"]
    return out if len(chain) >= 2 else None


def case_templates(client, samples, overrides):
    if not isinstance(overrides, dict):
        raise TypeError("--case-profiles 必须是以样本代号为键的 JSON 对象")
    entries = []
    if any(sample.alias not in overrides for sample in samples):
        catalog = client.request("GET", "dict/illness_catalog")
        entries = catalog.get("entries") or (catalog.get("payload") or {}).get("entries") or []
    cases = {}
    for sample in samples:
        if sample.alias in overrides:
            case = overrides[sample.alias]
        else:
            match = CASE_NAME.search(sample.path.stem)
            if not match:
                raise ValueError(f"{sample.alias} 文件名缺少病案字段，请提供 --case-profiles")
            gender, age, disease = match.groups()
            case = {**(resolve_illness_from_folder(disease, entries) or {}), "gender": "man" if gender == "男" else "woman", "age": int(age)}
        fields = ILLNESS_FIELDS | {"gender", "age"}
        if not isinstance(case, dict) or set(case) != fields or any(case[key] in (None, "") for key in fields):
            raise ValueError(f"{sample.alias} 缺少完整病案分类，请提供 --case-profiles")
        cases[sample.alias] = case
    return cases


def read_document_map(path, inventory):
    if path is None:
        return {}
    entries = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(entries, dict):
        raise TypeError("--existing-docs 必须是以样本代号为键的 JSON 对象")
    used_ids = set()
    for alias, entry in entries.items():
        if alias not in inventory or not isinstance(entry, dict) or set(entry) != {"doc_id", "patient_id", "sha256"}:
            raise ValueError(f"{alias} 缺少有效的 --existing-docs 文档映射")
        doc_id, identity = entry["doc_id"], entry["patient_id"]
        if any(not isinstance(value, str) or not re.fullmatch(r"[\w-]+", value) for value in (doc_id, identity)):
            raise ValueError(f"{alias} 的 doc_id 或 patient_id 无效")
        if entry["sha256"] != inventory[alias].sha256 or doc_id in used_ids:
            raise ValueError(f"{alias} 的文件 SHA-256 不匹配或文档 ID 重复")
        used_ids.add(doc_id)
    return entries


def prepare_reparse(client, sample, doc_id, record, *, patient_id=None, filename=None):
    status = client.status(doc_id)
    if status["run"] == "RUNNING":
        raise ApiError(f"existing_document_running:{doc_id}")
    previous_begin_at = status.get("process_begin_at")
    record("reparse_prepared", sample=sample.alias, pages=sample.pages, doc_id=doc_id, previous_begin_at=previous_begin_at)
    return Prepared(sample, doc_id, {}, patient_id, previous_begin_at, reparse=True, existing_file_name=filename)


def prepare_wave(client, wave, cases, existing, run_id, out_dir, record, *, preserve_hash=False):
    prepared = []
    for sample in wave:
        if sample.alias not in existing:
            continue
        entry = existing[sample.alias]
        prepared.append(prepare_reparse(client, sample, entry["doc_id"], record, patient_id=entry["patient_id"]))

    for index, sample in enumerate(wave, 1):
        if sample.alias in existing:
            continue
        copy_id = f"E2E{run_id}{index:02d}"
        dest = out_dir / f"{copy_id}.pdf"
        try:
            if preserve_hash:
                shutil.copyfile(sample.path, dest)
            else:
                copy_pdf(sample, dest, copy_id)
            record("upload_attempt", sample=sample.alias, copy_id=copy_id)
            doc_id = client.stage(dest)
            record("staged", sample=sample.alias, pages=sample.pages, doc_id=doc_id, copy_id=copy_id)
        except DuplicateFile as exc:
            record("upload_duplicate", sample=sample.alias, doc_id=exc.doc_id)
            prepared.append(prepare_reparse(client, sample, exc.doc_id, record, filename=exc.filename))
            continue
        finally:
            dest.unlink(missing_ok=True)
        if doc_id in {doc.doc_id for doc in prepared}:
            raise ApiError("duplicate_staged_doc_id")
        status = client.status(doc_id)
        if status["run"] != "UNSTART" or status.get("chunk_count") != 0 or status.get("orm_synced"):
            raise ApiError("staged_doc_not_fresh")
        case = cases.get(sample.alias, {})
        prepared.append(Prepared(sample, doc_id, {**case, "name_abbr": copy_id}))
    return prepared


def check_dataset(base, dataset_id):
    try:
        with MedLink(base, dataset_id) as client:
            result = client.request("GET", "documents", params={"dataset_id": dataset_id, "page_size": 1, "keywords": f"E2E-PREFLIGHT-{uuid4().hex}"})
    except ApiError as exc:
        raise ValueError(f"无法读取 {base} 的知识库 {dataset_id}（{exc}），请核对知识库 ID 和鉴权") from None
    if not isinstance(result.get("documents"), list) or type(result.get("total")) is not int:
        raise ValueError(f"{base} 的知识库 {dataset_id} 未返回有效文档列表")


def load_pool(args, samples, run_id, record):
    profiles = json.loads(args.case_profiles.read_text(encoding="utf-8-sig")) if args.case_profiles else {}
    with MedLink(args.base, args.dataset_id) as client, TemporaryDirectory(dir=args.out) as tmp:
        primary = prepare_wave(client, samples, {}, args.existing_docs, f"{run_id}01", Path(tmp), record, preserve_hash=True)
        by_sample = {doc.sample.alias: doc for doc in primary}
        fresh_samples = [sample for sample in samples if not by_sample[sample.alias].is_reparse]
        cases = case_templates(client, fresh_samples, profiles) if fresh_samples else {}
        docs = {}
        for sample in samples:
            doc = by_sample[sample.alias]
            if doc.doc_id in docs:
                raise ApiError("duplicate_pool_document_id")
            docs[doc.doc_id] = doc if doc.is_reparse else replace(doc, case={**cases[sample.alias], **doc.case})
        for copy in range(2, args.copies + 1):
            if not fresh_samples:
                break
            prepared = prepare_wave(client, fresh_samples, cases, {}, f"{run_id}{copy:02}", Path(tmp), record)
            for doc in prepared:
                previous = docs.get(doc.doc_id)
                if previous is None:
                    docs[doc.doc_id] = doc
                elif not doc.is_reparse or previous.sample.alias != doc.sample.alias:
                    raise ApiError("duplicate_pool_document_id")
            fresh_samples = [doc.sample for doc in prepared if not doc.is_reparse]
    prefixes = {doc_id[:8] for doc_id in docs}
    if len(prefixes) != len(docs) or any(not re.fullmatch(r"[a-f0-9]{32}", doc_id) for doc_id in docs):
        raise ApiError("unexpected_or_ambiguous_document_id")
    return docs


def observe_document(args, doc, record):
    timeout = args.job_timeout_minutes * 60
    with MedLink(args.base, args.dataset_id) as client:
        sent_at = utc_now()
        started = time.monotonic()
        mode = "reparse" if doc.is_reparse else "new_parse"
        record("parse_sent", doc_id=doc.doc_id, sample=doc.sample.alias, sent_at=sent_at, mode=mode)
        result = {
            "doc_id": doc.doc_id,
            "sample": doc.sample.alias,
            "pages": doc.sample.pages,
            "sent_at": sent_at,
            "start_monotonic": started,
            "patient_verified": False,
            "terminal": False,
            "poll_errors": 0,
            "last_run": "UNSTART",
            "mode": mode,
        }
        patient_id = doc.reparse_patient_id
        try:
            response = client.start(doc)
            if response.get("doc_id") != doc.doc_id:
                raise ApiError("invalid_parse_response")
            if doc.is_reparse:
                if response.get("status") != "ok":
                    raise ApiError("invalid_reparse_ack")
            else:
                candidate = response.get("patient_id")
                if response.get("dataset_id") != args.dataset_id or not isinstance(candidate, str) or not re.fullmatch(r"[\w-]+", candidate):
                    raise ApiError("invalid_parse_response")
                patient_id = candidate
            result["ack_seconds"] = time.monotonic() - started
        except ApiError as exc:
            result["submit_error"] = str(exc)
        record("parse_response", doc_id=doc.doc_id, ack_seconds=result.get("ack_seconds"), error=result.get("submit_error"))

        # POST 结果不明确时继续轮询启动状态，避免重复提交解析任务。
        deadline_observed = False
        last_incomplete_lower_bound = 0.0
        new_run_seen = not doc.is_reparse
        while time.monotonic() - started < timeout:
            poll_started = time.monotonic() - started
            try:
                status = client.status(doc.doc_id)
                run = status["run"]
                if run != result["last_run"]:
                    record("status_change", doc_id=doc.doc_id, run=run, seconds=time.monotonic() - started)
                begin_at = status.get("process_begin_at")
                # 新任务入队前可能仍显示旧终态，通过处理开始时间识别本次重解析。
                current_run = not doc.is_reparse or bool(begin_at and begin_at != doc.previous_begin_at)
                new_run_seen |= current_run
                result.update(last_run=run, chunk_count=status.get("chunk_count"), server_process_begin_at=begin_at, server_process_duration=status.get("process_duration"))
                result["terminal"] = current_run and run in FINAL_RUNS
                if result["terminal"] and (run in {"FAIL", "CANCEL"} or not status.get("chunk_count")):
                    result["outcome"] = "parse_failed" if run != "DONE" else "empty_chunks"
                    break
                has_output = result["terminal"] and run == "DONE"
                if has_output and patient_id is None and doc.is_reparse:
                    patient_id = client.document_patient_id(doc.doc_id, doc.existing_file_name)
                if has_output and patient_id is None and not doc.is_reparse:
                    result["outcome"] = "unverified_submission"
                    break
                if has_output and patient_id is not None:
                    try:
                        counts = client.clinical_counts(patient_id, doc.doc_id)
                    except ApiError as exc:
                        if exc.http_status != 404:
                            raise
                        counts = {}
                    elapsed = time.monotonic() - started
                    if any(counts.values()):
                        outcome = "pass" if elapsed <= SLA_SECONDS else "deadline_unverified"
                        if last_incomplete_lower_bound >= SLA_SECONDS:
                            outcome = "late"
                        result.update(patient_verified=True, clinical_counts=counts, outcome=outcome, observed_ready_seconds=elapsed)
                        break
                last_incomplete_lower_bound = poll_started
            except ApiError as exc:
                result["poll_errors"] += 1
                result["last_poll_error"] = str(exc)
            elapsed = time.monotonic() - started
            if elapsed >= SLA_SECONDS and not deadline_observed:
                record("deadline_without_verified_result", doc_id=doc.doc_id, run=result["last_run"])
                deadline_observed = True
            next_check = min(elapsed + args.poll, timeout)
            if elapsed < SLA_SECONDS:
                next_check = min(next_check, SLA_SECONDS)
            time.sleep(max(0, next_check - elapsed))
    if "outcome" not in result:
        if not new_run_seen:
            result["outcome"] = "new_run_unverified"
        elif last_incomplete_lower_bound < SLA_SECONDS:
            result["outcome"] = "observation_incomplete"
        else:
            result["outcome"] = "business_result_missing" if result["terminal"] else "not_drained"
    result["last_incomplete_seconds_lower_bound"] = last_incomplete_lower_bound
    result["observed_seconds"] = time.monotonic() - started
    result["patient_id"] = patient_id
    return result


def run_level(args, level, docs, record):
    queue = deque(docs)
    pending = {}
    stop_reason = None
    windows_target = args.windows
    measurement_start = args.warmup_minutes * 60
    measurement_end = measurement_start + windows_target * WINDOW_SECONDS
    tier_started_at = utc_now()
    t0 = time.monotonic()
    stopped_at = None

    record("steady_level_started", level=level, started_at=tier_started_at, windows=windows_target)
    print(f"{LABEL} {level} 份：开始预热并持续补单", flush=True)
    with ThreadPoolExecutor(max_workers=level) as pool:
        while pending or stop_reason is None:
            try:
                offset = time.monotonic() - t0
                if stop_reason is None and offset >= measurement_end:
                    stopped_at = offset
                    stop_reason = "measurement_finished"
                    record("steady_drain_started", level=level)
                while stop_reason is None and len(pending) < level and time.monotonic() - t0 < measurement_end:
                    doc_id = queue.popleft()
                    future = pool.submit(observe_document, args, docs[doc_id], record)
                    pending[future] = doc_id
                if not pending:
                    break
                wait_seconds = max(0, measurement_end - (time.monotonic() - t0)) if stop_reason is None else None
                done, _ = wait(pending, timeout=wait_seconds, return_when=FIRST_COMPLETED)
                for future in done:
                    doc_id = pending.pop(future)
                    try:
                        row = future.result()
                    except Exception as exc:
                        if stop_reason is None or stop_reason == "measurement_finished":
                            stop_reason = "observer_error"
                            stopped_at = time.monotonic() - t0
                        record("steady_observer_error", level=level, doc_id=doc_id, error=type(exc).__name__)
                        continue
                    patient_id = row.pop("patient_id")
                    submitted = row.pop("start_monotonic") - t0
                    ready = submitted + row["observed_ready_seconds"] if row["patient_verified"] else None
                    row.update(level=level, submitted_offset_seconds=submitted, ready_offset_seconds=ready)
                    record("steady_document_result", **row)
                    if row["outcome"] in UNVERIFIED or not row["terminal"]:
                        if stop_reason is None or stop_reason == "measurement_finished":
                            stop_reason = "unverified_task"
                            stopped_at = time.monotonic() - t0
                        continue
                    doc = docs[doc_id]
                    docs[doc_id] = replace(doc, reparse_patient_id=patient_id, previous_begin_at=row.get("server_process_begin_at"))
                    if patient_id or doc.is_reparse:
                        queue.append(doc_id)
                    elif stop_reason is None:
                        stop_reason = "patient_identity_missing"
                        stopped_at = time.monotonic() - t0
            except KeyboardInterrupt:
                if stop_reason is None:
                    stopped_at = time.monotonic() - t0
                stop_reason = "interrupted"
                print(f"{LABEL} {level} 份：已停止补单，等待在途任务", flush=True)

    if stopped_at is None:
        stopped_at = time.monotonic() - t0
    finished_windows = max(0, min(windows_target, int((stopped_at - measurement_start) // WINDOW_SECONDS)))
    level_result = {
        "level": level,
        "started_at": tier_started_at,
        "measurement_start_offset_seconds": measurement_start,
        "measurement_end_offset_seconds": measurement_end,
        "windows_finished": finished_windows,
        "stop_reason": stop_reason or "measurement_finished",
    }
    record("steady_level_finished", **level_result)
    return level_result


def write_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def summarize_latency(rows):
    latency = sorted(row["ready_offset_seconds"] - row["submitted_offset_seconds"] for row in rows if row["ready_offset_seconds"] is not None)
    return {
        "documents": len(latency),
        "p50_seconds": latency[math.ceil(len(latency) * 0.50) - 1] if latency else None,
        "p95_seconds": latency[math.ceil(len(latency) * 0.95) - 1] if latency else None,
        "max_seconds": latency[-1] if latency else None,
    }


def parse_timestamp(value, log_tz):
    stamp = datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=log_tz)


def load_page_evidence(patterns, rows, offset):
    paths = set()
    for pattern in patterns:
        matches = {Path(item) for item in glob(str(pattern)) if Path(item).is_file()}
        if not matches:
            raise ValueError(f"未找到 worker 日志 {pattern}")
        paths.update(matches)
    evidence = defaultdict(dict)
    ready_rows = [row for row in rows if row["patient_verified"] and row.get("server_process_begin_at")]
    if not ready_rows:
        return evidence
    wanted = {row["doc_id"][:8].encode() for row in ready_rows}
    first = min(parse_timestamp(row["server_process_begin_at"], offset) for row in ready_rows)
    last = max(datetime.fromisoformat(row["sent_at"]) + timedelta(seconds=row["observed_ready_seconds"]) for row in ready_rows)
    for path in sorted(paths):
        open_log = gzip.open if path.suffix == ".gz" else open
        with open_log(path, "rb") as stream:
            for line in stream:
                identity = LOG_ID.search(line)
                if not identity or identity[1] not in wanted:
                    continue
                result = PAGE_RESULT.search(line) or PAGE_SKIPPED.search(line) or PARSER_DONE.search(line)
                stamp = LOG_STAMP.match(line)
                if not result or not stamp:
                    continue
                when = parse_timestamp(stamp[1].decode().replace(",", "."), offset)
                if not first <= when <= last:
                    continue
                tasks = evidence[identity[1].decode()]
                task = tasks.setdefault(identity[2].decode(), PageEvidence(when, when))
                task.first = min(task.first, when)
                task.last = max(task.last, when)
                page_or_total = int(result[1])
                if result.re is PARSER_DONE:
                    task.total.add(page_or_total)
                elif result.re is PAGE_SKIPPED or int(result[2]) == 0:
                    task.gaps.add(page_or_total)
                else:
                    task.pages.add(page_or_total)
    return evidence


def page_coverage(row, evidence, offset):
    if not row["patient_verified"]:
        return "no_business_result"
    if not row.get("server_process_begin_at"):
        return "unverified"
    start = parse_timestamp(row["server_process_begin_at"], offset)
    ready = datetime.fromisoformat(row["sent_at"]) + timedelta(seconds=row["observed_ready_seconds"])
    candidates = [task for task in evidence.get(row["doc_id"][:8], {}).values() if start <= task.first <= task.last <= ready]
    if len(candidates) != 1:
        return "unverified"
    task = candidates[0]
    expected = row["pages"]
    if task.gaps:
        return "page_gap"
    return "complete" if task.total == {expected} and task.pages == set(range(1, expected + 1)) else "unverified"


def delivery_counts(rows):
    statuses = Counter()
    for row in rows:
        statuses[row.get("page_coverage", "unverified")] += row["pages"]
    return {
        "api_ready_documents": len(rows),
        "api_ready_pages": sum(statuses.values()),
        "verified_complete_pages": statuses["complete"],
        "known_incomplete_document_pages": statuses["page_gap"],
        "unverified_document_pages": statuses["unverified"],
        "possible_complete_pages": statuses["complete"] + statuses["unverified"],
    }


def summarize_level(level, rows, window_seconds, windows_per_level, target):
    start = level["measurement_start_offset_seconds"]
    end = start + level["windows_finished"] * window_seconds
    ready = [row for row in rows if row["ready_offset_seconds"] is not None]
    windows = []
    for index in range(level["windows_finished"]):
        lower = start + index * window_seconds
        upper = lower + window_seconds
        delivered = [row for row in ready if lower <= row["ready_offset_seconds"] < upper]
        windows.append({"window": index + 1, "start_offset_seconds": lower, "end_offset_seconds": upper, **delivery_counts(delivered)})

    api_pages = sum(window["api_ready_pages"] for window in windows)
    verified_pages = sum(window["verified_complete_pages"] for window in windows)
    possible_pages = sum(window["possible_complete_pages"] for window in windows)
    complete = level["stop_reason"] == "measurement_finished" and len(windows) == windows_per_level
    target_status = api_status = "incomplete"
    if complete:
        target_total = target * windows_per_level
        api_status = "met" if api_pages >= target_total else "not_met"
        if verified_pages >= target_total:
            target_status = "met"
        elif possible_pages < target_total:
            target_status = "not_met"
        else:
            target_status = "unverified_page_coverage"

    measured = [row for row in rows if start <= row["submitted_offset_seconds"] < end]
    return {
        **level,
        "measurement_complete": complete,
        "target_status": target_status,
        "api_target_status": api_status,
        "windows": windows,
        "mean_api_ready_pages_per_25m": api_pages / len(windows) if windows else None,
        "mean_verified_complete_pages_per_25m": verified_pages / len(windows) if windows else None,
        "mean_possible_complete_pages_per_25m": possible_pages / len(windows) if windows else None,
        "warmup_deliveries": delivery_counts([row for row in ready if row["ready_offset_seconds"] < start]),
        "drain_deliveries": delivery_counts([row for row in ready if row["ready_offset_seconds"] >= level["measurement_end_offset_seconds"]]),
        "recorded_documents_in_full_windows": len(measured),
        "outcomes_of_submissions_in_full_windows": dict(Counter(row["outcome"] for row in measured)),
        "api_latency_of_submissions_in_full_windows": summarize_latency(measured),
    }


def best_throughput(levels, field):
    results = []
    for level in levels:
        pages = [window[field] for window in level["windows"]]
        results.append(
            {
                "level": level["level"],
                "mean_pages_per_25m": sum(pages) / len(pages),
                "min_pages_per_25m": min(pages),
                "peak_pages_per_25m": max(pages),
            }
        )
    if not results:
        return None
    best = max(results, key=lambda result: (result["mean_pages_per_25m"], result["min_pages_per_25m"], -result["level"]))
    highest = max(results, key=lambda result: result["level"])
    return {**best, "highest_tested_level": highest["level"], "also_observed_at_highest_tested_level": highest["mean_pages_per_25m"] == best["mean_pages_per_25m"]}


def write_throughput_summary(out, worker_logs=(), log_offset=None):
    metadata = json.loads((out / "run.json").read_text(encoding="utf-8"))
    with (out / "events.jsonl").open(encoding="utf-8") as stream:
        events = [row for line in stream if (row := json.loads(line))["event"] == "steady_document_result"]
    evidence = load_page_evidence(worker_logs, events, log_offset) if worker_logs else {}
    rows_by_level = defaultdict(list)
    for row in events:
        row["page_coverage"] = page_coverage(row, evidence, log_offset) if worker_logs else "unverified"
        rows_by_level[row["level"]].append(row)
    target = metadata.get("target_pages_per_25m", DEFAULT_TARGET_PAGES)
    levels = [summarize_level(level, rows_by_level[level["level"]], metadata["window_seconds"], metadata["windows_per_level"], target) for level in metadata["levels"]]
    completed = [level for level in levels if level["measurement_complete"]]
    complete_sweep = len(completed) == len(metadata["requested_levels"])
    met_levels = [level["level"] for level in completed if level["target_status"] == "met"]
    api_met_levels = [level["level"] for level in completed if level["api_target_status"] == "met"]
    if met_levels:
        target_status = "met"
    elif not complete_sweep:
        target_status = "incomplete_sweep"
    elif any(level["target_status"] == "unverified_page_coverage" for level in completed):
        target_status = "unverified_page_coverage"
    else:
        target_status = "not_met_in_tested_levels"
    summary = {
        **metadata,
        "target_pages_per_25m": target,
        "target_rule": "mean_of_full_measurement_windows_in_a_completed_level",
        "page_coverage_audited": bool(worker_logs),
        "complete_sweep": complete_sweep,
        "target_status": target_status,
        "target_met_levels": met_levels,
        "api_target_met_levels": api_met_levels,
        "best_observed_api_throughput": best_throughput(completed, "api_ready_pages"),
        "best_verified_complete_throughput_lower_bound": best_throughput(completed, "verified_complete_pages") if worker_logs else None,
        "max_possible_complete_throughput": best_throughput(completed, "possible_complete_pages"),
        "levels": levels,
    }
    write_json(out / "summary.json", summary)
    return summary


def print_throughput(summary):
    for level in summary["levels"]:
        api_pages = [window["api_ready_pages"] for window in level["windows"]]
        verified = [window["verified_complete_pages"] for window in level["windows"]]
        coverage = f" · 完整交付已核验 {verified}" if summary["page_coverage_audited"] else ""
        api_mean = f" · API 平均 {level['mean_api_ready_pages_per_25m']:.2f}" if api_pages else ""
        if coverage and verified:
            coverage += f" · 已核验平均 {level['mean_verified_complete_pages_per_25m']:.2f}"
        print(f"{level['level']} 份在途 · 每窗 API 可查页数 {api_pages}{api_mean}{coverage} · {level['stop_reason']}", flush=True)
    target_message = {
        "met": "已核验达标",
        "not_met_in_tested_levels": "完整档位均未达到目标",
        "unverified_page_coverage": "部分档位 API 平均可查页数达标，待核验逐页完整性",
        "incomplete_sweep": "档位探测未完成",
    }[summary["target_status"]]
    print(f"平均交付目标 {summary['target_pages_per_25m']} 页/25 分钟 · {target_message}", flush=True)
    for label, key in (("API 可查", "best_observed_api_throughput"), ("完整交付核验下界", "best_verified_complete_throughput_lower_bound")):
        if best := summary[key]:
            print(f"{label}最高实测档 {best['level']} 份在途 · 平均 {best['mean_pages_per_25m']:.1f} 页/25 分钟", flush=True)


def execute(args, samples, plan):
    args.out.mkdir(parents=True, exist_ok=False)
    lock = threading.Lock()

    def record(event, **fields):
        with lock, (args.out / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": event, "at": utc_now(), **fields}, ensure_ascii=False) + "\n")

    run_id = uuid4().hex[:12]
    metadata = {
        **plan,
        "run_id": run_id,
        "label": LABEL,
        "base": args.base,
        "dataset_id": args.dataset_id,
        "levels": [],
        "scheduled_start": args.start_at.isoformat() if args.start_at else None,
        "verification": "api",
    }
    write_json(args.out / "run.json", metadata)
    record("steady_preparing", run_id=run_id, dataset_id=args.dataset_id)
    docs = load_pool(args, samples, run_id, record)
    reused = sum(doc.is_reparse for doc in docs.values())
    metadata.update(prepared_documents=len(docs), reused_documents=reused)
    write_json(args.out / "run.json", metadata)
    print(f"{LABEL} 就绪 {len(docs)} 份文档，其中 {reused} 份复用已有文档", flush=True)
    if args.start_at:
        remaining = (args.start_at - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise ValueError("预上传结束时已错过 --start-at，请重新安排开跑时间")
        print(f"{LABEL} 等待 {args.start_at.isoformat()} 开跑", flush=True)
        time.sleep(remaining)
    try:
        for level in args.levels:
            result = run_level(args, level, docs, record)
            metadata["levels"].append(result)
            write_json(args.out / "run.json", metadata)
            if result["stop_reason"] != "measurement_finished":
                return 1
            write_throughput_summary(args.out)
    finally:
        print_throughput(write_throughput_summary(args.out))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="MedLinkAI 扩容后探测每 25 分钟文档解析交付页数")
    commands = parser.add_subparsers(dest="mode", required=True)
    plan_parser = commands.add_parser("plan", help="仅检查本地样本及档位")
    check_parser = commands.add_parser("check", help="只读检查目标知识库与鉴权")
    run_parser = commands.add_parser("run", help="预上传独立副本并执行压测")
    audit_parser = commands.add_parser("audit", help="离线使用已有 worker 日志核验完整交付页数")
    audit_parser.add_argument("--out", type=Path, required=True, help="已有本脚本压测结果目录")
    audit_parser.add_argument("--worker-log", action="append", required=True, metavar="GLOB", help="本地 worker 日志路径或通配符，可重复，支持 .gz")
    audit_parser.add_argument("--log-utc-offset", default="+08:00", help="worker 日志和服务端无时区时间的 UTC 偏移（默认 %(default)s）")
    run_parser.add_argument("--out", type=Path)
    for cmd in (plan_parser, check_parser, run_parser):
        cmd.add_argument("--base", default=DEFAULT_BASE, help="MedLinkAI HTTP(S) 根地址（默认 %(default)s）")
        cmd.add_argument("--dataset-id", default=DEFAULT_DATASET_ID, help="目标环境的压测知识库 ID（默认 %(default)s）")
    for cmd in (plan_parser, run_parser):
        cmd.add_argument("--pdf-dir", type=Path, default=DEFAULT_PDF_DIR)
        cmd.add_argument("--levels", type=int, nargs="+", help="自定义在途文档数阶梯，按给定顺序全部测完")
        cmd.add_argument("--max-level", type=int, help="档位上限，默认取独立 PDF 数和 32 的较小值")
        cmd.add_argument("--target-pages", type=int, default=DEFAULT_TARGET_PAGES, help="全部计量窗口的平均交付目标，单位为页/25 分钟（默认 %(default)s）")
        cmd.add_argument("--copies", type=int, default=1, help="新样本最多预上传的独立轮转文档数（默认 %(default)s）")
        cmd.add_argument("--seed", type=int, default=42)
        cmd.add_argument("--warmup-minutes", type=float, default=25)
        cmd.add_argument("--windows", type=int, default=3, help="每档连续计量的 25 分钟窗口数（默认 %(default)s）")
    run_parser.add_argument("--start-at", help="首档开始时间，ISO 8601 格式且包含时区")
    run_parser.add_argument("--case-profiles", type=Path)
    run_parser.add_argument("--existing-docs", type=Path, help="已核对的专用压测副本映射，命中样本直接重解析")
    run_parser.add_argument("--poll", type=float, default=5)
    run_parser.add_argument("--job-timeout-minutes", type=float, default=90)
    args = parser.parse_args(argv)
    try:
        if args.mode == "audit":
            if not re.fullmatch(r"[+-](?:0\d|1[0-4]):[0-5]\d", args.log_utc_offset):
                raise ValueError("--log-utc-offset 应为 +08:00 或 +00:00 等格式")
            offset = datetime.fromisoformat(f"2000-01-01T00:00:00{args.log_utc_offset}").tzinfo
            print_throughput(write_throughput_summary(args.out, args.worker_log, offset))
            return 0
        args.base = args.base.rstrip("/")
        parsed = urlsplit(args.base)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.path or parsed.query or parsed.fragment:
            raise ValueError("--base 必须为不带凭据的 HTTP(S) 根地址")
        if not re.fullmatch(r"[\w-]+", args.dataset_id):
            raise ValueError("--dataset-id 必须为知识库 ID")
        if args.mode == "check":
            check_dataset(args.base, args.dataset_id)
            print(f"知识库可读取：{args.base} · {args.dataset_id}")
            return 0
        samples = ordered_samples(load_samples(args.pdf_dir), args.seed)
        if not 1 <= args.copies <= 10 or not 1 <= args.windows <= 20 or not math.isfinite(args.warmup_minutes) or args.warmup_minutes < 0:
            raise ValueError("请设置有效的副本数、预热时长和计量窗口数")
        if args.target_pages < 1:
            raise ValueError("--target-pages 必须为正整数")
        supported_level = min(MAX_DOCUMENTS, len(samples))
        max_level = supported_level if args.max_level is None else args.max_level
        if not 1 <= max_level <= supported_level:
            raise ValueError(f"--max-level 必须在 1–{supported_level} 之间；更高档位需要更多独立 PDF（最多 {MAX_DOCUMENTS} 份在途）")
        if args.levels is None:
            args.levels = [level for level in PROBE_LEVELS if level < max_level] + [max_level]
        if len(set(args.levels)) != len(args.levels) or any(not 1 <= level <= max_level for level in args.levels):
            raise ValueError(f"并发档位需互异且在 1–{max_level} 之间")
        plan = {
            "seed": args.seed,
            "copies_per_sample": args.copies,
            "requested_levels": args.levels,
            "level_limit": max_level,
            "target_pages_per_25m": args.target_pages,
            "warmup_minutes": args.warmup_minutes,
            "window_seconds": WINDOW_SECONDS,
            "windows_per_level": args.windows,
            "inventory": [{"sample": item.alias, "pages": item.pages, "sha256": item.sha256} for item in samples],
        }
        if args.mode == "plan":
            plan["target"] = {"label": LABEL, "base": args.base, "dataset_id": args.dataset_id, "verification": "api"}
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0
        args.existing_docs = read_document_map(args.existing_docs, {sample.alias: sample for sample in samples})
        if args.start_at:
            args.start_at = datetime.fromisoformat(args.start_at)
            if args.start_at.tzinfo is None or args.start_at <= datetime.now(UTC):
                raise ValueError("--start-at 必须是未来时间且包含时区，例如 2026-12-02T14:30:00+08:00")
        if not math.isfinite(args.poll) or args.poll < 1 or not math.isfinite(args.job_timeout_minutes) or args.job_timeout_minutes <= SLA_SECONDS / 60:
            raise ValueError("轮询间隔至少 1 秒，单任务观察时限需大于 25 分钟")
        check_dataset(args.base, args.dataset_id)
        if args.out is None:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            args.out = RESULTS_ROOT / ".bench-results" / "medlink-e2e" / LABEL / stamp
        print(f"{LABEL} 输出目录：{args.out}", flush=True)
        return execute(args, samples, plan)
    except (ApiError, ImportError, OSError, TypeError, ValueError) as exc:
        parser.exit(2, f"无法完成持续压测：{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
