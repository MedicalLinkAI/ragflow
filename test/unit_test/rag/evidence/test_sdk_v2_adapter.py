"""SDK routing is executed from its real AST without loading the live app/DB."""

import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import os

from rag.evidence.v2_contract import PROFILE
from test_typed_extraction import spec


class Gate:
    def __init__(self, available=True):
        self.held = 0
        self.available = available

    def acquire(self, **kwargs):
        if self.available:
            self.held += 1
        return self.available

    def release(self):
        self.held -= 1


class AdapterTests(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[4] / "api/apps/sdk/evidence.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in ("_perform", "EvidenceBusy")]
        self.heavy, self.model = Gate(), Gate()
        self.lock = Mock()
        self.lock.acquire.return_value = True
        self.lock.owned.return_value = True
        self.service = Mock()
        self.service.parse_version = "a" * 64
        self.service.status.return_value = {"complete": True}
        self.service.extract_single.return_value = {"typed": True}
        self.scope = {
            "_source": Mock(return_value=b"fixture"),
            "EvidenceService": Mock(return_value=self.service),
            "settings": SimpleNamespace(STORAGE_IMPL=object()),
            "_HEAVY_WORK": self.heavy,
            "_MODEL_WORK": self.model,
            "REDIS_CONN": SimpleNamespace(REDIS=SimpleNamespace(lock=Mock(return_value=self.lock))),
            "_selector": Mock(return_value=None),
            "logging": Mock(),
            "os": os,
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), self.scope)
        self.body = {"version": 2, "parse_version": "a" * 64, "metrics": [spec()], "execution_profile": PROFILE, "attempt_id": "c" * 32}

    def perform(self, operation, body):
        return self.scope["_perform"]("tenant", "dataset", "document", operation, body)

    def test_v2_uses_model_capacity_and_releases_it(self):
        self.assertEqual(self.perform("extract", self.body), {"typed": True})
        self.assertEqual(self.heavy.held, 0)
        self.assertEqual(self.model.held, 0)
        self.lock.release.assert_called_once()
        self.service.extract.assert_not_called()
        self.scope["_source"].assert_called_once_with("tenant", "dataset", "document")

    def test_invalid_v2_never_enters_model_execution(self):
        with self.assertRaises(ValueError):
            self.perform("extract", {**self.body, "metrics": [spec(), spec()]})
        self.service.extract_single.assert_not_called()
        self.assertEqual(self.model.held, 0)

    def test_redis_construction_failure_never_leaks_capacity(self):
        self.scope["REDIS_CONN"].REDIS.lock.side_effect = RuntimeError("unavailable")
        with self.assertRaises(RuntimeError):
            self.perform("extract", self.body)
        self.assertEqual(self.model.held, 0)

    def test_legacy_extract_and_parse_keep_v1_routing(self):
        self.perform("extract", {"parse_version": "a" * 64, "metrics": [{"id": "x", "name": "值"}]})
        self.service.extract.assert_called_once()
        self.service.extract_single.assert_not_called()
        self.perform("parse", {"page_from": 20, "page_size": 10})
        self.service.parse_batch.assert_called_once_with(20, 10)
        self.assertEqual(self.heavy.held, 0)

    def test_status_does_not_enter_either_heavy_operation(self):
        self.assertIn(2, self.perform("status", {})["capabilities"]["contracts"])
        self.assertEqual((self.model.held, self.heavy.held), (0, 0))
        self.service.extract_single.assert_not_called()


if __name__ == "__main__":
    unittest.main()
