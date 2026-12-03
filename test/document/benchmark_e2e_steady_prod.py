"""Measure production MedLinkAI PDF throughput in three consecutive 25-minute windows."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4


BASE = "http://123.157.144.10:30080"
DATASET_ID = "fb850778372011f195bd2a5fbb884e34"
LEVELS = (9, 10)
WINDOW_SECONDS = 25 * 60
WINDOWS_PER_LEVEL = 3
SLA_SECONDS = WINDOW_SECONDS
DEFAULT_PDF_DIR = Path(__file__).with_name("badcase") / "docs"
SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent.parent if (SCRIPT_DIR.parent.name, SCRIPT_DIR.name) == ("test", "document") else SCRIPT_DIR
OUT_ROOT = ROOT / ".bench-results" / "medlink-e2e" / "prod"
CASE_NAME = re.compile(r"-(男|女)-(\d+)岁-(.+?)(?:\s*\(\d+\))?$")
ILLNESS_FIELDS = {f"illness_{field}_l{level}" for level in range(1, 4) for field in ("code", "label")}
FINAL_RUNS = {"DONE", "FAIL", "CANCEL"}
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
UNVERIFIED = {"not_drained", "new_run_unverified", "observation_incomplete", "unverified_submission"}


@dataclass(frozen=True)
class Sample:
    alias: str
    path: Path
    pages: int
    sha256: str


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
    """Pin the longest PDF, then cycle short, medium and long page-count groups."""
    ranked = sorted(samples, key=lambda sample: (sample.pages, sample.alias))
    longest = ranked.pop()
    groups = [ranked[i * len(ranked) // 3 : (i + 1) * len(ranked) // 3] for i in range(3)]
    rng = random.Random(seed)
    for group in groups:
        rng.shuffle(group)
    return [longest] + [group[i] for i in range(max(map(len, groups))) for group in groups if i < len(group)]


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
        # A filename narrows the list query. Only the server's exact ID identifies the document.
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


def read_document_map(path, inventory, *, staged=False):
    if path is None:
        return {}
    option = "--staged-docs" if staged else "--existing-docs"
    entries = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(entries, dict):
        raise TypeError(f"{option} 必须是以样本代号为键的 JSON 对象")
    used_ids = set()
    identity_key = "copy_id" if staged else "patient_id"
    for alias, entry in entries.items():
        if alias not in inventory or not isinstance(entry, dict) or set(entry) != {"doc_id", identity_key, "sha256"}:
            raise ValueError(f"{alias} 缺少有效的 {option} 文档映射")
        doc_id, identity = entry["doc_id"], entry[identity_key]
        if any(not isinstance(value, str) or not re.fullmatch(r"[\w-]+", value) for value in (doc_id, identity)):
            raise ValueError(f"{alias} 的 doc_id 或 {identity_key} 无效")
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


def observe_document(args, doc, begin_attempt, record, *, timeout):
    with MedLink(args.base, args.dataset_id) as client:
        started = begin_attempt()
        if started is None:
            return None
        sent_at = utc_now()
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

        # An ambiguous POST is never repeated. Continue polling to see whether it started.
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
                # The previous terminal status can remain visible until the new task is queued.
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


def write_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def check_dataset(base, dataset_id):
    try:
        with MedLink(base, dataset_id) as client:
            result = client.request("GET", "documents", params={"dataset_id": dataset_id, "page_size": 1, "keywords": f"E2E-PREFLIGHT-{uuid4().hex}"})
    except ApiError as exc:
        raise ValueError(f"无法读取 {base} 的知识库 {dataset_id}（{exc}），请核对知识库 ID 和鉴权") from None
    if not isinstance(result.get("documents"), list) or type(result.get("total")) is not int:
        raise ValueError(f"{base} 的知识库 {dataset_id} 未返回有效文档列表")


def run_level(args, level, docs, record):
    queue = deque(docs)
    pending = {}
    gate = threading.Lock()
    stop_reason = None
    stopped_at = None
    started_at = None
    t0 = None
    measurement_end = WINDOWS_PER_LEVEL * WINDOW_SECONDS

    def begin_attempt():
        nonlocal t0, started_at
        with gate:
            now = time.monotonic()
            if stop_reason is not None or (t0 is not None and now - t0 >= measurement_end):
                return None
            if t0 is None:
                t0 = now
                started_at = utc_now()
                record("steady_level_started", level=level, started_at=started_at, windows=WINDOWS_PER_LEVEL)
                print(f"正式环境 {level} 份档开始，连续计量三个窗口", flush=True)
            return now

    def stop(reason):
        nonlocal stop_reason, stopped_at
        with gate:
            if stop_reason is None:
                stopped_at = time.monotonic()
            if stop_reason in (None, "measurement_finished"):
                stop_reason = reason

    with ThreadPoolExecutor(max_workers=level) as pool:
        while pending or stop_reason is None:
            try:
                first_request = t0
                if stop_reason is None and first_request is not None and time.monotonic() - first_request >= measurement_end:
                    stop("measurement_finished")
                    record("steady_drain_started", level=level)
                while stop_reason is None and len(pending) < level:
                    doc_id = queue.popleft()
                    future = pool.submit(observe_document, args, docs[doc_id], begin_attempt, record, timeout=args.job_timeout_minutes * 60)
                    pending[future] = doc_id
                if not pending:
                    break
                wait_seconds = None
                if stop_reason is None:
                    first_request = t0
                    wait_seconds = 0.2 if first_request is None else max(0, first_request + measurement_end - time.monotonic())
                done, _ = wait(pending, timeout=wait_seconds, return_when=FIRST_COMPLETED)
                for future in done:
                    doc_id = pending.pop(future)
                    try:
                        row = future.result()
                    except Exception as exc:
                        stop("observer_error")
                        record("steady_observer_error", level=level, doc_id=doc_id, error=type(exc).__name__)
                        continue
                    if row is None:
                        continue
                    patient_id = row.pop("patient_id")
                    submitted = row.pop("start_monotonic") - t0
                    ready = submitted + row["observed_ready_seconds"] if row["patient_verified"] else None
                    row.update(level=level, submitted_offset_seconds=submitted, ready_offset_seconds=ready)
                    record("steady_document_result", **row)
                    if row["outcome"] in UNVERIFIED or not row["terminal"]:
                        stop("unverified_task")
                        continue
                    doc = docs[doc_id]
                    docs[doc_id] = replace(doc, reparse_patient_id=patient_id, previous_begin_at=row.get("server_process_begin_at"))
                    if patient_id or doc.is_reparse:
                        queue.append(doc_id)
                    else:
                        stop("patient_identity_missing")
            except KeyboardInterrupt:
                stop("interrupted")
                print(f"正式环境 {level} 份档已停止补单，等待在途任务", flush=True)

    measured = (stopped_at if stopped_at is not None else time.monotonic()) - t0 if t0 is not None else 0
    finished_windows = max(0, min(WINDOWS_PER_LEVEL, int(measured // WINDOW_SECONDS)))
    level_result = {
        "level": level,
        "started_at": started_at,
        "measurement_start_offset_seconds": 0,
        "measurement_end_offset_seconds": measurement_end,
        "windows_finished": finished_windows,
        "stop_reason": stop_reason or "observer_error",
    }
    record("steady_level_finished", **level_result)
    return level_result


def load_pool(args, samples, run_id, record):
    profiles = json.loads(args.case_profiles.read_text(encoding="utf-8-sig")) if args.case_profiles else {}
    docs = {}
    with MedLink(args.base, args.dataset_id) as client, TemporaryDirectory(dir=args.out) as tmp:
        for index, sample in enumerate(samples, 1):
            existing = args.existing_docs.get(sample.alias)
            if existing:
                doc = prepare_reparse(client, sample, existing["doc_id"], record, patient_id=existing["patient_id"], filename=sample.path.name)
            else:
                staged = args.staged_docs.get(sample.alias)
                if staged:
                    copy_id, doc_id = staged["copy_id"], staged["doc_id"]
                    record("staged_reused", sample=sample.alias, doc_id=doc_id, copy_id=copy_id)
                else:
                    copy_id = f"E2E{run_id}{index:02d}"
                    dest = Path(tmp) / f"{copy_id}.pdf"
                    shutil.copyfile(sample.path, dest)
                    record("upload_attempt", sample=sample.alias, copy_id=copy_id)
                    try:
                        doc_id = client.stage(dest)
                    except DuplicateFile as error:
                        record("upload_duplicate", sample=sample.alias, doc_id=error.doc_id)
                        doc = prepare_reparse(client, sample, error.doc_id, record, filename=error.filename or sample.path.name)
                        if doc.doc_id in docs:
                            raise ApiError("duplicate_pool_document_id")
                        docs[doc.doc_id] = doc
                        continue
                    finally:
                        dest.unlink()
                    record("staged", sample=sample.alias, pages=sample.pages, doc_id=doc_id, copy_id=copy_id)
                status = client.status(doc_id)
                if status["run"] != "UNSTART" or status.get("chunk_count") != 0 or status.get("orm_synced"):
                    raise ApiError(f"staged_doc_not_fresh:{doc_id}")
                doc = Prepared(sample, doc_id, {"name_abbr": copy_id})
            if doc.doc_id in docs:
                raise ApiError("duplicate_pool_document_id")
            docs[doc.doc_id] = doc

        fresh = [doc.sample for doc in docs.values() if not doc.is_reparse]
        if fresh:
            cases = case_templates(client, fresh, profiles)
            docs = {doc_id: doc if doc.is_reparse else replace(doc, case={**cases[doc.sample.alias], **doc.case}) for doc_id, doc in docs.items()}
    return docs


def check_previous_runs(args):
    logs = {path.resolve() for root in (OUT_ROOT, args.out.parent) for path in root.glob("*/events.jsonl")}
    unresolved = set()
    for path in sorted(logs):
        manifest = path.with_name("run.json")
        if not manifest.is_file():
            continue
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        if metadata.get("base") != args.base or metadata.get("dataset_id") != args.dataset_id:
            continue
        awaiting = set()
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.endswith("\n"):
                    break
                event = json.loads(line)
                if event["event"] == "parse_sent":
                    awaiting.add(event["doc_id"])
                elif event["event"] in {"steady_document_result", "document_result"} and event.get("terminal"):
                    awaiting.discard(event["doc_id"])
        unresolved.update(awaiting)
    if not unresolved:
        return
    with MedLink(args.base, args.dataset_id) as client:
        for doc_id in sorted(unresolved):
            try:
                status = client.status(doc_id)
            except ApiError as error:
                if error.http_status == 404:
                    continue
                raise
            if status["run"] == "RUNNING":
                raise ApiError(f"前次正式压测仍有在途任务（文档 {doc_id}），请在任务结束后再启动")


@contextmanager
def production_run_lock():
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    with (OUT_ROOT / ".run.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise ApiError("已有另一轮正式压测占用运行锁") from error
        else:
            import fcntl

            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ApiError("已有另一轮正式压测占用运行锁") from error
        yield


def summarize_level(level, rows):
    rows = [row for row in rows if row["level"] == level["level"]]
    ready = [row for row in rows if row["ready_offset_seconds"] is not None]
    windows = []
    for index in range(level["windows_finished"]):
        lower = index * WINDOW_SECONDS
        upper = lower + WINDOW_SECONDS
        pages = sum(row["pages"] for row in ready if lower <= row["ready_offset_seconds"] < upper)
        windows.append({"window": index + 1, "start_offset_seconds": lower, "end_offset_seconds": upper, "api_ready_pages": pages})
    measured_end = len(windows) * WINDOW_SECONDS
    return {
        **level,
        "windows": windows,
        "mean_api_ready_pages_per_25m": sum(window["api_ready_pages"] for window in windows) / WINDOWS_PER_LEVEL if len(windows) == WINDOWS_PER_LEVEL else None,
        "after_last_full_window": {"api_ready_pages": sum(row["pages"] for row in ready if row["ready_offset_seconds"] >= measured_end)},
        "parse_attempts": len(rows),
        "observed_deliveries": len(ready),
        "unverified_attempts": sum(row["outcome"] in UNVERIFIED for row in rows),
    }


def write_summary(out, metadata):
    with (out / "events.jsonl").open(encoding="utf-8") as stream:
        results = [row for line in stream if (row := json.loads(line))["event"] == "steady_document_result"]
    levels = [summarize_level(level, results) for level in metadata["levels"]]
    write_json(out / "summary.json", {**metadata, "levels": levels})
    for level in levels:
        totals = [window["api_ready_pages"] for window in level["windows"]]
        average = level["mean_api_ready_pages_per_25m"]
        print(f"正式环境 {level['level']} 份档交付页数 {totals}，平均 {average if average is not None else '未完成三个窗口'}", flush=True)


def execute(args, samples, plan):
    with production_run_lock():
        check_dataset(args.base, args.dataset_id)
        check_previous_runs(args)
        args.out.mkdir(parents=True, exist_ok=False)
        lock = threading.Lock()

        def record(event, **fields):
            with lock, (args.out / "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"event": event, "at": utc_now(), **fields}, ensure_ascii=False) + "\n")

        run_id = uuid4().hex[:12]
        metadata = {**plan, "label": "prod", "base": args.base, "dataset_id": args.dataset_id, "verification": "api", "run_id": run_id, "levels": []}
        write_json(args.out / "run.json", metadata)
        record("steady_preparing", run_id=run_id)
        print(f"正式环境输出目录 {args.out.resolve()}", flush=True)
        try:
            docs = load_pool(args, samples, run_id, record)
            check_previous_runs(args)
            metadata.update(prepared_documents=len(docs), reused_documents=sum(doc.is_reparse for doc in docs.values()))
            write_json(args.out / "run.json", metadata)
            for capacity in LEVELS:
                result = run_level(args, capacity, docs, record)
                metadata["levels"].append(result)
                write_json(args.out / "run.json", metadata)
                if result["stop_reason"] != "measurement_finished":
                    print(f"{capacity} 份档停止于 {result['stop_reason']}", flush=True)
                    break
        finally:
            write_summary(args.out, metadata)
    return 0 if len(metadata["levels"]) == len(LEVELS) and metadata["levels"][-1]["stop_reason"] == "measurement_finished" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=f"正式环境端到端压测 · {BASE} · {DATASET_ID}")
    commands = parser.add_subparsers(dest="mode", required=True)
    plan_parser = commands.add_parser("plan", help="读取本地样本和计量方案")
    commands.add_parser("check", help="只读验证正式知识库")
    run_parser = commands.add_parser("run", help="在正式环境依次运行 9、10 份在途档")
    for command in (plan_parser, run_parser):
        command.add_argument("--pdf-dir", type=Path, default=DEFAULT_PDF_DIR)
        command.add_argument("--seed", type=int, default=42)
    run_parser.add_argument("--out", type=Path, help="本轮专用结果目录")
    run_parser.add_argument("--case-profiles", type=Path)
    run_parser.add_argument("--existing-docs", type=Path, help="已经核对的重解析文档映射")
    run_parser.add_argument("--staged-docs", type=Path, help="已经核对的待首次解析文档映射")
    run_parser.add_argument("--poll", type=float, default=5, help="业务结果轮询间隔（秒）")
    run_parser.add_argument("--job-timeout-minutes", type=float, default=90, help="单任务观察上限（分钟）")
    args = parser.parse_args(argv)
    args.base, args.dataset_id = BASE, DATASET_ID
    try:
        if args.mode == "check":
            check_dataset(args.base, args.dataset_id)
            print(f"正式知识库可读取 {args.dataset_id}", flush=True)
            return 0
        samples = ordered_samples(load_samples(args.pdf_dir), args.seed)
        if len(samples) < max(LEVELS):
            raise ValueError(f"需要至少 {max(LEVELS)} 份不同的 PDF，当前 {len(samples)} 份")
        plan = {
            "seed": args.seed,
            "copies_per_sample": 1,
            "requested_levels": list(LEVELS),
            "warmup_minutes": 0,
            "window_seconds": WINDOW_SECONDS,
            "windows_per_level": WINDOWS_PER_LEVEL,
            "inventory": [{"sample": sample.alias, "pages": sample.pages, "sha256": sample.sha256} for sample in samples],
        }
        if args.mode == "plan":
            print(json.dumps({**plan, "base": args.base, "dataset_id": args.dataset_id}, ensure_ascii=False, indent=2))
            return 0
        if not math.isfinite(args.poll) or args.poll < 1 or not math.isfinite(args.job_timeout_minutes) or args.job_timeout_minutes <= SLA_SECONDS / 60:
            raise ValueError("轮询间隔至少 1 秒，单任务观察上限须超过 25 分钟")
        inventory = {sample.alias: sample for sample in samples}
        args.existing_docs = read_document_map(args.existing_docs, inventory)
        args.staged_docs = read_document_map(args.staged_docs, inventory, staged=True)
        if args.existing_docs.keys() & args.staged_docs.keys():
            raise ValueError("同一样本只能声明一种复用方式")
        if args.out is None:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            args.out = OUT_ROOT / stamp
        return execute(args, samples, plan)
    except (ApiError, ImportError, OSError, TypeError, ValueError) as error:
        parser.exit(2, f"无法完成正式压测 {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
