"""Verify the boundary waves against observed readiness, page coverage and sync."""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import benchmark_e2e_capacity as benchmark


ROOT = Path(__file__).resolve().parent
BASE = "http://10.16.3.16:3160"
DATASET = "fb850778372011f195bd2a5fbb884e34"
CANVAS_MARK = "021b5087ae22af9d0eb75972906c6aa7"
NODE_SHA = "b7ed75a07"
METRICS = {
    "vl": "http://10.16.3.16:8090/metrics",
    "split-a": "http://10.16.3.16:42061/metrics",
    "split-b": "http://10.16.3.16:42015/metrics",
}
SSH = [
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=7",
    "-i",
    r"C:\Users\Hikaru\.ssh\id_ed25519",
    "root@10.16.3.16",
    "python3 -u -",
]
AUDIT = r'''
import gzip, json, os, re, subprocess
from datetime import datetime
from pathlib import Path

def select(query):
    p = subprocess.run(["docker", "exec", "-i", "kca-postgres", "sh", "-c",
        'exec psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d ragflow_medlink'],
        input="BEGIN READ ONLY;\n"+query+"\nROLLBACK;\n", text=True, capture_output=True, check=True)
    return p.stdout.splitlines()

if not IDS:
    canvas = select("SELECT md5(dsl::text) FROM user_canvas WHERE id='3be6fcd058ce11f1ab13b5606b24de97';")
    head = subprocess.check_output(["git", "-C", "/data/kca/medlink/ragflow", "log", "-1", "--format=%h"], text=True).strip()
    print(json.dumps({"canvas":canvas, "head":head}))
    raise SystemExit(0)

assert all(re.fullmatch(r"[a-f0-9]{32}", value) for value in IDS)
ids = ",".join("'"+value+"'" for value in IDS)
query = """
SELECT json_build_object('doc_id',d.id,'doc_run',d.run,'chunks',d.chunk_num,
 'document_begin',d.process_begin_at,'doc_duration',d.process_duration,
 'task_id',t.id,'queued_ms',t.create_time,'worker_started',t.begin_at,'task_duration',t.process_duration,
 'task_progress',t.progress,'progress_log',t.progress_msg,'log_dsl',l.dsl,'log_end_ms',l.create_time)
FROM document d
LEFT JOIN LATERAL (SELECT * FROM task WHERE doc_id=d.id ORDER BY create_time DESC LIMIT 1) t ON true
LEFT JOIN LATERAL (SELECT * FROM pipeline_operation_log WHERE document_id=d.id ORDER BY create_time DESC LIMIT 1) l ON true
WHERE d.id IN (""" + ids + """);
"""
audit = []
for line in select(query):
    r=json.loads(line)
    progress=r.pop("progress_log") or ""
    r["failure_codes"]=sorted(set(re.findall(r"\b(?:SYNC_[A-Z][A-Z0-9_]+|SMART_SPLITTER_[A-Z][A-Z0-9_]+|PIPELINE_ZERO_CHUNKS)\b",progress)))
    dsl=r.pop("log_dsl")
    if isinstance(dsl, str):
        dsl=json.loads(dsl)
    if not dsl or dsl.get("task_id") != r["task_id"]:
        dsl={}
        r["log_end_ms"]=None
    ends={}
    sync=[]
    for component,value in dsl.get("components",{}).items():
        out=value.get("obj",{}).get("params",{}).get("outputs",{}) or {}
        t0=(out.get("_created_time") or {}).get("value")
        t1=(out.get("_elapsed_time") or {}).get("value")
        if isinstance(t0,(int,float)) and isinstance(t1,(int,float)):
            ends[component]=(t0,t0+t1)
        if component.startswith("Invoke:"):
            reply=(out.get("result") or {}).get("value")
            try: reply=json.loads(reply) if isinstance(reply,str) else reply
            except ValueError: reply=None
            if isinstance(reply,dict):
                failed=reply.get("failed")
                sync.append(dict(component=component,status=reply.get("status"),
                                 failed_count=len(failed) if isinstance(failed,list) else None,
                                 synced_chunks=reply.get("synced_chunks")))
    stages={}
    path=[key for key in dsl.get("path",[]) if key in ends]
    if path:
        end=min(ends[key][0] for key in path)
        for component in path:
            t=ends[component][1]
            if t>=end:
                stages[component]=round(t-end,3)
                end=t
    r.update(path_stage_seconds=stages,sync=sync)
    audit.append(r)
assert audit
cutoff=min(datetime.fromisoformat(r["document_begin"]) for r in audit if r.get("document_begin"))
bound=cutoff.strftime("%Y-%m-%d %H:%M:%S").encode()
tags={(r["doc_id"][:8].encode(),r["task_id"][:8].encode()) for r in audit if r["task_id"]}
counts={k:{"class":set(),"done":set(),"empty":set(),"failed":set()} for k in tags}
timeline={}
date=re.compile(rb"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3}\s+(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\d+\b")
identity=re.compile(rb"\bdoc=([a-f0-9]{8}) task=([a-f0-9]{8})\b")
classified=re.compile(rb"\bpage=(\d+) classify=")
finished=re.compile(rb"\bpage=(\d+) [a-z_]+: (\d+) sections\b")
failed=re.compile(rb"\bpage=(\d+) extraction failed, skipping page\b")
logdir=Path("/data/kca/medlink/ragflow/logs")
for index in range(4):
    for p in logdir.glob("task_executor_medlink_%d.log*" % index):
        if not p.is_file() or p.stat().st_mtime<cutoff.timestamp():
            continue
        open_file=gzip.open if p.suffix==".gz" else open
        with open_file(p,"rb") as stream:
            for line in stream:
                if b" page=" not in line or not (tag:=identity.search(line)) or (key:=tag.groups()) not in counts:
                    continue
                stamp=date.match(line)
                if not stamp or stamp[1]<bound:
                    continue
                if (m:=finished.search(line)):
                    page,n=map(int,m.groups())
                    counts[key]["done"].add(page)
                    if not n:
                        counts[key]["empty"].add(page)
                    timeline.setdefault((*key,page),{})["end"]=line[:23]
                elif (m:=classified.search(line)):
                    page=int(m[1])
                    counts[key]["class"].add(page)
                    timeline.setdefault((*key,page),{})["begin"]=line[:23]
                elif (m:=failed.search(line)):
                    page=int(m[1])
                    counts[key]["failed"].add(page)
                    timeline.setdefault((*key,page),{})["end"]=line[:23]
points=[(tick,delta) for v in timeline.values() if set(v)=={"begin","end"} and v["begin"]<v["end"]
        for tick,delta in ((v["begin"],1),(v["end"],-1))]
peak=active=0
for _,delta in sorted(points):
    active+=delta
    peak=max(peak,active)
print(json.dumps({"audit":audit,"ocr":{"peak_pages_post_classification":peak,"docs":[
  {"doc_prefix":d.decode(),"task_prefix":t.decode(),"classified":len(v["class"]),
   "finished":len(v["done"]),"empty":sorted(v["empty"]),"skipped":sorted(v["failed"])}
   for (d,t),v in sorted(counts.items())]}}))
'''


