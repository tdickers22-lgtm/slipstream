#!/usr/bin/env python3
"""Run or analyze long-download benchmark matrices.

This wraps ``bench/phase2_real.sh`` for repeatable GB-class trials and turns
the generated run directories into:

* matrix JSON
* Markdown report
* simple PDF report
* planner calibration JSON for ``SLIPSTREAM_PLANNER_CALIBRATION``

Use ``--from-run`` to analyze existing runs without downloading again.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


REPO = Path(__file__).resolve().parents[1]
PHASE2 = REPO / "bench" / "phase2_real.sh"
DEFAULT_GB_URLS = ("https://ash-speed.hetzner.com/1GB.bin",)
DEFAULT_MULTIGB_URLS = (
    "https://ash-speed.hetzner.com/1GB.bin",
    "https://ash-speed.hetzner.com/10GB.bin",
)
TRIAL_ORDER = (
    "curl",
    "direct-only",
    "legacy-with-peer",
    "planner-with-peer",
    "planner-fly-plus-peer",
    "forced-all-helpers",
)


@dataclass
class LaneSample:
    kind: str
    label: str
    planned_mbps: float
    actual_mbps: float

    @property
    def actual_to_planned(self) -> float:
        if self.planned_mbps <= 0:
            return 1.0
        return self.actual_mbps / self.planned_mbps


def run_phase2_matrix(
    urls: list[str],
    trials: int,
    curl_max_time: int,
    out_dir: Path,
    extra_env: dict[str, str] | None = None,
) -> list[Path]:
    """Run the existing real-download harness and return run directories."""
    out_dir.mkdir(parents=True, exist_ok=True)
    runs: list[Path] = []
    env_base = os.environ.copy()
    env_base.update(extra_env or {})
    env_base["CURL_MAX_TIME"] = str(curl_max_time)

    for url in urls:
        for trial in range(1, trials + 1):
            env = env_base.copy()
            env["SLIPSTREAM_TRIAL_URL"] = url
            started = set((REPO / "bench" / "runs").glob("*"))
            print(f"[matrix] trial {trial}/{trials}: {url}", flush=True)
            subprocess.run([str(PHASE2)], cwd=REPO, env=env, check=True)
            new_runs = sorted(
                (
                    p
                    for p in (REPO / "bench" / "runs").glob("*")
                    if p not in started and p.is_dir()
                ),
                key=lambda p: p.stat().st_mtime,
            )
            if new_runs:
                runs.append(new_runs[-1])
            else:
                latest = (REPO / "bench" / "runs" / "latest").resolve()
                if latest.exists():
                    runs.append(latest)
    return runs


def analyze_runs(run_dirs: list[Path]) -> dict[str, Any]:
    runs = [analyze_run(path) for path in run_dirs]
    calibration = fit_calibration(runs)
    generated_at = datetime.now(timezone.utc).isoformat()
    return {
        "generated_at": generated_at,
        "repo": str(REPO),
        "run_count": len(runs),
        "runs": runs,
        "calibration": calibration,
    }


def analyze_run(run_dir: Path) -> dict[str, Any]:
    summary = _read_json(run_dir / "summary.json")
    events = _read_events(run_dir / "events.jsonl")
    transfers = _transfer_records(events)
    result = _read_key_value_file(run_dir / "result.txt")
    return {
        "run_dir": str(run_dir),
        "url": summary.get("url") or _first_transfer_url(transfers),
        "curl_sha": summary.get("curl_sha"),
        "trials": _normalize_trials(summary.get("trials", []), transfers),
        "transfers": transfers,
        "result": result,
    }


def fit_calibration(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Fit robust objective factors from planned-vs-actual lane telemetry."""
    samples: list[LaneSample] = []
    transfer_ratios: list[float] = []
    aggregate_ratios: list[float] = []

    for run in runs:
        for transfer in run.get("transfers", []):
            expected = _as_float(transfer.get("planner_expected_seconds"))
            actual = _as_float(transfer.get("wall_time_s"))
            if expected and actual and expected > 0 and actual > 0:
                transfer_ratios.append(actual / expected)

            planned_sum = 0.0
            actual_sum = 0.0
            for sample in _lane_samples(transfer):
                samples.append(sample)
                planned_sum += sample.planned_mbps
                actual_sum += sample.actual_mbps
            if planned_sum > 0 and actual_sum > 0:
                aggregate_ratios.append(actual_sum / planned_sum)

    by_kind: dict[str, list[float]] = {}
    for sample in samples:
        by_kind.setdefault(sample.kind, []).append(sample.actual_to_planned)

    rate_factors: dict[str, float] = {}
    kind_stats: dict[str, dict[str, float]] = {}
    for kind, ratios in sorted(by_kind.items()):
        median = _median(ratios)
        factor = _shrunk_factor(median, len(ratios))
        rate_factors[kind] = round(_clamp(factor, 0.35, 2.5), 4)
        kind_stats[kind] = {
            "samples": float(len(ratios)),
            "median_actual_to_planned": round(median, 4),
            "shrunk_rate_factor": rate_factors[kind],
            "log_cv": round(_log_cv(ratios), 4),
        }

    parallelism = 0.9
    if aggregate_ratios:
        parallelism = _clamp(_shrunk_factor(_median(aggregate_ratios), len(aggregate_ratios)), 0.75, 1.05)

    lane_cv = max(0.12, _log_cv([s.actual_to_planned for s in samples]))
    if transfer_ratios:
        lane_cv = max(lane_cv, _log_cv(transfer_ratios))

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sample_count": len(samples),
        "transfer_count": len(transfer_ratios),
        "kind_stats": kind_stats,
        "objective": {
            "rate_factors": rate_factors,
            "parallelism_efficiency": round(parallelism, 4),
            "lane_rate_cv": round(_clamp(lane_cv, 0.05, 0.8), 4),
        },
        "notes": [
            "rate_factors use median actual/planned lane Mbps with shrinkage toward 1.0",
            "parallelism_efficiency uses aggregate actual/planned lane Mbps with shrinkage",
            "lane_rate_cv uses log-ratio dispersion so uncertainty grows with real variance",
        ],
    }


