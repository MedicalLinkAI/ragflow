"""Measure MedLinkAI end-to-end PDF throughput under continuous load."""

from __future__ import annotations

import argparse
import gzip
import json
import math
import re
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from glob import glob
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from benchmark_e2e_capacity import (
    DEFAULT_PDF_DIR,
    MAX_DOCUMENTS,
    SLA_SECONDS,
    ApiError,
    MedLink,
    case_templates,
    http_url,
    load_samples,
    observe_document,
    ordered_samples,
    prepare_wave,
    read_document_map,
    sample_models,
    utc_now,
)


WINDOW_SECONDS = 25 * 60
LOG_STAMP = re.compile(rb"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\d+\b")
LOG_ID = re.compile(rb"\bdoc=([a-f0-9]{8}) task=([a-f0-9]{8})\b")
PAGE_RESULT = re.compile(rb"\bpage=(\d+) [a-z_]+: (\d+) sections\b")
PAGE_SKIPPED = re.compile(rb"\bpage=(\d+) extraction failed, skipping page\b")
PARSER_DONE = re.compile(rb"\bparse_pdf done: \d+ sections from (\d+) pages\b")
UNVERIFIED = {"not_drained", "new_run_unverified", "observation_incomplete", "unverified_submission"}


@dataclass(frozen=True)
class Target:
    label: str
    base: str
    dataset_id: str
    verification: str = "worker_logs"
    windows_per_level: int = 2
    levels: tuple[int, ...] = (15, 20)
    copies_per_sample: int = 2
    allow_target_override: bool = False


@dataclass
class PageEvidence:
    first: datetime
    last: datetime
    pages: set[int] = field(default_factory=set)
    gaps: set[int] = field(default_factory=set)
    total: set[int] = field(default_factory=set)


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


def load_pool(args, samples, run_id, record):
    profiles = json.loads(args.case_profiles.read_text(encoding="utf-8-sig")) if args.case_profiles else {}
    with MedLink(args.base, args.dataset_id) as client, TemporaryDirectory(dir=args.out) as tmp:
        primary = prepare_wave(client, samples, None, args.existing_docs, {}, f"{run_id}01", Path(tmp), record, reuse_duplicates=True, preserve_hash=True)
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
            prepared = prepare_wave(client, fresh_samples, cases, {}, {}, f"{run_id}{copy:02}", Path(tmp), record, reuse_duplicates=True)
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
    print(f"{args.label} {level} 份：开始预热并持续补单", flush=True)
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
                    future = pool.submit(observe_document, args, docs[doc_id], None, record, timeout=args.job_timeout_minutes * 60, include_patient_id=True)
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
                print(f"{args.label} {level} 份：已停止补单，等待在途任务", flush=True)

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


def parse_timestamp(value, log_tz):
    stamp = datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=log_tz)


def load_page_evidence(patterns, rows, offset):
    evidence = defaultdict(dict)
    ready_rows = [row for row in rows if row["patient_verified"] and row.get("server_process_begin_at")]
    if not patterns or not ready_rows:
        return evidence
    wanted = {row["doc_id"][:8].encode() for row in ready_rows}
    first = min(parse_timestamp(row["server_process_begin_at"], offset) for row in ready_rows)
    last = max(datetime.fromisoformat(row["sent_at"]) + timedelta(seconds=row["observed_ready_seconds"]) for row in ready_rows)
    paths = set()
    for pattern in patterns:
        matches = {Path(item) for item in glob(str(pattern)) if Path(item).is_file()}
        if not matches:
            raise ValueError(f"未找到 worker 日志 {pattern}")
        paths.update(matches)
    for path in sorted(paths):
        if path.stat().st_mtime < first.timestamp():
            continue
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


def delivery_counts(rows, verification):
    api_counts = {
        "api_ready_pages": sum(row["pages"] for row in rows),
        "api_ready_documents": len(rows),
        "api_on_time_pages": sum(row["pages"] for row in rows if row["outcome"] == "pass"),
        "api_sla_boundary_unverified_pages": sum(row["pages"] for row in rows if row["outcome"] == "deadline_unverified"),
    }
    if verification == "api":
        return api_counts
    complete = [row for row in rows if row["page_coverage"] == "complete"]
    unverified = [row for row in rows if row["page_coverage"] == "unverified"]
    pages = sum(row["pages"] for row in complete)
    return {
        **api_counts,
        "complete_pages": None if unverified else pages,
        "verified_complete_pages": pages,
        "complete_documents": len(complete),
        "on_time_pages": sum(row["pages"] for row in complete if row["outcome"] == "pass"),
        "sla_boundary_unverified_pages": sum(row["pages"] for row in complete if row["outcome"] == "deadline_unverified"),
        "documents_with_page_gaps": sum(row["page_coverage"] == "page_gap" for row in rows),
        "documents_pending_page_evidence": len(unverified),
    }


