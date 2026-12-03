"""估算测试环境单个 Qwen3-VL 实例的病案页面并发容量。

依赖 PyMuPDF >= 1.24、Pillow。直接访问 vLLM，绕开文档队列、RAGFlow
限流及后处理。每页执行分类和正文/表格提取，沿用线上渲染参数和请求参数。
延迟包含两次调用和网络开销，JPEG 渲染及压缩在计时前完成。
测量窗口按完成时间统计吞吐，P95 按窗口内开始的页面统计，包含排空阶段的尾部耗时。
每档复用相同的去重样本顺序，并使用独立的 vLLM 前缀缓存盐值。

默认只显示测试计划。确认后用 --run 发请求，如需改档位可指定 --levels。
结果只保存指标和匿名页面编号。
"""

from __future__ import annotations

import argparse
import ast
import gzip
import hashlib
import json
import os
import random
import re
import secrets
import shlex
import socket
import subprocess
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from math import ceil, isfinite
from pathlib import Path
from threading import Event, Thread
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
DEFAULT_URL = "http://10.16.3.16:8090"
DEFAULT_MODEL = "Qwen/Qwen3-VL-30B-A3B-Instruct-FP8"
PROMPT_NAMES = {"CLASSIFY_PROMPT", "TEXT_PROMPT", "TABLE_PROMPT"}
METRICS = {
    "vllm:num_requests_running": "running",
    "vllm:num_requests_waiting": "waiting",
    "vllm:kv_cache_usage_perc": "kv_cache",
    "vllm:num_preemptions_total": "preemptions",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_url(url: str, timeout: float, payload: dict | None = None):
    headers = {}
    if key := os.getenv("VL_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode()
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(Request(url, data=data, headers=headers), timeout=timeout) as response:
        return response.read()


def load_prompts() -> dict[str, str]:
    # 只读解析器的字符串常量，避免导入流水线和模型依赖。
    parser = ROOT / "deepdoc" / "parser" / "qwen_vl_parser.py"
    prompts = {}
    for node in ast.parse(parser.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            name = node.targets[0]
            if isinstance(name, ast.Name) and name.id in PROMPT_NAMES:
                prompts[name.id] = ast.literal_eval(node.value)
    if prompts.keys() != PROMPT_NAMES:
        raise ValueError("页面提示词常量不完整")
    return prompts


def prepare_pages(pdf_dir: Path, seed: int) -> list[tuple[str, str]]:
    import pymupdf
    from PIL import Image

    spec = spec_from_file_location("vl_image_prep", ROOT / "rag/flow/extractor/vl_image_prep.py")
    prep = module_from_spec(spec)
    spec.loader.exec_module(prep)
    pdf_hashes, image_hashes = set(), set()
    images = []
    pdfs = sorted(path for path in pdf_dir.iterdir() if path.suffix.lower() == ".pdf")
    for path in pdfs:
        if path.stem.endswith(" - 副本"):
            continue
        with path.open("rb") as stream:
            file_hash = hashlib.file_digest(stream, "sha256").digest()
        if file_hash in pdf_hashes:
            continue
        pdf_hashes.add(file_hash)
        with pymupdf.open(path) as pdf:
            for page in pdf:
                pix = page.get_pixmap(dpi=200, colorspace=pymupdf.csRGB)
                with Image.frombytes("RGB", (pix.width, pix.height), pix.samples) as image:
                    buf = BytesIO()
                    image.save(buf, format="JPEG", quality=90)
                image_bytes = prep.downscale_vl_image(buf.getvalue())
                image_hash = hashlib.sha256(image_bytes).digest()
                if image_hash not in image_hashes:
                    image_hashes.add(image_hash)
                    page_id = f"D{len(pdf_hashes):02d}-P{page.number + 1:03d}"
                    images.append((page_id, prep.vl_image_data_url(image_bytes)))
    random.Random(seed).shuffle(images)
    print(f"样本：{len(pdf_hashes)} 份 PDF，{len(images)} 个去重页面")
    return images


def read_metrics(url: str) -> dict[str, float]:
    values = {}
    for line in open_url(f"{url}/metrics", timeout=10).decode().splitlines():
        name = re.match(r"(vllm:\w+)(?:\{[^}]*\})?\s+(\S+)", line)
        if name and name[1] in METRICS:
            key = METRICS[name[1]]
            values[key] = values.get(key, 0.0) + float(name[2])
    if not {"running", "waiting"} <= values.keys():
        raise ValueError("缺少 vLLM running/waiting 指标")
    return values


class InvalidOutput(ValueError):
    pass


def completion(args, image_url: str, prompt: str, salt: str):
    payload = {
        "model": args.model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": image_url}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "temperature": 0,
        "max_tokens": 16384,
        "cache_salt": salt,
    }
    body = json.loads(open_url(f"{args.base_url}/v1/chat/completions", args.request_timeout, payload))
    choice = body["choices"][0]
    content = choice["message"]["content"]
    if choice["finish_reason"] != "stop":
        raise InvalidOutput("truncated" if choice["finish_reason"] == "length" else "finish_reason")
    if not isinstance(content, str) or not content.strip():
        raise InvalidOutput("empty_output")
    return content, (body.get("usage") or {}).get("completion_tokens", 0) or 0


@dataclass
class PageResult:
    page_id: str
    started_at: float
    finished_at: float
    status: str
    phase: str
    page_type: str | None
    request_count: int
    output_tokens: int
    error_type: str | None = None


def run_page(args, page, prompts, salt) -> PageResult:
    page_id, image_url = page
    start = time.monotonic()
    phase, status, page_type = "classify", "ok", None
    error_type = None
    requests_sent, output_tokens = 1, 0
    try:
        raw, output_tokens = completion(args, image_url, prompts["CLASSIFY_PROMPT"], salt)
        raw = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw)
        try:
            obj = json.loads(raw)
            page_type = obj.get("type", "").lower()
        except (ValueError, AttributeError):
            # 与解析器保持一致，无法解码 JSON 时按关键词分流。
            page_type = "table" if "table" in raw.lower() else "text"
        page_type = "table" if page_type == "table" else "text"
        phase, requests_sent = "extract", 2
        _, tokens = completion(args, image_url, prompts[f"{page_type.upper()}_PROMPT"], salt)
        output_tokens += tokens
    except InvalidOutput as exc:
        status = str(exc)
    except HTTPError as exc:
        status = f"http_{exc.code}"
        exc.close()
    except (URLError, OSError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        status = "timeout" if isinstance(reason, (TimeoutError, socket.timeout)) else "transport_error"
        error_type = type(reason).__name__
    except (ValueError, KeyError, IndexError, TypeError):
        status = "invalid_response"
    return PageResult(page_id, start, time.monotonic(), status, phase, page_type, requests_sent, output_tokens, error_type)


def infrastructure_failure(result: PageResult) -> bool:
    return result.status.startswith("http_") or result.status in {"timeout", "transport_error", "invalid_response"}


def sample_metrics(args, start, stop, unavailable, metrics, errors):
    consecutive_failures = 0
    while not stop.is_set():
        try:
            values = read_metrics(args.base_url)
        except (URLError, OSError, ValueError) as exc:
            errors.append({"second": round(time.monotonic() - start, 2), "error": type(exc).__name__})
            consecutive_failures += 1
            if consecutive_failures >= 3:
                unavailable.set()
                return
        else:
            metrics.append({"second": round(time.monotonic() - start, 2), **values})
            consecutive_failures = 0
        stop.wait(args.metrics_interval)


def run_level(args, level, images, prompts, baseline):
    salt = secrets.token_urlsafe(32)
    pending = set()
    results, metrics, metrics_errors = [], [], []
    pages = iter(images)
    stop_reason = None
    drain_transport_errors = 0
    start = time.monotonic()
    measure_start = start + args.fill_seconds
    deadline = measure_start + args.measure_seconds
    measure_end = deadline
    stop_monitor, metrics_unavailable = Event(), Event()
    monitor = Thread(target=sample_metrics, args=(args, start, stop_monitor, metrics_unavailable, metrics, metrics_errors))
    monitor.start()
    try:
        with ThreadPoolExecutor(max_workers=level) as executor:
            while True:
                now = time.monotonic()
                if metrics_unavailable.is_set() and not stop_reason and now < deadline:
                    stop_reason, measure_end = "metrics_unavailable", now
                while not stop_reason and now < deadline and len(pending) < level:
                    page = next(pages, None)
                    if page is None:
                        stop_reason, measure_end = "sample_exhausted", now
                        break
                    pending.add(executor.submit(run_page, args, page, prompts, salt))
                    now = time.monotonic()
                if not pending:
                    break
                poll_timeout = min(1, deadline - now) if not stop_reason and now < deadline else 1
                done, pending = wait(pending, timeout=poll_timeout, return_when=FIRST_COMPLETED)
                for future in done:
                    result = future.result()
                    results.append(result)
                    # 单个排空期连接异常不截断已经结束的测量窗口。
                    # 后续档仍须通过引擎空闲检查。
                    if result.finished_at >= deadline and stop_reason is None and result.status in {"timeout", "transport_error"}:
                        drain_transport_errors += 1
                        if drain_transport_errors == 1 or args.continue_after_drain_errors:
                            continue
                    if infrastructure_failure(result) and stop_reason in (None, "sample_exhausted"):
                        stop_reason = result.status
                        measure_end = min(measure_end, result.finished_at)
    finally:
        stop_monitor.set()
        monitor.join()
    summary = summarize_level(level, start, measure_start, measure_end, stop_reason, results, baseline, metrics)
    summary["metrics_errors"] = metrics_errors
    return summary


def summarize_level(level, start, measure_start, measure_end, stop_reason, results, baseline, metrics):
    measured = [r for r in results if measure_start <= r.finished_at < measure_end]
    ok = [r for r in measured if r.status == "ok"]
    elapsed = sorted(r.finished_at - r.started_at for r in results if measure_start <= r.started_at < measure_end and r.status == "ok")
    statuses = Counter(r.status for r in results)
    duration = max(0.0, measure_end - measure_start)
    steady = [m for m in metrics if measure_start - start <= m["second"] < measure_end - start]
    preemptions = [m["preemptions"] for m in metrics if "preemptions" in m]
    return {
        "level": level,
        "stop_reason": stop_reason,
        "measurement_seconds": round(duration, 2),
        "measured_pages": len(measured),
        "measured_success_pages": len(ok),
        "pages_per_minute": round(len(ok) * 60 / duration, 2) if duration else None,
        "latency_samples": len(elapsed),
        "p50_page_seconds": round(elapsed[ceil(len(elapsed) * 0.50) - 1], 2) if elapsed else None,
        "p95_page_seconds": round(elapsed[ceil(len(elapsed) * 0.95) - 1], 2) if elapsed else None,
        "whole_round_pages": len(results),
        "whole_round_failure_pct": round(100 * (len(results) - statuses["ok"]) / len(results), 2) if results else None,
        "page_status_counts": dict(statuses),
        "running_peak": max((m["running"] for m in steady), default=None),
        "waiting_peak": max((m["waiting"] for m in steady), default=None),
        "kv_cache_peak": max((m["kv_cache"] for m in steady if "kv_cache" in m), default=None),
        "preemptions_delta": round(preemptions[-1] - baseline["preemptions"]) if preemptions and "preemptions" in baseline and preemptions[-1] >= baseline["preemptions"] else None,
        "metrics": metrics,
        "pages": [
            {
                **asdict(r),
                "started_at": round(r.started_at - start, 2),
                "finished_at": round(r.finished_at - start, 2),
                "seconds": round(r.finished_at - r.started_at, 2),
            }
            for r in sorted(results, key=lambda item: item.finished_at)
        ],
    }


def estimate(rounds: list[dict], args) -> dict:
    usable = [
        r
        for r in rounds
        if r["stop_reason"] in (None, "sample_exhausted")
        and r["measurement_seconds"] >= args.measure_seconds / 2
        and r["measured_success_pages"] >= args.min_completed
        and r["running_peak"] is not None
    ]
    if not usable:
        return {"reason": "有效观测不足，无法估算"}
    best = max(usable, key=lambda r: r["pages_per_minute"])
    near = next(r for r in usable if r["pages_per_minute"] >= best["pages_per_minute"] * 0.9)
    summary = {
        "highest_evaluable_level": usable[-1]["level"],
        "peak_throughput_level": best["level"],
        "peak_pages_per_minute": best["pages_per_minute"],
        "first_level_within_90pct_of_peak": near["level"],
        "largest_observed_vllm_running": max(r["running_peak"] for r in usable),
    }
    if args.max_p95 is not None:
        passing = [r["level"] for r in usable if r["latency_samples"] >= args.min_completed and r["p95_page_seconds"] <= args.max_p95 and r["whole_round_failure_pct"] <= args.max_failure_pct]
        summary["highest_level_meeting_budgets"] = max(passing, default=None)
    return summary


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", action="store_true", help="实际向模型发请求")
    parser.add_argument("--pdf-dir", type=Path, default=HERE.parent / "docs")
    parser.add_argument("--base-url", default=DEFAULT_URL, help="直连 vLLM 的根 URL，包含端口")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--levels", default="8,16,32,64,96,104,128,160,192,224,256")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--fill-seconds", type=float, default=30)
    parser.add_argument("--measure-seconds", type=float, default=180)
    parser.add_argument("--metrics-interval", type=float, default=2)
    parser.add_argument("--request-timeout", type=float, default=300)
    parser.add_argument("--min-completed", type=int, default=20, help="纳入容量估算的最少成功测量页数")
    parser.add_argument("--max-p95", type=float, help="可选验收线，页耗时 P95 秒数上限")
    parser.add_argument("--max-failure-pct", type=float, help="可选验收线，全轮失败页百分比上限")
    parser.add_argument("--continue-after-drain-errors", action="store_true", help="测量结束后的连接异常计入失败率，模型排空后继续下一档")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--ssh-target", help="将页图经 SSH 传入节点内存，在节点本机发请求")
    parser.add_argument("--ssh-identity", type=Path, help="SSH 私钥路径，可选")
    args = parser.parse_args()
    try:
        args.levels = [int(s) for s in args.levels.split(",")]
    except ValueError:
        parser.error("--levels 需要逗号分隔的整数")
    if min(args.levels) < 1 or args.levels != sorted(set(args.levels)):
        parser.error("--levels 必须是严格递增的正整数")
    durations = (args.fill_seconds, args.measure_seconds, args.metrics_interval, args.request_timeout)
    if not all(map(isfinite, durations)) or min(*durations[1:], args.min_completed) <= 0 or args.fill_seconds < 0:
        parser.error("测量时长、采样间隔、请求超时和最少完成页数必须为正，预热时长可为 0")
    if (args.max_p95 is None) != (args.max_failure_pct is None):
        parser.error("验收线需同时指定 --max-p95 和 --max-failure-pct")
    if args.max_p95 is not None and (not 0 < args.max_p95 < float("inf") or not 0 <= args.max_failure_pct <= 100):
        parser.error("验收线超出有效范围")
    args.base_url = args.base_url.rstrip("/")
    return args


def run_benchmark(args, images, prompts, on_start, on_result) -> str | None:
    try:
        models = json.loads(open_url(f"{args.base_url}/v1/models", timeout=5))
        if args.model not in {model["id"] for model in models["data"]}:
            raise ValueError("模型 ID 与该端点 /v1/models 不匹配")
        for level in args.levels:
            baseline = read_metrics(args.base_url)
            # 请求已返回后引擎指标可能晚于客户端收敛。
            for _ in range(30):
                if not (baseline["running"] or baseline["waiting"]):
                    break
                time.sleep(2)
                baseline = read_metrics(args.base_url)
            if baseline["running"] or baseline["waiting"]:
                return "engine_busy_before_round"
            on_start(level)
            result = run_level(args, level, images, prompts, baseline)
            on_result(result)
            if result["stop_reason"] not in (None, "sample_exhausted"):
                return result["stop_reason"]
    except (URLError, OSError, ValueError, KeyError) as exc:
        return f"observation_{type(exc).__name__}"
    return None


def run_remote(args, images, prompts, on_start, on_result):
    # 页图只驻留内存。远端临时保留匿名统计，便于 SSH 断开后重新读取。
    job_path = f"/tmp/medlink-vl-capacity-{secrets.token_hex(8)}"
    runner = """
import gzip, json, os, sys, types
stream = gzip.GzipFile(fileobj=sys.stdin.buffer)
header = json.loads(stream.readline())
module = types.ModuleType("vl_page_load")
module.__file__ = "/tmp/vl_page_capacity/test/document/badcase/benchmark.py"
sys.modules[module.__name__] = module
exec(compile(header["source"], module.__file__, "exec"), module.__dict__)
images = [json.loads(line) for line in stream]
job_path = header["job_path"]
os.mkdir(job_path, mode=0o700)
if os.fork():
    sys.exit(0)
os.setsid()
with open(os.devnull, "r+b", buffering=0) as devnull:
    for fd in (0, 1, 2):
        os.dup2(devnull.fileno(), fd)
with open(job_path + "/events.jsonl", "w", encoding="utf-8", buffering=1) as events:
    def emit(kind, payload):
        events.write(json.dumps({"kind": kind, "payload": payload}) + "\\n")
    try:
        reason = module.run_benchmark(
            types.SimpleNamespace(**header["config"]), images, header["prompts"],
            lambda level: emit("start", level), lambda row: emit("result", row),
        )
    except Exception as exc:
        reason = "worker_" + type(exc).__name__
    emit("finish", reason)
"""
    config = {name: getattr(args, name) for name in ("base_url", "model", "request_timeout", "levels", "fill_seconds", "measure_seconds", "metrics_interval", "continue_after_drain_errors")}
    command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3"]
    if args.ssh_identity:
        command += ["-i", str(args.ssh_identity)]
    command += ["--", args.ssh_target]
    print(f"节点临时统计目录 {job_path}", flush=True)
    with subprocess.Popen([*command, f"python3 -u -B -c {shlex.quote(runner)}"], stdin=subprocess.PIPE) as proc:
        try:
            with gzip.GzipFile(fileobj=proc.stdin, mode="wb", compresslevel=1) as stream:
                header = {"source": Path(__file__).read_text(encoding="utf-8"), "config": config, "prompts": prompts, "job_path": job_path}
                stream.write(json.dumps(header).encode() + b"\n")
                for image in images:
                    stream.write(json.dumps(image).encode() + b"\n")
        except BrokenPipeError:
            # 可能在节点已接收完整输入后才断开，继续查找节点侧记录。
            pass
        finally:
            with suppress(BrokenPipeError):
                proc.stdin.close()
        proc.wait()

    remote_file = shlex.quote(f"{job_path}/events.jsonl")
    next_line = 1
    last_connection = time.monotonic()
    while time.monotonic() - last_connection < 180:
        try:
            response = subprocess.run(
                [*command, f"tail -n +{next_line} -- {remote_file}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=True,
            )
        except (subprocess.SubprocessError, OSError):
            time.sleep(10)
            continue
        last_connection = time.monotonic()
        for line in response.stdout.splitlines(keepends=True):
            if not line.endswith(b"\n"):
                break
            event = json.loads(line)
            next_line += 1
            if event["kind"] == "start":
                on_start(event["payload"])
            elif event["kind"] == "result":
                on_result(event["payload"])
            elif event["kind"] == "finish":
                try:
                    subprocess.run(
                        [*command, f"rm -- {remote_file} && rmdir -- {shlex.quote(job_path)}"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                        check=True,
                    )
                except (subprocess.SubprocessError, OSError):
                    print(f"节点仍保留匿名统计 {job_path}", flush=True)
                return event["payload"]
        time.sleep(10)
    return "ssh_results_unreachable"


def main() -> int:
    args = parse_args()
    print(f"模型 {args.model} @ {args.base_url} | 并发页 {args.levels}")
    print(f"样本目录 {args.pdf_dir} | 每档填充 {args.fill_seconds:g}s，测量 {args.measure_seconds:g}s，之后排空")
    if not args.run:
        print("仅展示计划。添加 --run 后才读取 PDF 和请求模型。")
        return 0
    images = prepare_pages(args.pdf_dir, args.seed)
    if len(images) <= args.levels[-1]:
        raise SystemExit("去重后页面不足以填满最高档并连续补页，请调整 --levels")
    prompts = load_prompts()
    report = {"config": vars(args), "unique_pages": len(images), "rounds": [], "stop_reason": None}
    output = args.output or HERE / "results" / f"{datetime.now():%Y%m%d_%H%M%S}.json"
    output.parent.mkdir(parents=True, exist_ok=True)

    def save():
        report["estimate"] = estimate(report["rounds"], args)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    def on_start(level):
        print(f"开始 {level} 页并发档", flush=True)

    def on_result(result):
        report["rounds"].append(result)
        print(json.dumps({k: v for k, v in result.items() if k not in ("pages", "metrics")}, ensure_ascii=False))
        save()

    runner = run_remote if args.ssh_target else run_benchmark
    try:
        report["stop_reason"] = runner(args, images, prompts, on_start, on_result)
    except (OSError, ValueError) as exc:
        report["stop_reason"] = f"runner_{type(exc).__name__}"
    finally:
        save()
        print(f"估算结果 {report['estimate']}，明细 {output}")
    return int(bool(report["stop_reason"]))


if __name__ == "__main__":
    raise SystemExit(main())
