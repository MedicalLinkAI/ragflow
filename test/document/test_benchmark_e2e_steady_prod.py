"""Local regressions for the standalone production benchmark."""

import json
import sys
import threading
import time
import unittest
from argparse import Namespace
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import benchmark_e2e_steady_prod as prod


class TestProductionBenchmark(unittest.TestCase):
    def test_three_windows_count_whole_documents_at_delivery(self):
        level = {"level": 9, "windows_finished": 3, "stop_reason": "unverified_task"}
        rows = [
            {"level": 9, "ready_offset_seconds": offset, "pages": pages, "outcome": outcome}
            for offset, pages, outcome in ((1200, 20, "pass"), (1500, 100, "late"), (3000, 13, "pass"), (4500, 70, "late"), (None, 96, "not_drained"))
        ]
        summary = prod.summarize_level(level, rows)
        self.assertEqual([window["api_ready_pages"] for window in summary["windows"]], [20, 100, 13])
        self.assertEqual(summary["mean_api_ready_pages_per_25m"], (20 + 100 + 13) / 3)
        self.assertEqual(summary["after_last_full_window"]["api_ready_pages"], 70)
        self.assertEqual(summary["unverified_attempts"], 1)

    def test_plan_uses_nine_then_ten_and_three_windows_without_warmup(self):
        samples = [prod.Sample(f"D{i:02d}", Path(f"{i}.pdf"), i, str(i)) for i in range(1, 11)]
        output = StringIO()
        with patch.object(prod, "load_samples", return_value=samples), patch.object(prod, "MedLink") as client, redirect_stdout(output):
            self.assertEqual(prod.main(["plan"]), 0)
        client.assert_not_called()
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["requested_levels"], [9, 10])
        self.assertEqual((plan["window_seconds"], plan["windows_per_level"], plan["warmup_minutes"]), (1500, 3, 0))

    def test_previous_production_task_is_checked_before_new_work(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            earlier = root / "earlier"
            earlier.mkdir()
            prod.write_json(earlier / "run.json", {"base": prod.BASE, "dataset_id": prod.DATASET_ID})
            (earlier / "events.jsonl").write_text('{"event": "parse_sent", "doc_id": "older"}\n', encoding="utf-8")
            args = Namespace(out=root / "new", base=prod.BASE, dataset_id=prod.DATASET_ID)
            client = MagicMock()
            client.__enter__.return_value = client
            client.status.return_value = {"run": "RUNNING"}
            with (
                patch.object(prod, "OUT_ROOT", root),
                patch.object(prod, "check_dataset"),
                patch.object(prod, "MedLink", return_value=client),
                patch.object(prod, "load_pool") as prepare,
                self.assertRaisesRegex(prod.ApiError, "仍有在途任务"),
            ):
                prod.execute(args, [], {})
            client.status.assert_called_once_with("older")
            prepare.assert_not_called()
            self.assertFalse(args.out.exists())

    def test_production_duplicate_path_reuses_only_server_document_id(self):
        requester = prod.MedLink.__new__(prod.MedLink)
        requester.base = prod.BASE
        requester.session = MagicMock()
        response = requester.session.request.return_value
        response.status_code = 409
        response.json.return_value = {"error": {"code": "DUPLICATE_FILE", "existing_doc_id": "matched", "existing_file_name": "same.pdf"}}
        with self.assertRaises(prod.DuplicateFile) as error:
            requester.request("POST", "documents/upload_file")

        with TemporaryDirectory() as temp:
            out = Path(temp)
            sample_path = out / "sample.pdf"
            sample_path.write_bytes(b"original bytes")
            sample = prod.Sample("D01", sample_path, 12, prod.sha256(sample_path))
            args = Namespace(base=prod.BASE, dataset_id=prod.DATASET_ID, out=out, case_profiles=None, existing_docs={}, staged_docs={})
            client = MagicMock()
            client.__enter__.return_value = client
            client.stage.side_effect = error.exception
            client.status.return_value = {"run": "DONE", "process_begin_at": "old"}
            with patch.object(prod, "MedLink", return_value=client), patch.object(prod, "case_templates") as profiles:
                docs = prod.load_pool(args, [sample], "benchmark", MagicMock())
            profiles.assert_not_called()
            client.status.assert_called_once_with("matched")
            self.assertEqual(list(docs), ["matched"])
            self.assertTrue(docs["matched"].is_reparse)
            self.assertEqual(docs["matched"].previous_begin_at, "old")
            self.assertEqual(client.stage.call_count, 1)

    def test_reparse_delivery_uses_the_new_server_run_and_clinical_result(self):
        sample = prod.Sample("D01", Path("unused.pdf"), 2, "sha")
        doc = prod.Prepared(sample, "doc", {}, reparse_patient_id="patient", previous_begin_at="old")
        client = MagicMock()
        client.__enter__.return_value = client
        client.start.return_value = {"doc_id": "doc", "status": "ok"}
        client.status.side_effect = [{"run": "DONE", "process_begin_at": marker, "chunk_count": 1} for marker in ("old", "new")]
        client.clinical_counts.return_value = {"LabReport": 1}
        args = Namespace(base=prod.BASE, dataset_id=prod.DATASET_ID, poll=0)
        with patch.object(prod, "MedLink", return_value=client):
            result = prod.observe_document(args, doc, time.monotonic, MagicMock(), timeout=5)
        client.start.assert_called_once_with(doc)
        self.assertEqual(client.status.call_count, 2)
        client.clinical_counts.assert_called_once_with("patient", "doc")
        self.assertEqual((result["server_process_begin_at"], result["patient_verified"]), ("new", True))

    def test_scheduler_refills_continuously_and_drains_before_ten(self):
        samples = [prod.Sample(f"D{i:02d}", Path(f"{i}.pdf"), i, str(i)) for i in range(1, 11)]
        docs = {s.alias: prod.Prepared(s, s.alias, {}, reparse_patient_id=s.alias) for s in samples}
        guard = threading.Lock()
        active = set()
        submissions = {9: 0, 10: 0}
        peaks = {9: 0, 10: 0}
        tier = None
        starts = {}

        def observe(args, doc, begin, record, *, timeout):
            started = begin()
            if started is None:
                return None
            with guard:
                current = tier
                starts[current] = min(started, starts.get(current, started))
                self.assertLess(started - starts[current], prod.WINDOW_SECONDS * 3)
                self.assertNotIn(doc.doc_id, active)
                active.add(doc.doc_id)
                peaks[current] = max(peaks[current], len(active))
                submissions[current] += 1
            time.sleep(0.04)
            with guard:
                active.remove(doc.doc_id)
            elapsed = time.monotonic() - started
            return {
                "doc_id": doc.doc_id,
                "pages": doc.sample.pages,
                "patient_id": doc.doc_id,
                "start_monotonic": started,
                "observed_ready_seconds": elapsed,
                "patient_verified": True,
                "terminal": True,
                "outcome": "pass",
            }

        real_run_level = prod.run_level

        def level(args, concurrency, pool, record):
            nonlocal tier
            self.assertFalse(active)
            tier = concurrency
            return real_run_level(args, concurrency, pool, record)

        with TemporaryDirectory() as temp:
            args = Namespace(out=Path(temp) / "run", base=prod.BASE, dataset_id=prod.DATASET_ID, job_timeout_minutes=90)
            with (
                patch.object(prod, "WINDOW_SECONDS", 0.14),
                patch.object(prod, "production_run_lock", return_value=nullcontext()),
                patch.object(prod, "check_dataset"),
                patch.object(prod, "check_previous_runs"),
                patch.object(prod, "load_pool", return_value=docs),
                patch.object(prod, "run_level", side_effect=level),
                patch.object(prod, "observe_document", side_effect=observe),
                redirect_stdout(StringIO()),
            ):
                self.assertEqual(prod.execute(args, samples, {}), 0)
            result = json.loads((args.out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual([item["level"] for item in result["levels"]], [9, 10])
        self.assertEqual([item["windows_finished"] for item in result["levels"]], [3, 3])
        self.assertEqual(peaks, {9: 9, 10: 10})
        self.assertTrue(all(submissions[n] > n for n in (9, 10)))

    def test_unsettled_nine_finishes_three_windows_without_starting_ten(self):
        with TemporaryDirectory() as temp:
            args = Namespace(out=Path(temp) / "run", base=prod.BASE, dataset_id=prod.DATASET_ID)
            with (
                patch.object(prod, "production_run_lock", return_value=nullcontext()),
                patch.object(prod, "check_dataset"),
                patch.object(prod, "check_previous_runs"),
                patch.object(prod, "load_pool", return_value={}),
                patch.object(prod, "run_level", return_value={"level": 9, "windows_finished": 3, "stop_reason": "unverified_task"}) as level,
                redirect_stdout(StringIO()),
            ):
                self.assertEqual(prod.execute(args, [], {}), 1)
            level.assert_called_once()
            result = json.loads((args.out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual([item["level"] for item in result["levels"]], [9])
        self.assertEqual(result["levels"][0]["mean_api_ready_pages_per_25m"], 0)


if __name__ == "__main__":
    unittest.main()
