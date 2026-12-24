"""Exercise the real extractors with mocked storage, rendering and models."""

import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location("lab_test_fixtures", Path(__file__).with_name("test_qwen_vl_ocr.py"))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)


def test_lab_common_fields_survive_final_output_and_header_rebuild(monkeypatch):
    original_generate = fixtures._FakeExt._generate_async

    async def generate(self, messages):
        data = json.loads(await original_generate(self, messages))
        data.update(dm_age=58, dm_gender="女", record_date="2026-03-12", report_date="2026-03-12")
        return json.dumps(data, ensure_ascii=False)

    original_text = fixtures._make_chunk_text()
    original_positions = fixtures._make_positions()
    monkeypatch.setattr(fixtures._FakeExt, "_generate_async", generate)
    monkeypatch.setattr(fixtures, "_make_chunk_text", lambda: "[BBOX-100] 年龄：58岁 性别：女 报告日期：2026-03-12\n" + original_text)
    monkeypatch.setattr(fixtures, "_make_positions", lambda: [[0, 0, 0, 0, 0]] + original_positions)
    calls = []
    chunk = fixtures._run_process_table(monkeypatch, calls)
    data = json.loads(chunk["lab_result"])
    assert (data["dm_age"], data["dm_gender"], data["record_date"]) == (58, "女", "2026-03-12")
    assert len(data["items"]) == len(chunk["row_positions"]) == 3
    assert "[第1页] 年龄：58岁" in chunk["text"]
    assert [pos[0] for pos in chunk["positions"]] == [0, 3, 4]
    assert any(page == 3 for page, _ in calls)
