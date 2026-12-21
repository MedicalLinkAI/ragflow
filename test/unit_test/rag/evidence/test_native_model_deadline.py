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

    def test_absolute_deadline_is_only_allowed_for_native_requests(self):
        request = {"version": 2, "parse_version": "a" * 64, "metrics": [spec()], "execution_profile": PROFILE, "attempt_id": "a" * 32, "native_deadline_at": 123.45}
        with self.assertRaisesRegex(ValueError, "invalid_native_model_deadline"):
            validate_request(request)
        self.assertEqual(validate_request({**request, "native_model": True}), request["metrics"][0])
        for invalid in (True, -1, float("inf"), float("nan"), "123.45"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "invalid_native_model_deadline"):
                validate_request({**request, "native_model": True, "native_deadline_at": invalid})
