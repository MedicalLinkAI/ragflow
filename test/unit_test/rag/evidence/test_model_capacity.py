"""Load the real SDK capacity constructor without app, DB or model initialization."""

import ast
import os
from pathlib import Path
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from unittest.mock import patch

import pytest


def capacity_scope():
    path = Path(__file__).resolve().parents[4] / "api/apps/sdk/evidence.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_model_capacity"
        or isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_MODEL_WORK" for target in node.targets)
    ]
    scope = {"os": os, "threading": threading}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), scope)
    return scope


def test_default_stays_serial():
    with patch.dict(os.environ, {}, clear=True):
        gate = capacity_scope()["_MODEL_WORK"]
        assert gate.acquire(blocking=False)
        assert not gate.acquire(blocking=False)
        gate.release()


def test_configured_three_admits_three_and_releases_capacity():
    with patch.dict(os.environ, {"DOCFLOWAI_FIN_MODEL_CONCURRENCY": "3"}):
        gate = capacity_scope()["_MODEL_WORK"]
        assert all(gate.acquire(blocking=False) for _ in range(3))
        assert not gate.acquire(blocking=False)
        gate.release()
        assert gate.acquire(blocking=False)


@pytest.mark.parametrize("value", ["0", "-1", "5", "no", "1.5"])
def test_invalid_model_capacity_fails_startup(value):
    with patch.dict(os.environ, {"DOCFLOWAI_FIN_MODEL_CONCURRENCY": value}):
        with pytest.raises(ValueError):
            capacity_scope()


def test_real_adapter_overlaps_distinct_specs_but_excludes_same_spec():
    from test_sdk_v2_adapter import AdapterTests

    adapter = AdapterTests()
    adapter.setUp()
    adapter.scope["_MODEL_WORK"] = threading.BoundedSemaphore(3)
    entered, release = threading.Event(), threading.Event()
    counter_lock = threading.Lock()
    locks = {}
    active = peak = 0

    class Lease:
        def __init__(self, key):
            with counter_lock:
                self.lock = locks.setdefault(key, threading.Lock())

        def acquire(self):
            return self.lock.acquire(blocking=False)

        def owned(self):
            return self.lock.locked()

        def release(self):
            self.lock.release()

    adapter.scope["REDIS_CONN"].REDIS.lock.side_effect = lambda key, **kw: Lease(key)

    def complete(body):
        nonlocal active, peak
        with counter_lock:
            active += 1
            peak = max(peak, active)
            entered.set()
        try:
            assert release.wait(5)
            return body["metrics"][0]["id"]
        finally:
            with counter_lock:
                active -= 1

    adapter.service.extract_single.side_effect = complete
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(adapter.perform, "extract", deepcopy(adapter.body))
        try:
            assert entered.wait(2)
            with pytest.raises(adapter.scope["EvidenceBusy"]):
                adapter.perform("extract", deepcopy(adapter.body))
            bodies = []
            for key in ("other_one", "other_two"):
                body = deepcopy(adapter.body)
                body["metrics"][0]["id"] = key
                bodies.append(body)
            others = [pool.submit(adapter.perform, "extract", body) for body in bodies]
            # All three model calls must reach the barrier before any finishes.
            import time

            deadline = time.monotonic() + 2
            while peak < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert peak == 3
            with pytest.raises(adapter.scope["EvidenceBusy"]):
                adapter.perform("extract", bodies[-1])
        finally:
            release.set()
        assert first.result(timeout=2) == adapter.body["metrics"][0]["id"]
        assert [job.result(timeout=2) for job in others] == ["other_one", "other_two"]
    assert all(adapter.scope["_MODEL_WORK"].acquire(blocking=False) for _ in range(3))


def test_real_service_parallel_specs_keep_cache_and_attempt_artifacts_separate():
    from test_typed_service import SingleServiceTests
    from test_typed_extraction import response
    from rag.evidence.service import EvidenceService

    fixture = SingleServiceTests()
    fixture.setUp()
    barrier = threading.Barrier(2)

    def extract(key, attempt):
        service = EvidenceService(fixture.store, "tenant", "dataset", b"fixture", signature="test", page_count=1)
        body = deepcopy(fixture.body)
        body["metrics"][0]["id"] = key
        body["attempt_id"] = attempt * 32
        body["bypass_cache"] = True

        def complete(packet):
            barrier.wait(timeout=3)
            result = response()
            result["indicator_id"] = key
            return result

        return service.extract_single(body, complete, token_counter=len)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(extract, key, attempt) for key, attempt in [("parallel_one", "d"), ("parallel_two", "e")]]
        results = [job.result(timeout=5) for job in jobs]
    assert [result["indicator"]["id"] for result in results] == ["parallel_one", "parallel_two"]
    assert all(result["indicator"]["status"] == "verified" for result in results)
    assert len({result["artifact_key"] for result in results}) == 2
    assert [result["attempt_id"] for result in results] == ["d" * 32, "e" * 32]
