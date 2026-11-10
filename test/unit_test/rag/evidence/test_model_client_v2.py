import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from rag.evidence.model_client import MiniMaxEvidenceClient, ModelFailure


class ModelContractTests(unittest.TestCase):
    def run_request(self, handler):
        with patch.dict(os.environ, {"DOCFLOWAI_FIN_MODEL_BASE_URL": "https://model.invalid/v1", "DOCFLOWAI_FIN_MODEL_API_KEY": "test-only"}):
            return asyncio.run(MiniMaxEvidenceClient(transport=httpx.MockTransport(handler))._request({"indicator": {"id": "one"}}))

    def test_exact_parameters_one_request_and_reported_usage(self):
        calls = []

        def handler(request):
            data = json.loads(request.content)
            calls.append(data)
            self.assertEqual(data["model"], "Futurefab-MiniMax-M2.7")
            self.assertEqual(data["max_tokens"], 65536)
            return httpx.Response(
                200, json={"choices": [{"finish_reason": "stop", "message": {"content": '{"indicator_id":"one","status":"not_in_evidence","facts":[]}'}}], "usage": {"completion_tokens": 23}}
            )

        payload, meta = self.run_request(handler)
        self.assertEqual(payload["indicator_id"], "one")
        self.assertEqual(meta["usage"]["completion_tokens"], 23)
        self.assertEqual(meta["deadline_seconds"], 300)
        self.assertEqual(len(calls), 1)

    def test_invalid_max_tokens_configuration_does_not_retry_or_switch(self):
        calls = []

        def handler(request):
            calls.append(json.loads(request.content)["model"])
            return httpx.Response(400, json={"error": "unsupported max_tokens"})

        with self.assertRaises(ModelFailure) as caught:
            self.run_request(handler)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(calls, ["Futurefab-MiniMax-M2.7"])

    def test_length_or_null_content_is_never_usable(self):
        for finish, content in [("length", '{"indicator_id":"one"'), ("stop", None)]:
            with self.subTest(finish=finish), self.assertRaises(ModelFailure):
                self.run_request(lambda r: httpx.Response(200, json={"choices": [{"finish_reason": finish, "message": {"content": content}}]}))

    def test_model_gateway_error_body_not_leaked(self):
        with self.assertRaises(ModelFailure) as caught:
            self.run_request(lambda r: httpx.Response(401, text="private gateway response"))
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual(caught.exception.meta["http_status"], 401)

    def test_total_deadline_cancels_waiting_for_the_response(self):
        from rag.evidence.model_client import PROFILE

        async def slow(request):
            await asyncio.sleep(0.1)
            return httpx.Response(200, json={})

        with patch.dict(PROFILE, {"deadline_seconds": 0.01}):
            with self.assertRaises(ModelFailure) as caught:
                self.run_request(slow)
        self.assertTrue(caught.exception.retryable)
        self.assertIn("Timeout", caught.exception.reason)


if __name__ == "__main__":
    unittest.main()