def summarize_latency(rows):
    latency = sorted(row["ready_offset_seconds"] - row["submitted_offset_seconds"] for row in rows if row["ready_offset_seconds"] is not None)
    return {
        "documents": len(latency),
        "p50_seconds": latency[math.ceil(len(latency) * 0.50) - 1] if latency else None,
        "p95_seconds": latency[math.ceil(len(latency) * 0.95) - 1] if latency else None,
        "max_seconds": latency[-1] if latency else None,
    }


def summarize_level(level, rows, window_seconds, verification="worker_logs"):
    rows = [row for row in rows if row["level"] == level["level"]]
    ready = [row for row in rows if row["ready_offset_seconds"] is not None]
    start = level["measurement_start_offset_seconds"]
    windows = []
    for index in range(level["windows_finished"]):
        lower = start + index * window_seconds
        upper = lower + window_seconds
        arrivals = [row for row in ready if lower <= row["ready_offset_seconds"] < upper]
        before_start, before_end = [sum(row["submitted_offset_seconds"] < boundary <= row["submitted_offset_seconds"] + row["observed_seconds"] for row in rows) for boundary in (lower, upper)]
        windows.append(
            {
                "window": index + 1,
                "start_offset_seconds": lower,
                "end_offset_seconds": upper,
                "in_flight_before_start": before_start,
                "in_flight_before_end": before_end,
                **delivery_counts(arrivals, verification),
            }
        )
    end = start + len(windows) * window_seconds
    timed = [row for row in rows if start <= row["submitted_offset_seconds"] < end]
    qualified = [row for row in timed if verification == "api" or row["page_coverage"] == "complete"]
    on_time = sum(row["outcome"] == "pass" for row in qualified)
    late = sum(row["outcome"] == "late" for row in qualified)
    unknown = sum(row.get("page_coverage") == "unverified" or row["outcome"] in UNVERIFIED | {"deadline_unverified"} for row in timed)
    complete_run = level["stop_reason"] == "measurement_finished" and bool(windows)
    summary = {
        **level,
        "windows": windows,
        "mean_api_ready_pages_per_25m": sum(window["api_ready_pages"] for window in windows) / len(windows) if complete_run else None,
        "after_last_full_window": delivery_counts([row for row in ready if row["ready_offset_seconds"] >= end], verification),
        "api_latency_of_submissions_in_full_windows": summarize_latency(timed),
        "sla_of_submissions_in_full_windows": {
            "documents": len(timed),
            "confirmed_on_time": on_time,
            "confirmed_late": late,
            "unverified": unknown,
            "on_time_fraction": on_time / len(timed) if timed and not unknown else None,
        },
    }
    if verification == "worker_logs":
        pages = [window["complete_pages"] for window in windows]
        fully_verified = complete_run and None not in pages
        summary["mean_complete_pages_per_25m"] = sum(pages) / len(pages) if fully_verified else None
        summary["mean_on_time_pages_per_25m"] = sum(window["on_time_pages"] for window in windows) / len(windows) if fully_verified else None
    return summary


def read_run_results(out):
    metadata = json.loads((out / "run.json").read_text(encoding="utf-8"))
    with (out / "events.jsonl").open(encoding="utf-8") as stream:
        events = [row for line in stream if (row := json.loads(line))["event"] == "steady_document_result"]
    return metadata, events


def write_summary(out, patterns=(), log_utc_offset="+08:00"):
    metadata, events = read_run_results(out)
    verification = metadata.get("verification", "worker_logs")
    if verification == "worker_logs":
        offset = datetime.fromisoformat(f"2000-01-01T00:00:00{log_utc_offset}").tzinfo
        evidence = load_page_evidence(patterns, events, offset)
        for row in events:
            row["page_coverage"] = page_coverage(row, evidence, offset)
    summary = {**metadata, "verification": verification, "levels": [summarize_level(level, events, metadata["window_seconds"], verification) for level in metadata["levels"]]}
    write_json(out / "summary.json", summary)
    for level in summary["levels"]:
        totals = [window["api_ready_pages"] for window in level["windows"]]
        mean_pages = level["mean_api_ready_pages_per_25m"]
        print(f"{metadata['label']} {level['level']} 份：API 确认 {totals} 页/窗口，平均 {mean_pages if mean_pages is not None else '计量未完成'} 页/25 分钟", flush=True)
        if verification == "worker_logs":
            complete = level["mean_complete_pages_per_25m"]
            print(f"{metadata['label']} {level['level']} 份：逐页核验后平均 {complete if complete is not None else '待核验'} 页/25 分钟", flush=True)
    return summary