def remote_audit(doc_ids=()):
    script = f"IDS = {list(doc_ids)!r}\n" + AUDIT
    proc = subprocess.run(SSH, input=script, text=True, encoding="utf-8", capture_output=True, timeout=60, check=True)
    return json.loads(proc.stdout)


def stopped():
    if (ROOT / "stop-ladder").exists():
        raise RuntimeError("The stop marker is present")


def latest_host_sample():
    with (ROOT / "host-samples-dec02.jsonl").open("rb") as stream:
        length = stream.seek(0, os.SEEK_END)
        stream.seek(max(length - 16000, 0))
        for line in reversed(stream.read().splitlines()):
            try:
                return json.loads(line.decode("utf-8-sig"))
            except (UnicodeError, ValueError):
                continue
    return {}


def wait_idle():
    consecutive = 0
    deadline = time.monotonic() + 30 * 60
    while time.monotonic() < deadline:
        stopped()
        try:
            row = latest_host_sample()
            now = datetime.now(timezone.utc)
            workers = row["workers"]
            fresh = (now - datetime.fromisoformat(row["at"])).total_seconds() < 20
            workers_idle = len(workers) == 4 and all(not (w["pending"] or w["lag"] or w["doc_ids"]) and (now - datetime.fromisoformat(w["heartbeat"])).total_seconds() < 60 for w in workers)
            engines_idle = False
            if fresh and workers_idle:
                gauges = [benchmark.read_vllm_metrics(url) for url in METRICS.values()]
                engines_idle = all(not (g["num_requests_running"] or g["num_requests_waiting"]) for g in gauges)
            consecutive = consecutive + 1 if engines_idle else 0
        except (benchmark.ApiError, OSError, ValueError, KeyError):
            consecutive = 0
        if consecutive >= 2:
            state = remote_audit()
            if state != {"canvas": [CANVAS_MARK], "head": NODE_SHA}:
                raise RuntimeError("Deployment changed before the wave")
            return
        time.sleep(5)
    raise RuntimeError("The worker or shared model queues did not become idle")


