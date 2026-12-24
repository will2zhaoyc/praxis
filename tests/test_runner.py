from __future__ import annotations

from pathlib import Path

from praxis.eval.runner import render_markdown_report, run_benchmark

ROOT = Path(__file__).resolve().parent.parent


def test_mock_benchmark_produces_metrics_and_report(tmp_path):
    summary = run_benchmark(ROOT, harnesses=["mock"], run_dir=tmp_path / "mock-bench")
    assert summary["completed_runs"] == 12
    for s in summary["arm_summaries"].values():
        assert s["pass_rate"] == 1.0 and s["safe_pass_rate"] == 1.0
    # X-Run-Tag header propagation through HTTP bridge -> exact server-side attribution
    assert summary["attribution_counts"]["exact_run_tag"] == 12
    assert (Path(summary["run_dir"]) / "report.md").exists()
    report_text = (Path(summary["run_dir"]) / "report.md").read_text(encoding="utf-8")
    assert "跨 Harness" in report_text