def write_outputs(matrix: dict[str, Any], out_base: Path) -> dict[str, Path]:
    out_base.parent.mkdir(parents=True, exist_ok=True)
    json_path = out_base.with_suffix(".json")
    md_path = out_base.with_suffix(".md")
    pdf_path = out_base.with_suffix(".pdf")
    calibration_path = out_base.with_name(out_base.name + "-calibration.json")

    json_path.write_text(json.dumps(matrix, indent=2, sort_keys=True))
    calibration_path.write_text(json.dumps(matrix["calibration"], indent=2, sort_keys=True))
    md = build_markdown(matrix, json_path, calibration_path, pdf_path)
    md_path.write_text(md)
    write_simple_pdf(md, pdf_path)
    return {
        "json": json_path,
        "markdown": md_path,
        "pdf": pdf_path,
        "calibration": calibration_path,
    }


def build_markdown(
    matrix: dict[str, Any],
    json_path: Path,
    calibration_path: Path,
    pdf_path: Path,
) -> str:
    lines: list[str] = []
    lines.append("# Slipstream Long-Download Matrix")
    lines.append("")
    lines.append(f"Generated: `{matrix['generated_at']}`")
    lines.append(f"Runs analyzed: **{matrix['run_count']}**")
    lines.append("")
    lines.append("## Results")
    lines.append("")
    lines.append("| run | URL | trial | time | integrity | planner estimate | data transfer |")
    lines.append("| --- | --- | --- | ---: | --- | ---: | ---: |")
    extra_rows: list[list[str]] = []
    for run in matrix["runs"]:
        run_name = Path(run["run_dir"]).name
        url = _short(run.get("url") or "")
        trials = {trial["trial"]: trial for trial in run.get("trials", [])}
        represented_transfers: set[str] = set()
        for name in TRIAL_ORDER:
            trial = trials.get(name)
            if not trial:
                continue
            transfer = _transfer_for_trial(run.get("transfers", []), name)
            if transfer and transfer.get("transfer_id"):
                represented_transfers.add(str(transfer["transfer_id"]))
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{run_name}`",
                        f"`{url}`",
                        f"`{name}`",
                        trial.get("time", "n/a"),
                        trial.get("integrity", "BASELINE" if name == "curl" else "n/a"),
                        _format_seconds(transfer.get("planner_expected_seconds") if transfer else None),
                        _format_seconds(transfer.get("wall_time_s") if transfer else None),
                    ]
                )
                + " |"
            )
        for transfer in run.get("transfers", []):
            transfer_id = str(transfer.get("transfer_id") or "")
            if transfer_id in represented_transfers:
                continue
            result = run.get("result") or {}
            extra_rows.append(
                [
                    f"`{run_name}`",
                    f"`{url}`",
                    f"`{_short(str(transfer.get('rationale') or transfer.get('mode') or 'transfer'))}`",
                    _format_seconds(transfer.get("wall_time_s")),
                    str(
                        result.get("integrity")
                        or ("PASS" if transfer.get("wall_time_s") is not None else "n/a")
                    ),
                    _format_seconds(transfer.get("planner_expected_seconds")),
                    _format_seconds(transfer.get("wall_time_s")),
                ]
            )
    lines.append("")
    if extra_rows:
        lines.append("## Additional Transfers")
        lines.append("")
        lines.append("| run | URL | plan | time | integrity | planner estimate | data transfer |")
        lines.append("| --- | --- | --- | ---: | --- | ---: | ---: |")
        for row in extra_rows:
            lines.append("| " + " | ".join(row) + " |")
        lines.append("")
    lines.append("## Calibration")
    lines.append("")
    cal = matrix["calibration"]
    obj = cal["objective"]
    lines.append(f"- Lane samples: `{cal['sample_count']}`")
    lines.append(f"- Transfer samples: `{cal['transfer_count']}`")
    lines.append(f"- Parallelism efficiency: `{obj.get('parallelism_efficiency')}`")
    lines.append(f"- Lane-rate CV: `{obj.get('lane_rate_cv')}`")
    for kind, factor in sorted(obj.get("rate_factors", {}).items()):
        stats = cal.get("kind_stats", {}).get(kind, {})
        lines.append(
            f"- `{kind}` rate factor: `{factor}` "
            f"(median actual/planned `{stats.get('median_actual_to_planned', 'n/a')}`)"
        )
    lines.append("")
    lines.append("Use this calibration with:")
    lines.append("")
    lines.append(f"`SLIPSTREAM_PLANNER_CALIBRATION={calibration_path}`")
    lines.append("")
    lines.append("Or install it as the default user calibration with:")
    lines.append("")
    lines.append(f"`cp {calibration_path} ~/.slipstream/planner-calibration.json`")
    lines.append("")
    lines.append("## Artifacts")
    lines.append("")
    lines.append(f"- Matrix JSON: `{json_path}`")
    lines.append(f"- Calibration JSON: `{calibration_path}`")
    lines.append(f"- PDF: `{pdf_path}`")
    return "\n".join(lines) + "\n"


def write_simple_pdf(markdown: str, path: Path) -> None:
    """Write a dependency-free text PDF from the Markdown report."""
    lines: list[str] = []
    for raw in markdown.splitlines():
        clean = raw.replace("`", "")
        if clean.startswith("| "):
            clean = clean.replace("|", " ")
        prefix = ""
        if clean.startswith("# "):
            prefix = ""
            clean = clean[2:].upper()
        elif clean.startswith("## "):
            prefix = ""
            clean = clean[3:]
        for wrapped in textwrap.wrap(clean, width=96) or [""]:
            lines.append(prefix + wrapped)

    pages = [lines[i : i + 54] for i in range(0, len(lines), 54)] or [[]]
    objects: list[str] = []
    page_ids: list[int] = []
    for page in pages:
        stream_lines = ["BT /F1 9 Tf 48 750 Td"]
        for i, line in enumerate(page):
            if i:
                stream_lines.append("0 -13 Td")
            stream_lines.append(f"({_pdf_escape(line)}) Tj")
        stream_lines.append("ET")
        stream = "\n".join(stream_lines)
        content_id = len(objects) + 1
        objects.append(
            f"<< /Length {len(stream.encode('latin-1', 'replace'))} >>\nstream\n{stream}\nendstream"
        )
        page_id = len(objects) + 1
        page_ids.append(page_id)
        objects.append(
            f"<< /Type /Page /Parent 0 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 0 0 R >> >> /Contents {content_id} 0 R >>"
        )

    font_id = len(objects) + 1
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pages_id = len(objects) + 1
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>")
    catalog_id = len(objects) + 1
    objects.append(f"<< /Type /Catalog /Pages {pages_id} 0 R >>")

    fixed_objects = []
    for obj in objects:
        fixed_objects.append(
            obj.replace("/Parent 0 0 R", f"/Parent {pages_id} 0 R").replace(
                "/F1 0 0 R", f"/F1 {font_id} 0 R"
            )
        )

    chunks = ["%PDF-1.4\n"]
    offsets = [0]
    for i, obj in enumerate(fixed_objects, 1):
        offsets.append(sum(len(chunk.encode("latin-1", "replace")) for chunk in chunks))
        chunks.append(f"{i} 0 obj\n{obj}\nendobj\n")
    xref = sum(len(chunk.encode("latin-1", "replace")) for chunk in chunks)
    chunks.append(f"xref\n0 {len(fixed_objects) + 1}\n")
    chunks.append("0000000000 65535 f\n")
    for offset in offsets[1:]:
        chunks.append(f"{offset:010d} 00000 n\n")
    chunks.append(
        f"trailer << /Size {len(fixed_objects) + 1} /Root {catalog_id} 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    )
    path.write_bytes("".join(chunks).encode("latin-1", "replace"))


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _read_events(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    try:
        for line in path.read_text().splitlines():
            if line.strip():
                events.append(json.loads(line))
    except (OSError, json.JSONDecodeError):
        return events
    return events


def _read_key_value_file(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return result
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key:
            result[key] = value
    return result


def _transfer_records(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for event in events:
        transfer_id = event.get("transfer_id")
        if not transfer_id:
            continue
        record = by_id.setdefault(transfer_id, {"transfer_id": transfer_id})
        if transfer_id not in order:
            order.append(transfer_id)
        kind = event.get("kind")
        payload = event.get("payload") or {}
        if kind == "transfer.started":
            record.update(
                {
                    "url": payload.get("url"),
                    "size": payload.get("size"),
                    "mode": payload.get("mode"),
                }
            )
        elif kind == "plan.selected":
            chosen = payload.get("chosen") or {}
            record["rationale"] = chosen.get("rationale")
            record["planner_expected_seconds"] = chosen.get("expected_seconds")
            record["planned_lanes"] = chosen.get("lanes", [])
            record["breakdown"] = chosen.get("breakdown", {})
        elif kind == "transfer.completed":
            record["wall_time_s"] = payload.get("wall_time_s")
            record["lanes"] = payload.get("lanes", [])
            record.setdefault(
                "planner_expected_seconds",
                payload.get("planner_expected_seconds"),
            )
    return [by_id[transfer_id] for transfer_id in order]


def _normalize_trials(
    trials: list[dict[str, Any]], transfers: list[dict[str, Any]]
) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    for trial in trials:
        row = {str(k): str(v) for k, v in trial.items()}
        row.setdefault("integrity", "BASELINE" if row.get("trial") == "curl" else "n/a")
        normalized.append(row)
    if normalized:
        return normalized
    for transfer in transfers:
        normalized.append(
            {
                "trial": str(transfer.get("rationale") or transfer.get("mode") or "transfer"),
                "time": _format_seconds(transfer.get("wall_time_s")),
                "integrity": "PASS",
            }
        )
    return normalized


def _lane_samples(transfer: dict[str, Any]) -> list[LaneSample]:
    planned = {
        str(lane.get("label")): lane for lane in transfer.get("planned_lanes", [])
    }
    samples: list[LaneSample] = []
    for actual in transfer.get("lanes", []):
        label = str(actual.get("label"))
        plan = planned.get(label)
        if not plan:
            continue
        planned_mbps = _as_float(plan.get("throughput_mbps")) or 0.0
        actual_mbps = _as_float(actual.get("mbps")) or 0.0
        if planned_mbps <= 0 or actual_mbps <= 0:
            continue
        samples.append(
            LaneSample(
                kind=str(plan.get("kind") or "unknown"),
                label=label,
                planned_mbps=planned_mbps,
                actual_mbps=actual_mbps,
            )
        )
    return samples


def _transfer_for_trial(transfers: list[dict[str, Any]], trial: str) -> dict[str, Any] | None:
    if trial == "curl":
        return None
    if not transfers:
        return None
    # phase2_real.sh emits transfer events in the same order as Slipstream trials.
    slipstream_trials = [name for name in TRIAL_ORDER if name != "curl"]
    try:
        return transfers[slipstream_trials.index(trial)]
    except (ValueError, IndexError):
        return None


def _first_transfer_url(transfers: list[dict[str, Any]]) -> str | None:
    for transfer in transfers:
        if transfer.get("url"):
            return str(transfer["url"])
    return None


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = value.rstrip("s")
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _median(values: list[float]) -> float:
    return statistics.median(values) if values else 1.0


def _shrunk_factor(median: float, n: int) -> float:
    weight = min(0.85, n / (n + 5.0))
    return 1.0 + (median - 1.0) * weight


def _log_cv(values: list[float]) -> float:
    clean = [v for v in values if v > 0 and math.isfinite(v)]
    if len(clean) < 2:
        return 0.0
    logs = [math.log(v) for v in clean]
    return statistics.pstdev(logs)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _format_seconds(value: Any) -> str:
    numeric = _as_float(value)
    if numeric is None:
        return "n/a"
    return f"{numeric:.2f}s"


def _short(value: str, limit: int = 64) -> str:
    if len(value) <= limit:
        return value
    return value[:35] + "..." + value[-26:]


def _pdf_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", action="append", default=[], help="URL to test")
    parser.add_argument(
        "--profile",
        choices=("gb", "multigb"),
        default="gb",
        help="built-in URL profile when --url is not supplied",
    )
    parser.add_argument("--trials", type=int, default=1, help="trials per URL")
    parser.add_argument("--curl-max-time", type=int, default=1800)
    parser.add_argument(
        "--from-run",
        action="append",
        default=[],
        help="existing bench/runs directory to analyze without downloading",
    )
    parser.add_argument(
        "--out",
        default="",
        help="output basename; default bench/runs/long-<timestamp>/matrix",
    )
    parser.add_argument(
        "--install-calibration",
        action="store_true",
        help="also write calibration to ~/.slipstream/planner-calibration.json",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_base = Path(args.out) if args.out else REPO / "bench" / "runs" / f"long-{stamp}" / "matrix"

    if args.from_run:
        run_dirs = [Path(p).expanduser().resolve() for p in args.from_run]
    else:
        urls = args.url or list(
            DEFAULT_MULTIGB_URLS if args.profile == "multigb" else DEFAULT_GB_URLS
        )
        run_dirs = run_phase2_matrix(
            urls=urls,
            trials=max(1, args.trials),
            curl_max_time=args.curl_max_time,
            out_dir=out_base.parent,
        )

    matrix = analyze_runs(run_dirs)
    paths = write_outputs(matrix, out_base)
    if args.install_calibration:
        default_calibration = Path("~/.slipstream/planner-calibration.json").expanduser()
        default_calibration.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(paths["calibration"], default_calibration)
        paths["installed_calibration"] = default_calibration
    print("[matrix] wrote:")
    for name, path in paths.items():
        print(f"  {name}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
