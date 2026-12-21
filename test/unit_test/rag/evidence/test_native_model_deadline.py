"""Time-limited native model calls leave the normal typed profile intact."""

import asyncio
import json
import os
import time
import unittest
from unittest.mock import patch

import httpx

from rag.evidence.model_client import MiniMaxEvidenceClient, ModelFailure
from rag.evidence.v2_contract import PROFILE, validate_request
from test_typed_extraction import spec


class NativeAttemptDeadlineTests(unittest.TestCase):
    def run_request(self, handler, expires_at):
        with patch.dict(os.environ, {"DOCFLOWAI_FIN_MODEL_BASE_URL": "https://model.invalid/v1", "DOCFLOWAI_FIN_MODEL_API_KEY": "test-only"}):
            client = MiniMaxEvidenceClient(transport=httpx.MockTransport(handler), native_deadline_at=expires_at)
            return asyncio.run(client._request({"indicator": {"id": "one"}}))

    def test_native_attempt_uses_smaller_completion_budget(self):
        calls = []

        def handler(request):
            calls.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})

        _, meta = self.run_request(handler, time.time() + 75)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["max_tokens"], 8192)
        self.assertLessEqual(meta["deadline_seconds"], 73)

    def test_futurefab_request_disables_thinking_in_the_gateway_body(self):
        for deadline in (None, time.time() + 75):
            with self.subTest(bounded=deadline is not None):

                def handler(request):
                    body = json.loads(request.content)
                    self.assertEqual(body["model"], "Futurefab-MiniMax-M2.7")
                    self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
                    self.assertNotIn("extra_body", body)
                    return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})

                self.run_request(handler, deadline)

    def test_expired_reservation_does_not_send_upstream(self):
        def handler(request):
            self.fail("Expired reservation made a model request")

        with self.assertRaisesRegex(ModelFailure, "native_model_deadline") as error:
            self.run_request(handler, time.time() + 1)
        self.assertFalse(error.exception.retryable)

    def test_slow_gateway_releases_under_native_deadline(self):
        async def handler(request):
            await asyncio.sleep(0.25)
            return httpx.Response(200, json={})

        with self.assertRaisesRegex(ModelFailure, "native_model_deadline") as error:
            self.run_request(handler, time.time() + 2.03)
        self.assertFalse(error.exception.retryable)

    def test_compact_inputs_put_disclosed_values_before_nearby_headers(self):
        from rag.evidence.retrieval import build_packet

        sections = ["2025 年半年度报告"] + ["公司债券 信用评级" + "其他段落" * 1200] * 5
        sections += ["本公司主体信用等级为AA+。", "其他附注"]
        pages = [{"page_index": i, "width": 400, "height": 600, "tables": [], "lines": [{"id": f"page{i}", "text": text, "bbox": [10, 10, 300, 30]}]} for i, text in enumerate(sections)]
        target = {
            "id": "credit_rating",
            "name": "信用评级",
            "scope": "report",
            "period_kind": "none",
            "aliases": ["主体信用评级"],
            "source_hints": ["信用评级", "公司债券"],
            "execution": {"kind": "scalar", "fields": [{"key": "value", "label": "主体信用评级", "type": "text"}]},
        }
        original, _ = build_packet({"pages": pages}, target, token_counter=len)
        compact, lookup = build_packet({"pages": pages}, target, token_counter=len, compact_native=True)
        self.assertNotIn(7, original["coverage"]["selected_pages"])
        self.assertIn(7, compact["coverage"]["selected_pages"])
        self.assertLess(compact["input_token_estimate"], original["input_token_estimate"])
        self.assertEqual(lookup["L7_0"][1]["bbox"], [10, 10, 300, 30])

    def test_absolute_deadline_is_only_allowed_for_native_requests(self):
        request = {"version": 2, "parse_version": "a" * 64, "metrics": [spec()], "execution_profile": PROFILE, "attempt_id": "a" * 32, "native_deadline_at": 123.45}
        with self.assertRaisesRegex(ValueError, "invalid_native_model_deadline"):
            validate_request(request)
        self.assertEqual(validate_request({**request, "native_model": True}), request["metrics"][0])
        for invalid in (True, -1, float("inf"), float("nan"), "123.45"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "invalid_native_model_deadline"):
                validate_request({**request, "native_model": True, "native_deadline_at": invalid})
