"""Regressions for steady refill, window accounting and strict document evidence."""

import gzip
import json
import sys
import threading
import time
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import benchmark_e2e_capacity as capacity
import benchmark_e2e_steady as steady
from benchmark_e2e_steady_testenv import TARGET as TEST_TARGET


API_TARGET = steady.Target(label="api-fixture", base="http://simulation", dataset_id="dataset", verification="api")


class TestSteadyBenchmark(unittest.TestCase):
    def test_environment_entries_forward_their_targets_and_separate_output(self):
        sample = capacity.Sample("D01", Path("unused.pdf"), 3, "sha")
        with (
            patch.object(steady, "load_samples", return_value=[sample]),
            patch.object(steady, "check_dataset") as check,
            patch.object(steady, "execute", return_value=0) as execute,
            redirect_stdout(StringIO()),
        ):
            for target, windows in ((TEST_TARGET, 3), (API_TARGET, 2)):
                self.assertEqual(steady.main(target, ["run", "--levels", "1"]), 0)
                check.assert_called_with(target.base, target.dataset_id)
                args = execute.call_args.args[0]
                self.assertEqual((args.label, args.base, args.dataset_id), (target.label, target.base, target.dataset_id))
                self.assertEqual(args.verification, target.verification)
                self.assertEqual(args.windows, windows)
                self.assertEqual(execute.call_args.args[2]["windows_per_level"], windows)
                self.assertEqual(args.out.parent.name, target.label)
                self.assertEqual(args.out.parent.parent.name, "medlink-e2e")

    def test_dataset_preflight_is_read_only_and_blocks_an_unreadable_target(self):
        sample = capacity.Sample("D01", Path("unused.pdf"), 3, "sha")
        client = MagicMock()
        client.__enter__.return_value = client
        client.request.return_value = {"documents": [], "total": 0}
        with patch.object(steady, "MedLink", return_value=client), redirect_stdout(StringIO()):
            self.assertEqual(steady.main(API_TARGET, ["check"]), 0)
        request = client.request.call_args
        self.assertEqual(request.args, ("GET", "documents"))
        self.assertEqual(request.kwargs["params"]["dataset_id"], API_TARGET.dataset_id)
        client.request.side_effect = capacity.ApiError("HTTP_502", 502)
        with (
            patch.object(steady, "load_samples", return_value=[sample]),
            patch.object(steady, "MedLink", return_value=client),
            patch.object(steady, "execute") as execute,
            redirect_stderr(StringIO()),
            self.assertRaises(SystemExit) as exc,
        ):
            steady.main(API_TARGET, ["run", "--levels", "1"])
        self.assertEqual(exc.exception.code, 2)
        execute.assert_not_called()

    def test_windows_count_delivery_at_completion_and_keep_drain_separate(self):
        level = {"level": 15, "measurement_start_offset_seconds": 1500, "windows_finished": 3, "stop_reason": "measurement_finished"}

        def row(start, done, pages, coverage="complete", outcome="pass"):
            return {
                "level": 15,
                "submitted_offset_seconds": start,
                "ready_offset_seconds": done,
                "observed_seconds": done - start,
                "pages": pages,
                "page_coverage": coverage,
                "outcome": outcome,
            }

        rows = [
            row(1200, 1510, 20),
            row(1600, 3250, 200, outcome="late"),
            row(2500, 3000, 100),
            row(2000, 3200, 30, "page_gap"),
            row(3100, 4500, 50),
            row(4500, 6000, 80),
        ]
        result = steady.summarize_level(level, rows, 1500)
        self.assertEqual([item["complete_pages"] for item in result["windows"]], [20, 300, 50])
        self.assertEqual([item["on_time_pages"] for item in result["windows"]], [20, 100, 50])
        self.assertEqual(result["windows"][0]["in_flight_before_start"], 1)
        self.assertEqual(result["windows"][0]["in_flight_before_end"], 3)
        self.assertEqual(result["mean_complete_pages_per_25m"], 370 / 3)
        self.assertEqual(result["mean_on_time_pages_per_25m"], 170 / 3)
        self.assertEqual(result["mean_api_ready_pages_per_25m"], 400 / 3)
        self.assertEqual(result["after_last_full_window"]["complete_pages"], 80)
        self.assertEqual(result["sla_of_submissions_in_full_windows"]["confirmed_on_time"], 3)
        unverified = steady.summarize_level(level, rows + [row(2000, 2100, 5, "unverified")], 1500)
        self.assertIsNone(unverified["mean_complete_pages_per_25m"])
        self.assertIsNone(unverified["mean_on_time_pages_per_25m"])

    def test_api_only_summary_reports_throughput_and_latency_without_worker_evidence(self):
        def row(start, ready, pages, outcome):
            return {
                "event": "steady_document_result",
                "level": 15,
                "submitted_offset_seconds": start,
                "ready_offset_seconds": ready,
                "observed_seconds": ready - start,
                "pages": pages,
                "outcome": outcome,
            }

        level = {"level": 15, "measurement_start_offset_seconds": 1500, "windows_finished": 2, "stop_reason": "measurement_finished"}
        evidence_free = [row(1300, 1510, 20, "pass"), row(1600, 3200, 100, "late"), row(2900, 3100, 30, "pass"), row(4400, 4500, 50, "pass")]
        with TemporaryDirectory() as tmp, patch.object(steady, "load_page_evidence", side_effect=AssertionError("unexpected worker access")), redirect_stdout(StringIO()):
            out = Path(tmp)
            steady.write_json(out / "run.json", {"label": "prod", "verification": "api", "window_seconds": 1500, "levels": [level]})
            (out / "events.jsonl").write_text("\n".join(map(json.dumps, evidence_free)), encoding="utf-8")
            summary = steady.write_summary(out)["levels"][0]
        self.assertEqual([window["api_ready_pages"] for window in summary["windows"]], [20, 130])
        self.assertEqual(summary["mean_api_ready_pages_per_25m"], 75)
        self.assertNotIn("mean_complete_pages_per_25m", summary)
        self.assertEqual(summary["after_last_full_window"]["api_ready_pages"], 50)
        self.assertEqual(summary["api_latency_of_submissions_in_full_windows"], {"documents": 3, "p50_seconds": 200, "p95_seconds": 1600, "max_seconds": 1600})
        self.assertEqual(summary["sla_of_submissions_in_full_windows"]["confirmed_late"], 1)

    def test_api_target_has_no_host_monitoring_arguments(self):
        with redirect_stderr(StringIO()):
            for args in (["run", "--metrics", "vl=http://node/metrics"], ["run", "--worker-log", "worker.log"], ["audit"]):
                with self.subTest(args=args), self.assertRaises(SystemExit) as exc:
                    steady.main(API_TARGET, args)
                self.assertEqual(exc.exception.code, 2)

    def test_duplicate_upload_response_requires_a_file_conflict_with_document_id(self):
        client = capacity.MedLink.__new__(capacity.MedLink)
        client.base = "http://simulation"
        client.session = MagicMock()
        response = client.session.request.return_value
        response.status_code = 409
        for envelope in ("error", "detail"):
            with self.subTest(envelope=envelope):
                response.json.return_value = {envelope: {"code": "DUPLICATE_FILE", "existing_doc_id": "existing", "existing_file_name": "sample.pdf"}}
                with self.assertRaises(capacity.DuplicateFile) as exc:
                    client.request("POST", "documents/upload_file")
                self.assertEqual((exc.exception.doc_id, exc.exception.filename), ("existing", "sample.pdf"))
        for detail in ({"code": "DUPLICATE_FILE"}, {"code": "DUPLICATE_PATIENT_DOCUMENT", "existing_doc_id": "unrelated"}):
            with self.subTest(detail=detail):
                response.json.return_value = {"detail": detail}
                with self.assertRaises(capacity.ApiError) as error:
                    client.request("POST", "documents/upload_file")
                self.assertNotIsInstance(error.exception, capacity.DuplicateFile)

    def test_pool_uploads_original_bytes_and_skips_extra_copies_for_duplicates(self):
        duplicate_id = "1" * 32
        first_fresh_id = "2" * 32
        second_fresh_id = "3" * 32
        calls = []
        client = MagicMock()
        client.__enter__.return_value = client

        def stage(path):
            payload = path.read_bytes()
            calls.append(payload)
            if payload == b"original duplicate":
                raise capacity.DuplicateFile(duplicate_id, "remote.pdf")
            return {b"original fresh": first_fresh_id, b"fresh copy": second_fresh_id}[payload]

        def status(doc_id):
            if doc_id == duplicate_id:
                return {"run": "DONE", "process_begin_at": "old", "chunk_count": 2}
            return {"run": "UNSTART", "chunk_count": 0}

        client.stage.side_effect = stage
        client.status.side_effect = status
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            inputs = [out / "duplicate.pdf", out / "fresh.pdf"]
            for path, payload in zip(inputs, (b"original duplicate", b"original fresh"), strict=True):
                path.write_bytes(payload)
            samples = [capacity.Sample(f"D{n:02}", path, 3, "sha") for n, path in enumerate(inputs, 1)]
            args = Namespace(base="simulation", dataset_id="dataset", out=out, case_profiles=None, copies=2, existing_docs={})
            with (
                patch.object(steady, "MedLink", return_value=client),
                patch.object(steady, "case_templates", return_value={"D02": {"gender": "man"}}) as cases,
                patch.object(capacity, "copy_pdf", side_effect=lambda sample, dest, copy_id: dest.write_bytes(b"fresh copy")),
            ):
                docs = steady.load_pool(args, samples, "demo", lambda *args, **kwargs: None)
        self.assertEqual(calls, [b"original duplicate", b"original fresh", b"fresh copy"])
        self.assertEqual(set(docs), {duplicate_id, first_fresh_id, second_fresh_id})
        cases.assert_called_once_with(client, [samples[1]], {})
        self.assertTrue(docs[duplicate_id].is_reparse)
        self.assertEqual(docs[duplicate_id].previous_begin_at, "old")
        self.assertEqual(docs[first_fresh_id].case["gender"], "man")

    def test_reparse_looks_up_patient_for_exact_document_after_the_new_run(self):
        doc = capacity.Prepared(capacity.Sample("D01", Path("unused.pdf"), 2, "sha"), "existing", {}, previous_begin_at="old", reparse=True, existing_file_name="remote.pdf")
        client = MagicMock()
        client.__enter__.return_value = client
        client.params = {"dataset_id": "dataset"}
        start = capacity.MedLink.start
        find_patient = capacity.MedLink.document_patient_id
        client.start.side_effect = lambda prepared: start(client, prepared)
        client.document_patient_id.side_effect = lambda doc_id, filename: find_patient(client, doc_id, filename)
        client.request.side_effect = [
            {"status": "ok", "doc_id": "existing"},
            {"total": 1, "documents": [{"doc_id": "different", "patient_id": "unrelated"}]},
            {"total": 2, "documents": [{"doc_id": "existing", "patient_id": "matched"}]},
        ]
        client.status.side_effect = [{"run": "DONE", "process_begin_at": mark, "chunk_count": 2} for mark in ("old", "new")]
        client.clinical_counts.return_value = {"LabReport": 1}
        with patch.object(capacity, "MedLink", return_value=client):
            row = capacity.observe_document(Namespace(base="simulation", dataset_id="dataset", poll=0), doc, None, lambda *args, **kwargs: None, include_patient_id=True)
        self.assertEqual(client.request.call_args_list[0].args, ("POST", "documents/existing/parse"))
        self.assertEqual(client.status.call_count, 2)
        client.clinical_counts.assert_called_once_with("matched", "existing")
        self.assertEqual((row["outcome"], row["patient_id"]), ("pass", "matched"))

    def test_log_audit_distinguishes_reparse_attempts_and_missing_pages(self):
        log_tz = datetime.fromisoformat("2026-12-02T00:00:00+08:00").tzinfo
        doc_id = "1234abcd" + "0" * 24

        def line(minute, second, task, message):
            return f"2026-12-02 10:{minute:02}:{second:02},000 INFO 123 [QwenVL doc=1234abcd task={task}] {message}\n"

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "worker.log.1.gz"
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                stream.writelines(
                    [
                        line(1, 0, "abcdef00", "page=1 text: 5 sections"),
                        line(1, 1, "abcdef00", "page=2 text: 2 sections"),
                        line(1, 2, "abcdef00", "parse_pdf done: 7 sections from 2 pages."),
                        line(6, 0, "abcdef01", "page=1 text: 3 sections"),
                        line(6, 1, "abcdef01", "page=2 extraction failed, skipping page"),
                        line(6, 2, "abcdef01", "parse_pdf done: 3 sections from 2 pages."),
                    ]
                )
            rows = [
                {
                    "doc_id": doc_id,
                    "pages": 2,
                    "patient_verified": True,
                    "sent_at": f"2026-12-02T02:{minute:02}:00+00:00",
                    "server_process_begin_at": f"2026-12-02T10:{minute:02}:00",
                    "observed_ready_seconds": 120,
                }
                for minute in (0, 5, 10)
            ]
            evidence = steady.load_page_evidence([str(path)], rows, log_tz)
        self.assertEqual([steady.page_coverage(row, evidence, log_tz) for row in rows], ["complete", "page_gap", "unverified"])

    def test_reparse_waits_for_a_new_run_before_reading_clinical_data(self):
        doc = capacity.Prepared(capacity.Sample("D01", Path("unused.pdf"), 2, "sha"), "doc", {}, "test-patient", "old")
        old = {"run": "DONE", "process_begin_at": "old", "chunk_count": 2}
        new = {"run": "DONE", "process_begin_at": "new", "chunk_count": 2}
        client = MagicMock()
        client.__enter__.return_value = client
        client.start.side_effect = capacity.ApiError("ReadTimeout")
        client.status.side_effect = [old, new]
        client.clinical_counts.return_value = {"LabReport": 1}
        with patch.object(capacity, "MedLink", return_value=client):
            row = capacity.observe_document(Namespace(base="simulation", dataset_id="dataset", poll=0), doc, None, lambda *args, **kwargs: None, include_patient_id=True)
        self.assertEqual(client.start.call_count, 1)
        client.clinical_counts.assert_called_once_with("test-patient", "doc")
        self.assertEqual(row["server_process_begin_at"], "new")
        self.assertEqual(row["outcome"], "pass")

    def test_refills_while_measuring_and_drains_at_the_requested_limit(self):
        args = Namespace(label="simulation", windows=3, warmup_minutes=0, job_timeout_minutes=90)
        sample = capacity.Sample("D01", Path("unused.pdf"), 3, "sha")
        docs = {str(n): capacity.Prepared(sample, str(n), {}) for n in range(4)}
        active = set()
        calls = []
        lock = threading.Lock()

        def observe(_args, doc, barrier, record, **kwargs):
            started = time.monotonic()
            with lock:
                self.assertNotIn(doc.doc_id, active)
                active.add(doc.doc_id)
                calls.append((doc.doc_id, doc.reparse_patient_id, len(active)))
            time.sleep(0.025)
            with lock:
                active.remove(doc.doc_id)
            return {
                "doc_id": doc.doc_id,
                "patient_id": f"P{doc.doc_id}",
                "start_monotonic": started,
                "observed_ready_seconds": time.monotonic() - started,
                "patient_verified": True,
                "terminal": True,
                "outcome": "pass",
                "server_process_begin_at": "new",
            }

        events = []
        with patch.object(steady, "observe_document", observe), patch.object(steady, "WINDOW_SECONDS", 0.20):
            result = steady.run_level(args, 2, docs, lambda event, **fields: events.append(event))
        self.assertEqual(result["stop_reason"], "measurement_finished")
        self.assertEqual(result["windows_finished"], 3)
        self.assertEqual(events.count("steady_drain_started"), 1)
        self.assertEqual(max(n for _, _, n in calls), 2)
        self.assertTrue(any(patient for _, patient, _ in calls))
        self.assertFalse(active)


if __name__ == "__main__":
    unittest.main()
