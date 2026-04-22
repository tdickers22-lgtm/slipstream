"""Tests for long-download benchmark analysis."""

from __future__ import annotations

import json
from pathlib import Path

from bench.long_download_matrix import analyze_runs, write_outputs


def test_analyze_existing_run_fits_calibration(tmp_path: Path) -> None:
    run = tmp_path / "run1"
    run.mkdir()
    (run / "summary.json").write_text(
        json.dumps(
            {
                "url": "https://example.test/1GB.bin",
                "curl_sha": "abc",
                "trials": [
                    {"trial": "curl", "time": "100.0s", "integrity": "BASELINE"},
                    {"trial": "forced-all-helpers", "time": "80.0s", "integrity": "PASS"},
                ],
            }
        )
    )
    events = [
        {
            "kind": "transfer.started",
            "transfer_id": "t1",
            "payload": {
                "url": "https://example.test/1GB.bin",
                "size": 1024,
                "mode": "helpers",
            },
        },
        {
            "kind": "plan.selected",
            "transfer_id": "t1",
            "payload": {
                "chosen": {
                    "rationale": "helpers mode: all relays",
                    "expected_seconds": 90.0,
                    "lanes": [
                        {
                            "kind": "remote_helper",
                            "label": "h1",
                            "throughput_mbps": 40.0,
                        }
                    ],
                }
            },
        },
        {
            "kind": "transfer.completed",
            "transfer_id": "t1",
            "payload": {
                "wall_time_s": 80.0,
                "lanes": [{"label": "h1", "mbps": 60.0}],
            },
        },
    ]
    (run / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events))

    matrix = analyze_runs([run])

    assert matrix["run_count"] == 1
    assert matrix["calibration"]["sample_count"] == 1
    assert matrix["calibration"]["objective"]["rate_factors"]["remote_helper"] > 1.0


def test_write_outputs_creates_report_artifacts(tmp_path: Path) -> None:
    matrix = {
        "generated_at": "2026-04-22T00:00:00+00:00",
        "repo": "/repo",
        "run_count": 0,
        "runs": [],
        "calibration": {
            "sample_count": 0,
            "transfer_count": 0,
            "kind_stats": {},
            "objective": {"rate_factors": {}, "parallelism_efficiency": 0.9, "lane_rate_cv": 0.12},
        },
    }

    paths = write_outputs(matrix, tmp_path / "matrix")

    assert paths["json"].exists()
    assert paths["markdown"].read_text().startswith("# Slipstream Long-Download Matrix")
    assert paths["pdf"].read_bytes().startswith(b"%PDF")
    assert paths["calibration"].exists()


def test_write_outputs_includes_targeted_transfer_rows(tmp_path: Path) -> None:
    matrix = {
        "generated_at": "2026-04-22T00:00:00+00:00",
        "repo": "/repo",
        "run_count": 1,
        "runs": [
            {
                "run_dir": str(tmp_path / "postfix"),
                "url": "https://example.test/10GB.bin",
                "trials": [],
                "transfers": [
                    {
                        "transfer_id": "t1",
                        "rationale": "hybrid: direct + top relays",
                        "planner_expected_seconds": 800.0,
                        "wall_time_s": 1114.5,
                    }
                ],
            }
        ],
        "calibration": {
            "sample_count": 0,
            "transfer_count": 1,
            "kind_stats": {},
            "objective": {"rate_factors": {}, "parallelism_efficiency": 0.9, "lane_rate_cv": 0.12},
        },
    }

    paths = write_outputs(matrix, tmp_path / "matrix")

    markdown = paths["markdown"].read_text()
    assert "## Additional Transfers" in markdown
    assert "hybrid: direct + top relays" in markdown
    assert "1114.50s" in markdown
