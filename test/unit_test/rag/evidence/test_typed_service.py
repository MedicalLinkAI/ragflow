import unittest

from rag.evidence.model_client import ModelFailure
from rag.evidence.service import EvidenceService, encoded
from rag.evidence.v2_contract import PROFILE
from test_typed_extraction import source, spec, response


class Storage:
    def __init__(self):
        self.data = {}

    def obj_exist(self, bucket, key):
        return (bucket, key) in self.data

    def put(self, bucket, key, value):
        self.data[bucket, key] = value
        return True

    def get(self, bucket, key):
        return self.data.get((bucket, key))


class SingleServiceTests(unittest.TestCase):
    def setUp(self):
        self.store = Storage()
        self.service = EvidenceService(self.store, "tenant", "dataset", b"fixture", signature="test", page_count=1)
        manifest = self.service._manifest()
        page = source()["pages"][0]
        key = self.service.prefix + "/pages/0.json"
        data = encoded(page)
        self.service._write(key, data)
        import hashlib

        manifest["pages"]["0"] = {"key": key, "sha256": hashlib.sha256(data).hexdigest()}
        self.service._write(self.service.prefix + "/manifest.json", encoded(manifest))
        self.body = {"version": 2, "parse_version": self.service.parse_version, "metrics": [spec()], "execution_profile": PROFILE, "attempt_id": "c" * 32}

    def test_native_model_does_not_require_or_publish_a_deepdoc_manifest(self):
        import pymupdf as fitz

        with fitz.open() as pdf:
            page = pdf.new_page()
            page.insert_text((40, 60), "Financial statement 2025")
            page.set_rotation(90)
            service = EvidenceService(self.store, "tenant", "dataset", pdf.tobytes(), signature="test", page_count=1)
        body = {**self.body, "parse_version": service.parse_version, "native_model": True}
        calls = []

        def complete(packet):
            calls.append(packet)
            return {"indicator_id": body["metrics"][0]["id"], "status": "not_in_evidence", "facts": []}

        result = service.extract_single(body, complete, token_counter=len)
        self.assertEqual(result["indicator"]["status"], "not_found")
        self.assertEqual(service.extract_single(body, complete, token_counter=len), result)
        self.assertEqual(len(calls), 1)
        self.assertFalse(service.status()["complete"])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            service.extract_single({**body, "native_model": False}, complete)
        with self.assertRaisesRegex(ValueError, "invalid_native_model"):
            service.extract_single({**body, "native_model": "false"}, complete)

    def test_idempotent_attempt_and_result_cache(self):
        calls = []

        def complete(packet):
            calls.append(packet)
            return response()

        result = self.service.extract_single(self.body, complete, token_counter=len)
        same = self.service.extract_single(self.body, complete, token_counter=len)
        cached = self.service.extract_single({**self.body, "attempt_id": "d" * 32}, complete, token_counter=len)
        self.assertEqual(result, same)
        self.assertTrue(cached["cache_hit"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(cached["attempt_id"], "d" * 32)

    def test_attempt_cannot_be_reused_with_different_request(self):
        self.service.extract_single(self.body, lambda p: response(), token_counter=len)
        with self.assertRaisesRegex(ValueError, "identity_conflict"):
            self.service.extract_single({**self.body, "retrieval_round": 1}, lambda p: response(), token_counter=len)

    def test_transport_failure_is_audited_but_not_success_cache(self):
        calls = []

        def failed(packet):
            calls.append(True)
            raise ModelFailure("model_transport_ConnectError", retryable=True)

        result = self.service.extract_single(self.body, failed, token_counter=len)
        self.assertEqual(result["indicator"]["status"], "failed")
        self.assertTrue(result["retryable"])
        self.service.extract_single(self.body, failed, token_counter=len)
        self.assertEqual(len(calls), 1)
        retry = self.service.extract_single({**self.body, "attempt_id": "e" * 32}, lambda p: response(), token_counter=len)
        self.assertEqual(retry["indicator"]["value"], "60.00")
        self.assertFalse(retry.get("cache_hit", False))

    def test_stale_version_cannot_read_any_cached_result(self):
        self.service.extract_single(self.body, lambda p: response(), token_counter=len)
        with self.assertRaisesRegex(ValueError, "parse_version"):
            self.service.extract_single({**self.body, "parse_version": "f" * 64}, lambda p: response(), token_counter=len)

    def test_bypass_is_explicit_and_a_new_attempt(self):
        calls = []

        def complete(p):
            calls.append(True)
            return response()

        self.service.extract_single(self.body, complete, token_counter=len)
        self.service.extract_single({**self.body, "attempt_id": "e" * 32, "bypass_cache": True}, complete, token_counter=len)
        self.assertEqual(len(calls), 2)

    def test_publication_failure_does_not_repeat_a_paid_attempt(self):
        calls = []
        original = self.store.put

        def broken(bucket, key, value):
            if "/typed/results/" in key:
                raise IOError("simulated storage failure after model completion")
            return original(bucket, key, value)

        self.store.put = broken

        def complete(packet):
            calls.append(True)
            return response()

        with self.assertRaises(IOError):
            self.service.extract_single(self.body, complete, token_counter=len)
        self.store.put = original
        result = self.service.extract_single(self.body, complete, token_counter=len)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["indicator"]["status"], "failed")
        self.assertEqual(result["indicator"]["reason"], "attempt_outcome_unknown")


if __name__ == "__main__":
    unittest.main()
