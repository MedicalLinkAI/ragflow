"""Compare SmartSplitter input budgets against a 600-second single request target."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import math
import os
import time
from collections import Counter
from pathlib import Path

from benchmark_smart_splitter import Benchmark, read_metrics


DEADLINE_SECONDS = 600
SOURCE_IDS = ("D02", "D04", "D10", "D06", "D08", "D12", "D11", "D13")
START_FRACTIONS = (0, 0, 0, 0.25, 0.25, 0, 0, 0.25)


def make_input(bench, source, cap, fraction):
    grouped = {}
    for box in source["input"]["json"]:
        positions = box.get("positions")
        if not positions:
            raise ValueError("OCR box has no page")
        grouped.setdefault(positions[0][0], []).append(box)
    pages = sorted(grouped)
    if source["tokenizer_input_tokens"] <= cap:
        return {**source, "first_page": pages[0], "last_page": pages[-1]}

    first = int(len(pages) * fraction)
    candidates = pages[first:]
    left, right = 1, len(candidates)
    best = None
    while left <= right:
        end = (left + right) // 2
        boxes = [box for page in candidates[:end] for box in grouped[page]]
        tokens = bench.count_prompt_tokens(boxes)
        if tokens is None:
            raise RuntimeError("Model tokenizer unavailable")
        if tokens <= cap:
            best = (end, boxes, tokens)
            left = end + 1
        else:
            right = end - 1
    if best is None:
        raise ValueError("Single page exceeds requested budget")
    end, boxes, tokens = best
    return {
        **source,
        "input": {**source["input"], "json": boxes},
        "bbox_count": len(boxes),
        "tokenizer_input_tokens": tokens,
        "first_page": candidates[0],
        "last_page": candidates[end - 1],
    }


async def match_idle(bench):
    deadline = time.monotonic() + 60
    while True:
        status = await asyncio.to_thread(read_metrics, bench.engine_pids)
        if len(status) == 2 and all(not values["num_requests_running"] and not values["num_requests_waiting"] for values in status.values()):
            return status
        if time.monotonic() >= deadline:
            return status
        await asyncio.sleep(5)


async def run_batch(bench, documents, cap, level):
    before = await match_idle(bench)
    start = time.monotonic()
    slots = asyncio.Semaphore(level)
    samples = []
    stop = asyncio.Event()

    async def observe():
        while not stop.is_set():
            status = await asyncio.to_thread(read_metrics, bench.engine_pids)
            samples.append({"seconds": round(time.monotonic() - start, 3), "engines": status})
            try:
                await asyncio.wait_for(stop.wait(), timeout=5)
            except TimeoutError:
                pass

    async def one(doc):
        async with slots:
            row = await bench.run_document(doc, single_request_seconds=DEADLINE_SECONDS)
        row.update({key: doc[key] for key in ("tokenizer_input_tokens", "first_page", "last_page")})
        row["started"] = round(row["started"] - start, 3)
        row["ended"] = round(row["ended"] - start, 3)
        for request in row["requests"]:
            request["started"] = round(request["started"] - start, 3)
        if len(row["requests"]) > 1:
            raise RuntimeError("Single request mode sent more than one HTTP request")
        print("request", cap, level, row["id"], row["tokenizer_input_tokens"], row["status"], row["seconds"], flush=True)
        return row

    print("batch", cap, level, "cases", len(documents), "baseline", {name: [v["num_requests_running"], v["num_requests_waiting"]] for name, v in before.items()}, flush=True)
    observer = asyncio.create_task(observe())
    try:
        rows = await asyncio.gather(*(one(doc) for doc in documents))
    finally:
        stop.set()
        await observer
    good = [r for r in rows if r["status"] == "ok" and r["seconds"] <= DEADLINE_SECONDS]
    valid_seconds = sorted(r["seconds"] for r in good)
    received = sum(bool(r["requests"] and r["requests"][0].get("http_status") == 200 and r["seconds"] <= DEADLINE_SECONDS) for r in rows)
    return {
        "input_cap_tokens": cap,
        "concurrency": level,
        "completed_within_budget": len(good),
        "http_200_within_budget": received,
        "success_p95_seconds": valid_seconds[math.ceil(len(good) * 0.95) - 1] if good else None,
        "status_counts": dict(Counter(r["status"] for r in rows)),
        "elapsed_seconds": max(r["ended"] for r in rows),
        "baseline": before,
        "metrics": samples,
        "rows": rows,
    }


async def run(args):
    bench = Benchmark(args.work_dir)
    settings = await bench.client_settings()
    assert settings["request_timeout_seconds"] == DEADLINE_SECONDS
    report = {"client": {"request_timeout_seconds": DEADLINE_SECONDS, "sdk_max_retries": 0, "component_correction": False}, "model": bench.splitter_config["llm_id"], "rounds": []}
    print("client", json.dumps(report["client"]), flush=True)

    docs = []
    for source in SOURCE_IDS:
        with gzip.open(args.work_dir / "ocr" / f"{source}.json.gz", "rt", encoding="utf-8") as stream:
            docs.append(json.load(stream))

    banks = {}

    async def test(cap, level):
        if cap not in banks:
            banks[cap] = await asyncio.gather(*(asyncio.to_thread(make_input, bench, doc, cap, fraction) for doc, fraction in zip(docs, START_FRACTIONS, strict=True)))
        result = await run_batch(bench, banks[cap], cap, level)
        report["rounds"].append(result)
        pending = args.output.with_suffix(".tmp")
        pending.write_text(json.dumps(report, indent=2), encoding="utf-8")
        pending.replace(args.output)
        print("result", json.dumps({k: v for k, v in result.items() if k not in {"rows", "metrics", "baseline"}}), flush=True)
        return result

    if args.pairs:
        for cap, concurrency in args.pairs:
            await test(cap, concurrency)
        return

    def all_pass(result):
        return result["completed_within_budget"] == len(docs)

    short4 = await test(24000, 4)
    await test(24000, 8)
    mid4 = await test(32000, 4)
    await test(32000, 8)
    if not all_pass(short4):
        conservative = await test(16000, 4)
        if not all_pass(conservative):
            await test(16000, 2)
    elif all_pass(mid4):
        await test(48000, 4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work_dir", type=Path, help="Existing benchmark directory with OCR snapshots")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pairs", help="Comma-separated input-cap:concurrency pairs for a follow-up run")
    args = parser.parse_args()
    if args.pairs:
        try:
            args.pairs = [tuple(map(int, item.split(":"))) for item in args.pairs.split(",")]
        except ValueError:
            parser.error("--pairs expects positive integer input-cap:concurrency values")
        if any(len(pair) != 2 or min(pair) < 1 or pair[1] > len(SOURCE_IDS) for pair in args.pairs):
            parser.error("--pairs expects a positive input cap and concurrency from 1 to 8")
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run(args))
    except Exception as exc:
        print("benchmark_error", type(exc).__name__, flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
