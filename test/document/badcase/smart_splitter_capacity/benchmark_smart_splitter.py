"""Run the deployed MedLink Parser and SmartSplitter on a test node.

Use the RAGFlow worker virtualenv and environment. Input PDF files and the OCR
cache belong in a private working directory. Reports contain only measurements.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import math
import os
import random
import re
import subprocess
import time
from collections import Counter
from copy import deepcopy
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener


CANVAS_ID = "3be6fcd058ce11f1ab13b5606b24de97"
PARSER_ID = "Parser:MedLink"
SPLITTER_ID = "SmartSplitter:MedLink"
ENGINE_PORTS = {
    "qwen3.8-27b-UgiHn-run-0": 42061,
    "qwen3.8-27b-v84Fp-run-0": 42015,
}
METRIC_NAMES = {
    "num_requests_running",
    "num_requests_waiting",
    "kv_cache_usage_perc",
    "prompt_tokens_total",
    "generation_tokens_total",
    "prefix_cache_hits_total",
    "prefix_cache_queries_total",
    "num_preemptions_total",
}
METRIC_LINE = re.compile(r"^vllm:(\w+)(?:\{[^}]*\})?\s+(\S+)")


def read_metrics(engine_pids):
    results = {}
    for name, pid in engine_pids.items():
        try:
            result = subprocess.run(
                ["nsenter", "-t", pid, "-n", "curl", "--noproxy", "*", "-fsS", "--max-time", "3", f"http://10.16.3.16:{ENGINE_PORTS[name]}/metrics"],
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
            values = {}
            for line in result.stdout.splitlines():
                match = METRIC_LINE.match(line)
                if match and match[1] in METRIC_NAMES:
                    values[match[1]] = values.get(match[1], 0.0) + float(match[2])
            if {"num_requests_running", "num_requests_waiting"} <= values.keys():
                results[name] = values
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return results


class Benchmark:
    def __init__(self, work_dir: Path):
        from common import settings

        settings.init_settings()
        from agent.canvas import Graph
        from api.db.services.canvas_service import UserCanvasService
        from common.token_utils import num_tokens_from_string
        from rag.flow.parser.parser import Parser, ParserParam
        from rag.flow.smart_splitter.smart_splitter import SmartSplitter, SmartSplitterParam, _add_row_markers

        exists, canvas = UserCanvasService.get_by_id(CANVAS_ID)
        if not exists:
            raise LookupError("Canvas missing")
        dsl = json.loads(canvas.dsl) if isinstance(canvas.dsl, str) else canvas.dsl
        components = dsl["components"]
        self.parser_config = components[PARSER_ID]["obj"]["params"]
        self.splitter_config = components[SPLITTER_ID]["obj"]["params"]
        self.tenant = canvas.user_id
        self.work_dir = work_dir
        self.num_tokens = num_tokens_from_string
        self.add_row_markers = _add_row_markers
        self.engine_pids = {}
        for name in ENGINE_PORTS:
            try:
                self.engine_pids[name] = subprocess.check_output(
                    ["docker", "inspect", "-f", "{{.State.Pid}}", name],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=5,
                ).strip()
            except (OSError, subprocess.SubprocessError):
                pass

        class IsolatedCanvas(Graph):
            def callback(self, component_id, progress=None, message=""):
                pass

            def is_canceled(self):
                return False

        self.canvas_type = IsolatedCanvas
        self.parser_type, self.parser_params = Parser, ParserParam
        self.splitter_type, self.splitter_params = SmartSplitter, SmartSplitterParam

    def canvas(self, name):
        canvas = self.canvas_type('{"components":{},"path":[]}', tenant_id=self.tenant)
        canvas._doc_id = None
        canvas._doc_name = name
        canvas._flow_id = CANVAS_ID
        canvas._kb_id = None
        return canvas

    def create_splitter(self, document_id):
        params = self.splitter_params()
        params.update(deepcopy(self.splitter_config))
        return self.splitter_type(self.canvas(document_id), SPLITTER_ID, params)

    async def client_settings(self):
        client = self.create_splitter("benchmark-settings").chat_mdl.mdl
        try:
            timeout = client.async_client.timeout
            timeout = getattr(timeout, "read", timeout)
            return {"request_timeout_seconds": timeout, "sdk_max_retries": client.async_client.max_retries}
        finally:
            await client.async_client.close()
            client.client.close()

    def count_prompt_tokens(self, boxes):
        lines = []
        for index, box in enumerate(boxes):
            text = box.get("text", "").strip()
            if text:
                if "<tr>" in text.lower() and box.get("row_positions"):
                    text = self.add_row_markers(text, index)
                lines.append(f"[BBOX-{index}] {text}")
        if not lines:
            return None
        payload = {
            "model": "qwen3.8-27b",
            "messages": [
                {"role": "system", "content": self.splitter_config["sys_prompt"]},
                {"role": "user", "content": "\n".join(lines)},
            ],
        }
        for port in ENGINE_PORTS.values():
            request = Request(f"http://10.16.3.16:{port}/tokenize", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
            try:
                with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
                    return json.load(response)["count"]
            except (OSError, ValueError, KeyError):
                continue
        return None

    def prepare_document(self, path: Path):
        import fitz

        cache = self.work_dir / "ocr" / f"{path.stem}.json.gz"
        if cache.exists():
            with gzip.open(cache, "rt", encoding="utf-8") as stream:
                return json.load(stream)
        start = time.monotonic()
        params = self.parser_params()
        params.update(deepcopy(self.parser_config))
        parser = self.parser_type(self.canvas(path.stem), PARSER_ID, params)
        parser._pdf(path.name, path.read_bytes())
        boxes = parser.output("json") or []
        if any(box.get("image") or box.get("img_id") for box in boxes):
            raise ValueError("Expected the deployed Qwen PDF Parser's text-only boxes")
        with fitz.open(path) as pdf:
            pages = len(pdf)
        document = {
            "id": path.stem,
            "input": {"name": path.name, "output_format": "json", "json": boxes},
            "pages": pages,
            "bbox_count": len(boxes),
            "ocr_text_pages": len({p[0] for box in boxes for p in box.get("positions", [])}),
            "chars": sum(len(box.get("text", "")) for box in boxes),
            "ocr_seconds": time.monotonic() - start,
        }
        document["tokenizer_input_tokens"] = self.count_prompt_tokens(boxes)
        cache.parent.mkdir(exist_ok=True)
        with gzip.open(cache, "wt", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False)
        print("ocr", json.dumps({k: v for k, v in document.items() if k != "input"}), flush=True)
        return document

    async def run_document(self, document, *, single_request_seconds=None):
        started = time.monotonic()
        requests = []
        component = self.create_splitter(document["id"])
        sdk = component.chat_mdl.mdl.async_client
        active_requests = {}
        if single_request_seconds is not None:
            sdk.max_retries = 0
            component.chat_mdl.mdl.max_retries = 0
            generate = component._generate_async
            called = False

            async def generate_once(*args, **kwargs):
                nonlocal called
                if called:
                    return "**ERROR**: BENCHMARK_CORRECTION_SKIPPED"
                called = True
                return await generate(*args, **kwargs)

            component._generate_async = generate_once

        async def before_request(request):
            record = {"started": time.monotonic()}
            if not requests:
                payload = json.loads(request.content)
                text = "\n".join(m["content"] for m in payload["messages"])
                record["approx_input_tokens"] = self.num_tokens(text)
                record["input_chars"] = len(text)
            active_requests[id(request)] = record
            requests.append(record)

        async def after_response(response):
            record = active_requests.get(id(response.request))
            if record is None:
                return
            record["http_status"] = response.status_code
            try:
                await response.aread()
                body = response.json()
            except (ValueError, OSError):
                return
            usage = body.get("usage") or {}
            record.update({key: usage[key] for key in ("prompt_tokens", "completion_tokens") if key in usage})
            details = usage.get("prompt_tokens_details") or {}
            if "cached_tokens" in details:
                record["cached_prompt_tokens"] = details["cached_tokens"]
            if choices := body.get("choices"):
                record["finish_reason"] = choices[0].get("finish_reason")
            record["response_elapsed"] = round(time.monotonic() - record["started"], 3)

        sdk._client.event_hooks["request"].append(before_request)
        sdk._client.event_hooks["response"].append(after_response)
        try:
            invocation = component.invoke(**document["input"])
            if single_request_seconds is None:
                output = await invocation
            else:
                try:
                    output = await asyncio.wait_for(invocation, timeout=single_request_seconds)
                except TimeoutError:
                    output = {"_ERROR": "TIMEOUT"}
        finally:
            await sdk.close()
            component.chat_mdl.mdl.client.close()
        end = time.monotonic()
        chunks = output.get("chunks") or []
        error = output.get("_ERROR") or ""
        status = "ok"
        if error or not chunks:
            code = re.search(r"SMART_SPLITTER_[A-Z_]+|MAX_RETRIES|TIMEOUT|BENCHMARK_CORRECTION_SKIPPED", error.upper())
            status = code[0] if code else ("error" if error else "no_chunks")
        summary = {
            "id": document["id"],
            "status": status,
            "started": started,
            "ended": end,
            "seconds": round(end - started, 3),
            "requests": requests,
            "chunks": len(chunks),
        }
        segments = [json.loads(chunk.get(component._param.classify_field) or "{}") for chunk in chunks]
        summary["chunk_types"] = dict(Counter(segment.get("type", "unknown") for segment in segments))
        covered = set()
        for segment in segments:
            if "bbox_start" in segment and "bbox_end" in segment:
                covered.update(range(int(segment["bbox_start"]), int(segment["bbox_end"]) + 1))
        summary["bbox_coverage"] = {
            "declared_boxes": len(covered),
            "input_boxes": document["bbox_count"],
            "chunks_without_bbox_range": sum("bbox_start" not in segment or "bbox_end" not in segment for segment in segments),
        }
        return summary

    async def measure(self, level, documents, seconds, warmup_limit, seed):
        rng = random.Random(seed)
        order = sorted(documents, key=lambda doc: doc["chars"])
        groups = [order[len(order) * i // 3 : len(order) * (i + 1) // 3] for i in range(3)]
        for group in groups:
            rng.shuffle(group)
        order = [group[i] for i in range(max(map(len, groups))) for group in groups if i < len(group)]
        start = time.monotonic()
        warm_deadline = start + warmup_limit
        begin = finish = None
        rows, metrics = [], []
        ongoing = set()
        metrics_stop = asyncio.Event()

        async def poll_metrics():
            while not metrics_stop.is_set():
                values = await asyncio.to_thread(read_metrics, self.engine_pids)
                metrics.append({"seconds": round(time.monotonic() - start, 3), "engines": values})
                try:
                    await asyncio.wait_for(metrics_stop.wait(), timeout=5)
                except TimeoutError:
                    pass

        observer = asyncio.create_task(poll_metrics())
        cursor = 0
        try:
            while True:
                now = time.monotonic()
                cutoff = finish if finish is not None else warm_deadline
                while len(ongoing) < level and now < cutoff:
                    document = order[cursor % len(order)]
                    cursor += 1
                    ongoing.add(asyncio.create_task(self.run_document(document)))
                if not ongoing:
                    break
                done, ongoing = await asyncio.wait(ongoing, timeout=2, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    row = task.result()
                    rows.append(row)
                    if begin is None and row["status"] == "ok" and row["ended"] <= warm_deadline:
                        begin = row["ended"]
                        finish = begin + seconds
                    print(f"done c={level} id={row['id']} status={row['status']} s={row['seconds']} http={len(row['requests'])}", flush=True)
        finally:
            metrics_stop.set()
            await observer
        measured = [r for r in rows if begin is not None and begin < r["ended"] <= finish]
        success = [r for r in measured if r["status"] == "ok"]
        finished_ok = sorted(r["seconds"] for r in rows if r["status"] == "ok")
        round_seconds = max((row["ended"] - start for row in rows), default=0)
        for row in rows:
            row["started"] = round(row["started"] - start, 3)
            row["ended"] = round(row["ended"] - start, 3)
            for request in row["requests"]:
                request["started"] = round(request["started"] - start, 3)
        measure_start = None if begin is None else begin - start
        measure_end = None if finish is None else finish - start
        return {
            "level": level,
            "start_monotonic": start,
            "measure_start": measure_start,
            "measure_end": measure_end,
            "success_docs_per_minute": len(success) * 60 / seconds if begin is not None else None,
            "measured_success": len(success),
            "measured_complete": len(measured),
            "round_seconds": round_seconds,
            "whole_round_success_docs_per_minute": len(finished_ok) * 60 / round_seconds if round_seconds else None,
            "round_counts": dict(Counter(r["status"] for r in rows)),
            "http_requests": sum(len(r["requests"]) for r in rows),
            "whole_round_success_p95_seconds": finished_ok[math.ceil(len(finished_ok) * 0.95) - 1] if finished_ok else None,
            "rows": rows,
            "metrics": metrics,
        }


async def run(args):
    bench = Benchmark(args.work_dir)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    report = {"config": vars(args), "model": bench.splitter_config["llm_id"], "canvas": CANVAS_ID, "corpus": [], "rounds": []}
    report["client"] = await bench.client_settings()
    print("client", json.dumps(report["client"]), flush=True)
    path = args.output or args.work_dir / "results.json"

    def save():
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        temporary.replace(path)

    import fitz

    def page_count(pdf):
        with fitz.open(pdf) as source:
            return len(source)

    sources = sorted((args.work_dir / "pdfs").glob("*.pdf"), key=page_count)
    if not sources:
        raise ValueError("No PDFs")
    print("started", report["model"], len(sources), "observed engines", sorted(bench.engine_pids), flush=True)
    pilot = await asyncio.to_thread(bench.prepare_document, sources[0])
    if not pilot["bbox_count"]:
        raise ValueError("No OCR content for the pilot")
    if not args.skip_pilot:
        trial = await bench.run_document(pilot)
        report["pilot"] = trial
        save()
        print("pilot", trial["status"], trial["seconds"], "chunks", trial["chunks"], flush=True)
        if trial["status"] != "ok":
            raise RuntimeError("Pilot failed")
    limit = asyncio.Semaphore(args.ocr_workers)

    async def prepare(pdf):
        async with limit:
            return await asyncio.to_thread(bench.prepare_document, pdf)

    rest = await asyncio.gather(*(prepare(pdf) for pdf in sources[1:]), return_exceptions=True)
    documents = [pilot]
    for pdf, item in zip(sources[1:], rest, strict=True):
        if isinstance(item, BaseException):
            report["corpus"].append({"id": pdf.stem, "preparation_error": type(item).__name__})
            continue
        documents.append(item)
    report["corpus"].extend({k: v for k, v in doc.items() if k != "input"} for doc in documents)
    documents = [doc for doc in documents if doc["bbox_count"]]
    save()
    for level in args.levels:
        print(f"round c={level} fixed_docs={len(documents)}", flush=True)
        result = await bench.measure(level, documents, args.seconds, args.warmup_limit, args.seed)
        report["rounds"].append(result)
        save()
        print(json.dumps({k: v for k, v in result.items() if k not in {"rows", "metrics"}}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work_dir", type=Path)
    parser.add_argument("--levels", default="1,2,4,8,12,16")
    parser.add_argument("--seconds", type=int, default=240)
    parser.add_argument("--warmup-limit", type=int, default=600)
    parser.add_argument("--ocr-workers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, help="Path for this run's statistics")
    parser.add_argument("--skip-pilot", action="store_true", help="Reuse a validated corpus for a follow-up round")
    args = parser.parse_args()
    args.levels = [int(value) for value in args.levels.split(",")]
    if not args.levels or min(args.levels) < 1 or min(args.seconds, args.warmup_limit, args.ocr_workers) < 1:
        parser.error("Expected positive levels, durations and OCR worker count")
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run(args))
    except Exception as exc:
        print("benchmark_error", type(exc).__name__, flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
