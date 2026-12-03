"""Measure a MedLinkAI PDF burst from parse submission to clinical availability."""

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
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

SLA_SECONDS = 25 * 60
DRAIN_SECONDS = 40 * 60
MAX_SEND_SPREAD_SECONDS = 5
MAX_DOCUMENTS = 32
DEFAULT_LEVELS = (1, 2, 4, 8, 12, 16, 20, 24, 32)
DEFAULT_PDF_DIR = Path(__file__).with_name("badcase") / "docs"
CASE_NAME = re.compile(r"-(男|女)-(\d+)岁-(.+?)(?:\s*\(\d+\))?$")
ILLNESS_FIELDS = {f"illness_{field}_l{level}" for level in range(1, 4) for field in ("code", "label")}
FINAL_RUNS = {"DONE", "FAIL", "CANCEL"}
METRIC_NAMES = {
    "num_requests_running",
    "num_requests_waiting",
    "kv_cache_usage_perc",
    "gpu_cache_usage_perc",
    "num_preemptions_total",
    "prompt_tokens_total",
    "generation_tokens_total",
    "request_success_total",
    "prefix_cache_hits_total",
    "prefix_cache_queries_total",
} | {f"request_{stage}_time_seconds_{kind}" for stage in ("queue", "prefill", "decode") for kind in ("sum", "count")}
METRIC_LINE = re.compile(r"^vllm:(\w+)(?:\{.*\})?\s+(\S+)")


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


def select_wave(order, count):
    if not 1 <= count <= len(order):
        raise ValueError(f"每波需要 {count} 份独立 PDF，当前有 {len(order)} 份")
    return order[:count]


def describe_wave(wave):
    return {"documents": len(wave), "pages": sum(sample.pages for sample in wave), "sample_count": len({sample.alias for sample in wave}), "samples": [sample.alias for sample in wave]}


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
        from benchmark_online import CLINICAL_KEY_TO_TYPE

        body = self.request("GET", f"patients/{patient_id}/clinical", params={"source_id": doc_id})
        encounters = body.get("encounters")
        if not isinstance(encounters, list) or any(not isinstance(row, dict) for row in encounters):
            raise ApiError("invalid_clinical_response")
        return {kind: sum(len(row.get(key) or []) for row in encounters) for key, kind in CLINICAL_KEY_TO_TYPE.items()}


def case_templates(client, samples, overrides):
    from benchmark_online import resolve_illness_from_folder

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


def prepare_wave(client, wave, cases, existing, staged, run_id, out_dir, record, *, reuse_duplicates=False, preserve_hash=False):
    prepared = []
    for sample in wave:
        if sample.alias not in existing:
            continue
        entry = existing[sample.alias]
        prepared.append(prepare_reparse(client, sample, entry["doc_id"], record, patient_id=entry["patient_id"]))

    for index, sample in enumerate(wave, 1):
        if sample.alias in existing:
            continue
        if sample.alias in staged:
            entry = staged[sample.alias]
            copy_id, doc_id = entry["copy_id"], entry["doc_id"]
            record("staged_reused", sample=sample.alias, pages=sample.pages, doc_id=doc_id, copy_id=copy_id)
        else:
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
                if not reuse_duplicates:
                    raise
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
        case = cases[sample.alias] if cases is not None else {}
        prepared.append(Prepared(sample, doc_id, {**case, "name_abbr": copy_id}))
    return prepared


def read_vllm_metrics(url):
    import requests

    response = requests.get(url, timeout=3, allow_redirects=False)
    if response.status_code != 200:
        raise ApiError(f"metrics_HTTP_{response.status_code}")
    values = {}
    for row in response.text.splitlines():
        match = METRIC_LINE.match(row)
        if match and match[1] in METRIC_NAMES:
            value = float(match[2])
            if math.isfinite(value):
                values[match[1]] = values.get(match[1], 0.0) + value
    if not {"num_requests_running", "num_requests_waiting"} <= values.keys():
        raise ApiError("metrics_missing_queue_gauges")
    return values


def sample_models(endpoints, interval, stop, record, peaks):
    with ThreadPoolExecutor(max_workers=len(endpoints)) as pool:
        while not stop.is_set():
            sampled_at = utc_now()
            pending = {pool.submit(read_vllm_metrics, url): label for label, url in endpoints.items()}
            for future in as_completed(pending):
                label = pending[future]
                try:
                    values = future.result()
                except (ApiError, OSError, ValueError) as exc:
                    record("metrics_error", model=label, sampled_at=sampled_at, error=type(exc).__name__)
                    continue
                peak = peaks.setdefault(label, {"samples": 0})
                peak["samples"] += 1
                for key in ("num_requests_running", "num_requests_waiting", "kv_cache_usage_perc", "gpu_cache_usage_perc"):
                    if key in values:
                        peak[key] = max(values[key], peak.get(key, 0))
                record("model_metrics", model=label, sampled_at=sampled_at, values=values)
            stop.wait(interval)