def read_summary(out):
    deadline = time.monotonic() + 42 * 60
    while time.monotonic() < deadline:
        stopped()
        try:
            return json.loads((out / "summary.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(5)
    raise RuntimeError(f"No valid summary for {out.name}")


def verify(out, summary):
    ids = [row["doc_id"] for row in summary["results"]]
    data = remote_audit(ids)
    audit, ocr = data["audit"], data["ocr"]
    (out / "server-audit.jsonl").write_text("".join(json.dumps(row) + "\n" for row in audit), encoding="utf-8")
    (out / "ocr-audit.json").write_text(json.dumps(ocr) + "\n", encoding="utf-8")
    per_doc = {row["doc_prefix"]: row for row in ocr["docs"]}
    synced = sum(row["doc_run"] == "3" and any(item["status"] == "ok" and item["failed_count"] == 0 and item["synced_chunks"] > 0 for item in row["sync"]) for row in audit)
    covered = 0
    explicit_skips = sum(len(row["skipped"]) for row in ocr["docs"])
    for doc in summary["results"]:
        row = per_doc.get(doc["doc_id"][:8], {})
        covered += row.get("classified") == row.get("finished") == doc["pages"] and not row["skipped"]
    strict = summary["verdict"] == "pass" and synced == covered == summary["documents"]
    record = {
        "wave": out.name,
        "verdict": summary["verdict"],
        "docs": summary["documents"],
        "pages": summary["pages"],
        "elapsed_seconds": summary["ready_latency_max_seconds"],
        "sync_documents": synced,
        "covered_documents": covered,
        "explicit_skips": explicit_skips,
        "ocr_post_classification_peak": ocr["peak_pages_post_classification"],
        "strict_pass": strict,
    }
    with (ROOT / "ladder-audits.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")
    print(json.dumps(record), flush=True)
    if not summary["drained"] or summary["verdict"] == "inconclusive":
        raise RuntimeError(f"{out.name} needs terminal or SLA review")
    if summary["verdict"] == "pass" and not strict and not explicit_skips:
        raise RuntimeError(f"{out.name} needs page coverage or sync evidence")
    return strict


def run(count, label):
    for attempt in range(1, 4):
        wait_idle()
        out = ROOT / (label if attempt == 1 else f"{label}-preflight{attempt}")
        if out.exists():
            raise RuntimeError(f"Existing output for {out.name}")
        args = ["run", "--docs", str(count), "--base", BASE, "--dataset-id", DATASET, "--existing-docs", str(ROOT / "run-reuse-docs.json"), "--out", str(out)]
        for name, url in METRICS.items():
            args.extend(["--metrics", f"{name}={url}"])
        sys.argv = ["benchmark_e2e_capacity.py", *args]
        stopped()
        print(f"Starting {out.name}", flush=True)
        try:
            benchmark.main()
        except SystemExit as exc:
            if exc.code != 2:
                raise
        if (out / "summary.json").is_file():
            return verify(out, read_summary(out))
        if not (out / "events.jsonl").is_file():
            raise RuntimeError(f"No events from {out.name}")
        events = [json.loads(line) for line in (out / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        busy = any(row["event"] == "model_metrics_baseline" and (row["values"]["num_requests_running"] or row["values"]["num_requests_waiting"]) for row in events)
        if not busy or any(row["event"] == "parse_sent" for row in events):
            raise RuntimeError(f"{out.name} stopped before producing a summary")
    raise RuntimeError(f"{label} never found an idle preflight window")


def main():
    first = ROOT / "repeat-09-292-r2"
    success_9b = verify(first, read_summary(first))
    success_10b = run(10, "repeat-10-331-r2")
    success_9c = run(9, "repeat-09-292-r3")
    success_10c = run(10, "repeat-10-331-r3")
    outcome = {"292": [True, success_9b, success_9c], "331": [False, success_10b, success_10c]}
    if not all(outcome["292"]):
        outcome["269"] = [True, run(8, "repeat-08-269-r2"), run(8, "repeat-08-269-r3")]
    (ROOT / "repeat-outcome.json").write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(outcome), flush=True)


if __name__ == "__main__":
    main()