def execute(args, samples, plan, *, report=write_summary):
    args.out.mkdir(parents=True, exist_ok=False)
    lock = threading.Lock()

    def record(event, **fields):
        with lock, (args.out / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": event, "at": utc_now(), **fields}, ensure_ascii=False) + "\n")

    run_id = uuid4().hex[:12]
    metadata = {
        **plan,
        "run_id": run_id,
        "label": args.label,
        "base": args.base,
        "dataset_id": args.dataset_id,
        "levels": [],
        "scheduled_start": args.start_at.isoformat() if args.start_at else None,
        "verification": args.verification,
    }
    write_json(args.out / "run.json", metadata)
    record("steady_preparing", run_id=run_id, dataset_id=args.dataset_id)
    docs = load_pool(args, samples, run_id, record)
    reused = sum(doc.is_reparse for doc in docs.values())
    metadata.update(prepared_documents=len(docs), reused_documents=reused)
    write_json(args.out / "run.json", metadata)
    print(f"{args.label} 就绪 {len(docs)} 份文档，其中 {reused} 份复用已有文档", flush=True)
    if args.start_at:
        remaining = (args.start_at - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise ValueError("预上传结束时已错过 --start-at。请为两个环境重新安排开跑时间")
        print(f"{args.label} 等待 {args.start_at.isoformat()} 开跑", flush=True)
        time.sleep(remaining)
    stop = threading.Event()
    peaks = {}
    monitor = None
    if args.verification == "worker_logs" and args.metrics:
        monitor = threading.Thread(target=sample_models, args=(args.metrics, args.poll, stop, record, peaks), daemon=True)
        monitor.start()
    try:
        for level in args.levels:
            result = run_level(args, level, docs, record)
            metadata["levels"].append(result)
            write_json(args.out / "run.json", metadata)
            if result["stop_reason"] != "measurement_finished":
                break
    finally:
        if monitor:
            stop.set()
            monitor.join()
        if args.verification == "worker_logs":
            metadata["model_sample_peaks"] = peaks
        write_json(args.out / "run.json", metadata)
        report(args.out)
    if args.verification == "worker_logs":
        if args.worker_log:
            write_summary(args.out, args.worker_log, args.log_utc_offset)
        else:
            print(f"运行记录位于 {args.out}。用 audit 关联 worker 日志后确认完整交付页数。", flush=True)
    return 0 if all(level["stop_reason"] == "measurement_finished" for level in metadata["levels"]) else 1


def main(target: Target | None = None, argv: list[str] | None = None, *, report=write_summary):
    verification = target.verification if target else "worker_logs"
    description = __doc__ if target is None else f"MedLinkAI {target.label} · {target.base} · dataset {target.dataset_id} · {verification}"
    parser = argparse.ArgumentParser(description=description)
    commands = parser.add_subparsers(dest="mode", required=True)
    plan_parser = commands.add_parser("plan", help="仅检查本地样本及档位")
    check_parser = commands.add_parser("check", help="只读检查目标知识库与鉴权")
    run_parser = commands.add_parser("run", help="预上传独立副本并执行压测")
    run_parser.add_argument("--out", type=Path, required=target is None)
    run_parser.set_defaults(verification=verification, metrics=[], worker_log=[], log_utc_offset="+08:00")
    if verification == "worker_logs":
        audit_parser = commands.add_parser("audit", help="用 worker 日志核验已记录的端到端交付")
        audit_parser.add_argument("--out", type=Path, required=True)
        for cmd in (run_parser, audit_parser):
            cmd.add_argument("--worker-log", action="append", default=[], required=cmd is audit_parser, metavar="GLOB")
            cmd.add_argument("--log-utc-offset", default="+08:00", help="worker 日志及无时区的 process_begin_at 所用时区")
        run_parser.add_argument("--metrics", action="append", default=[], metavar="NAME=METRICS_URL")
    for cmd in (plan_parser, run_parser):
        cmd.add_argument("--pdf-dir", type=Path, default=DEFAULT_PDF_DIR)
        cmd.add_argument("--levels", type=int, nargs="+", default=list(target.levels) if target else [15, 20], help="按顺序执行的在途文档数（默认 %(default)s）")
        cmd.add_argument("--copies", type=int, default=target.copies_per_sample if target else 2, help="新样本最多预上传的独立轮转文档数（默认 %(default)s）")
        cmd.add_argument("--seed", type=int, default=42)
        cmd.add_argument("--warmup-minutes", type=float, default=25)
        cmd.add_argument("--windows", type=int, default=target.windows_per_level if target else 2, help="每档连续计量的 25 分钟窗口数（默认 %(default)s）")
    if target is None:
        run_parser.add_argument("--label", required=True, help="用于输出的环境标签，如 test 或 prod")
        for cmd in (run_parser, check_parser):
            cmd.add_argument("--base", required=True, help="MedLinkAI HTTP(S) 根地址")
            cmd.add_argument("--dataset-id", required=True, help="目标环境的压测知识库 ID")
    else:
        for cmd in (plan_parser, run_parser, check_parser):
            cmd.set_defaults(label=target.label, base=target.base, dataset_id=target.dataset_id)
            if target.allow_target_override:
                cmd.add_argument("--base", help="MedLinkAI HTTP(S) 根地址（默认 %(default)s）")
                cmd.add_argument("--dataset-id", help="目标环境的压测知识库 ID（默认 %(default)s）")
    run_parser.add_argument("--start-at", help="两环境可共用的首档开始时间，ISO 8601 格式且包含时区")
    run_parser.add_argument("--case-profiles", type=Path)
    run_parser.add_argument("--existing-docs", type=Path, help="已核对的专用压测副本映射，命中样本直接重解析")
    run_parser.add_argument("--poll", type=float, default=5)
    run_parser.add_argument("--job-timeout-minutes", type=float, default=90)
    args = parser.parse_args(argv)
    try:
        if args.mode in ("run", "audit") and not re.fullmatch(r"[+-](?:0\d|1[0-4]):[0-5]\d", args.log_utc_offset):
            raise ValueError("--log-utc-offset 应为 +08:00 或 +00:00 等格式")
        if args.mode == "audit":
            write_summary(args.out, args.worker_log, args.log_utc_offset)
            return 0
        if args.mode in ("run", "check") or target is not None:
            args.base = args.base.rstrip("/")
            if http_url(args.base).path or not re.fullmatch(r"[\w-]+", args.dataset_id):
                raise ValueError("--base 必须为根地址，--dataset-id 必须为知识库 ID")
        if args.mode == "check":
            check_dataset(args.base, args.dataset_id)
            print(f"知识库可读取：{args.base} · {args.dataset_id}")
            return 0
        samples = ordered_samples(load_samples(args.pdf_dir), args.seed)
        if not 1 <= args.copies <= 10 or not 1 <= args.windows <= 20 or not math.isfinite(args.warmup_minutes) or args.warmup_minutes < 0:
            raise ValueError("请设置有效的副本数、预热时长和计量窗口数")
        if len(set(args.levels)) != len(args.levels) or any(not 1 <= level <= min(MAX_DOCUMENTS, len(samples)) for level in args.levels):
            raise ValueError(f"并发档位需互异且在 1–{min(MAX_DOCUMENTS, len(samples))} 之间")
        plan = {
            "seed": args.seed,
            "copies_per_sample": args.copies,
            "requested_levels": args.levels,
            "warmup_minutes": args.warmup_minutes,
            "window_seconds": WINDOW_SECONDS,
            "windows_per_level": args.windows,
            "inventory": [{"sample": item.alias, "pages": item.pages, "sha256": item.sha256} for item in samples],
        }
        if args.mode == "plan":
            if target:
                plan["target"] = {"label": args.label, "base": args.base, "dataset_id": args.dataset_id, "verification": verification}
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0
        args.existing_docs = read_document_map(args.existing_docs, {sample.alias: sample for sample in samples})
        if args.start_at:
            args.start_at = datetime.fromisoformat(args.start_at)
            if args.start_at.tzinfo is None or args.start_at <= datetime.now(UTC):
                raise ValueError("--start-at 必须是未来时间且包含时区，例如 2026-12-02T14:30:00+08:00")
        if not math.isfinite(args.poll) or args.poll < 1 or not math.isfinite(args.job_timeout_minutes) or args.job_timeout_minutes <= SLA_SECONDS / 60:
            raise ValueError("轮询间隔至少 1 秒，单任务观察时限需大于 25 分钟")
        endpoints = {}
        for item in args.metrics:
            name, _, url = item.partition("=")
            if not name or name in endpoints or http_url(url).path != "/metrics":
                raise ValueError("--metrics 需使用不重复的 NAME=http(s)://HOST:PORT/metrics")
            endpoints[name] = url
        args.metrics = endpoints
        check_dataset(args.base, args.dataset_id)
        if args.out is None:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            args.out = Path(__file__).resolve().parents[2] / ".bench-results" / "medlink-e2e" / args.label / stamp
        print(f"{args.label} 输出目录：{args.out}", flush=True)
        return execute(args, samples, plan, report=report)
    except (ApiError, ImportError, OSError, TypeError, ValueError) as exc:
        parser.exit(2, f"无法完成持续压测：{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