def observe_document(args, doc, barrier, record, *, timeout=DRAIN_SECONDS, include_patient_id=False):
    with MedLink(args.base, args.dataset_id) as client:
        if barrier is not None:
            barrier.wait()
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
    if include_patient_id:
        result["patient_id"] = patient_id
    return result


def summarize(results):
    starts = [row.pop("start_monotonic") for row in results]
    spread = max(starts) - min(starts)
    observed = sorted(row["observed_ready_seconds"] for row in results if row["patient_verified"])
    passing = [row for row in results if row["outcome"] == "pass"]
    unverified = {"unverified_submission", "deadline_unverified", "observation_incomplete", "new_run_unverified"}
    if spread > MAX_SEND_SPREAD_SECONDS or any(row.get("submit_error") or row["outcome"] in unverified for row in results):
        verdict = "inconclusive"
    else:
        verdict = "pass" if len(passing) == len(results) else "fail"
    makespan = max(start - min(starts) + row["observed_seconds"] for start, row in zip(starts, results, strict=True))
    return {
        "verdict": verdict,
        "submit_span_seconds": spread,
        "drained": all(row["terminal"] for row in results),
        "on_time_docs": len(passing),
        "on_time_pages": sum(row["pages"] for row in passing),
        "ready_latency_p50_seconds": observed[math.ceil(len(observed) * 0.50) - 1] if observed else None,
        "ready_latency_p95_seconds": observed[math.ceil(len(observed) * 0.95) - 1] if observed else None,
        "ready_latency_max_seconds": max(observed, default=None),
        "observation_makespan_seconds": makespan,
        "on_time_pages_per_minute_over_wave": sum(row["pages"] for row in passing) * 60 / makespan if makespan else None,
    }


