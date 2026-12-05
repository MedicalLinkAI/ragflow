"""Compare MedLinkAI API end-to-end latency before and after test environment expansion."""

from collections import Counter

from benchmark_e2e_steady import Target, main as run_steady, read_run_results, summarize_latency, write_json
from benchmark_e2e_steady_testenv import TARGET as BASELINE_TARGET


TARGET = Target(
    label="test-expanded",
    base=BASELINE_TARGET.base,
    dataset_id=BASELINE_TARGET.dataset_id,
    verification="api",
    windows_per_level=BASELINE_TARGET.windows_per_level,
    levels=(10, 11),
    copies_per_sample=1,
    allow_target_override=True,
)


def write_latency_summary(out):
    metadata, events = read_run_results(out)
    summary = {**metadata, "levels": []}
    for level in metadata["levels"]:
        start = level["measurement_start_offset_seconds"]
        end = start + level["windows_finished"] * metadata["window_seconds"]
        measured = [row for row in events if row["level"] == level["level"] and start <= row["submitted_offset_seconds"] < end]
        latency = summarize_latency(measured)
        summary["levels"].append(
            {
                **level,
                "recorded_documents_in_full_windows": len(measured),
                "outcomes_of_submissions_in_full_windows": dict(Counter(row["outcome"] for row in measured)),
                "api_latency_of_submissions_in_full_windows": latency,
            }
        )
        label = f"{metadata['label']} · {level['level']} 份在途 · API 可查 {latency['documents']}/{len(measured)}"
        if latency["documents"]:
            print(
                f"{label} · P50 {latency['p50_seconds']:.1f}s · P95 {latency['p95_seconds']:.1f}s · 最慢 {latency['max_seconds']:.1f}s",
                flush=True,
            )
        else:
            print(f"{label} · 无可汇总的端到端耗时", flush=True)
    write_json(out / "summary.json", summary)
    return summary


def main(argv=None):
    return run_steady(TARGET, argv, report=write_latency_summary)


if __name__ == "__main__":
    raise SystemExit(main())