def run_wave(args, wave, plan):
    run_id = uuid4().hex[:12]
    args.out.mkdir(parents=True, exist_ok=False)
    lock = threading.Lock()

    def record(event, **fields):
        with lock, (args.out / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": event, "at": utc_now(), **fields}, ensure_ascii=False) + "\n")

    record("wave_started", run_id=run_id, dataset_id=args.dataset_id, **plan)
    with MedLink(args.base, args.dataset_id) as client:
        profiles = json.loads(args.case_profiles.read_text(encoding="utf-8-sig")) if args.case_profiles else {}
        cases = case_templates(client, [sample for sample in wave if sample.alias not in args.existing_docs], profiles)
        docs = prepare_wave(client, wave, cases, args.existing_docs, args.staged_docs, run_id, args.out, record)
    for name, url in args.metrics.items():
        gauges = read_vllm_metrics(url)
        record("model_metrics_baseline", model=name, values=gauges)
        if gauges["num_requests_running"] or gauges["num_requests_waiting"]:
            raise ValueError(f"{name} 当前仍有模型请求。确认隔离窗口和排空后再开新档")

    stop = threading.Event()
    monitor = None
    peaks = {}
    if args.metrics:
        monitor = threading.Thread(target=sample_models, args=(args.metrics, args.metrics_interval, stop, record, peaks), daemon=True)
        monitor.start()
    try:
        results = []
        barrier = threading.Barrier(len(docs), timeout=30)
        with ThreadPoolExecutor(max_workers=len(docs)) as pool:
            futures = [pool.submit(observe_document, args, doc, barrier, record) for doc in docs]
            for future in as_completed(futures):
                row = future.result()
                results.append(row)
                record("document_result", **{key: value for key, value in row.items() if key != "start_monotonic"})
    finally:
        if monitor is not None:
            stop.set()
            monitor.join()

    model_idle = {}
    for name, url in args.metrics.items():
        try:
            values = read_vllm_metrics(url)
            model_idle[name] = not (values["num_requests_running"] or values["num_requests_waiting"])
            record("model_metrics_final", model=name, values=values)
        except (ApiError, OSError, ValueError) as exc:
            model_idle[name] = None
            record("metrics_error", model=name, error=type(exc).__name__)
    summary = {
        **plan,
        **summarize(results),
        "run_id": run_id,
        "dataset_id": args.dataset_id,
        "sla_seconds": SLA_SECONDS,
        "model_sample_peaks": peaks,
        "model_idle_on_exit": model_idle,
        "results": results,
    }
    with (args.out / "summary.json").open("x", encoding="utf-8") as stream:
        json.dump(summary, stream, ensure_ascii=False, indent=2)
    print(f"{summary['verdict']}: {summary['on_time_docs']}/{len(wave)} 份，{summary['on_time_pages']}/{plan['pages']} 页，结果 {args.out}", flush=True)
    return 0 if summary["verdict"] == "pass" else 1


def http_url(value):
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
        raise ValueError("请输入不带凭据、查询参数或片段的 HTTP(S) 地址")
    return parsed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "run"), nargs="?", default="plan")
    parser.add_argument("--pdf-dir", type=Path, default=DEFAULT_PDF_DIR)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--docs", type=int, help="一波提交的独立 PDF 数量（1–32，受样本池限制）")
    parser.add_argument("--sample", help="单文档基线使用的样本代号，需与 --docs 1 配合")
    parser.add_argument("--base", help="MedLinkAI 测试环境 API 根地址，不含 /api/v1")
    parser.add_argument("--dataset-id", help="用户指定的测试专用知识库 ID")
    parser.add_argument("--out", type=Path, help="本档输出目录，须为新目录")
    parser.add_argument("--case-profiles", type=Path, help="按 Dxx 提供疾病字典字段、gender、age 的 JSON")
    parser.add_argument("--existing-docs", type=Path, help="按 Dxx 提供已核对的 doc_id、patient_id、sha256，直接重解析")
    parser.add_argument("--staged-docs", type=Path, help="准备阶段重试时按 Dxx 复用已核对的 doc_id、copy_id、原样本 sha256")
    parser.add_argument("--poll", type=float, default=5, help="每文档轮询间隔（秒）")
    parser.add_argument("--metrics", action="append", default=[], metavar="NAME=METRICS_URL")
    parser.add_argument("--metrics-interval", type=float, default=5)
    args = parser.parse_args()
    try:
        if args.docs is not None and not 1 <= args.docs <= MAX_DOCUMENTS:
            raise ValueError(f"--docs 必须在 1–{MAX_DOCUMENTS} 之间")
        samples = load_samples(args.pdf_dir)
        order = ordered_samples(samples, args.seed)
        if args.sample:
            if args.docs != 1 or args.sample not in {sample.alias for sample in samples}:
                raise ValueError("--sample 需要有效样本代号及 --docs 1")
            order = [sample for sample in samples if sample.alias == args.sample]
        max_level = min(MAX_DOCUMENTS, len(order))
        levels = (args.docs,) if args.docs else (*[count for count in DEFAULT_LEVELS if count < max_level], max_level)
        plans = [describe_wave(select_wave(order, count)) for count in levels]
        inventory = [{"sample": row.alias, "pages": row.pages, "sha256": row.sha256} for row in samples]
        if args.mode == "plan":
            print(json.dumps({"seed": args.seed, "inventory": inventory, "waves": plans}, ensure_ascii=False, indent=2))
            return 0
        if not all((args.docs, args.base, args.dataset_id, args.out)):
            raise ValueError("run 需要 --docs、--base、--dataset-id 和 --out")
        samples_by_alias = {sample.alias: sample for sample in samples}
        args.existing_docs = read_document_map(args.existing_docs, samples_by_alias)
        args.staged_docs = read_document_map(args.staged_docs, samples_by_alias, staged=True)
        if args.existing_docs.keys() & args.staged_docs.keys():
            raise ValueError("同一样本不可同时以重解析和预上传模式准备")
        args.base = args.base.rstrip("/")
        if http_url(args.base).path or not re.fullmatch(r"[\w-]+", args.dataset_id):
            raise ValueError("--base 仅接受根地址，--dataset-id 必须为知识库 ID")
        if any(not math.isfinite(value) or value < 1 for value in (args.poll, args.metrics_interval)):
            raise ValueError("轮询及采样间隔必须为至少 1 秒的有限数值")
        endpoints = {}
        for item in args.metrics:
            label, _, url = item.partition("=")
            if not label or label in endpoints or http_url(url).path != "/metrics":
                raise ValueError("--metrics 需使用不重复的 NAME=http(s)://HOST:PORT/metrics")
            endpoints[label] = url
        args.metrics = endpoints
        return run_wave(args, select_wave(order, args.docs), {**plans[0], "seed": args.seed, "inventory": inventory})
    except (ApiError, ImportError, OSError, TypeError, ValueError) as exc:
        parser.exit(2, f"无法完成本档：{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
