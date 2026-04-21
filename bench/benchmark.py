"""Slipstream benchmark harness.

Runs curl, aria2c (if available), and slipstream against the same source URL(s),
measures elapsed wall time and throughput, verifies byte integrity via SHA-256,
and writes a markdown report plus JSON/CSV traces.

Usage:
    python bench/benchmark.py URL [URL ...] [-n TRIALS] [--methods curl,aria2c,slipstream]

Example:
    python bench/benchmark.py \\
        https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz \\
        -n 3 --out bench/out/run1
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median, stdev


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_curl(url: str, out: Path) -> None:
    subprocess.run(
        ["curl", "-sSLo", str(out), "--fail", url],
        check=True,
    )


def run_aria(url: str, out: Path) -> None:
    subprocess.run(
        [
            "aria2c",
            "-x",
            "16",
            "-s",
            "16",
            "--console-log-level=warn",
            "--allow-overwrite=true",
            "-d",
            str(out.parent),
            "-o",
            out.name,
            url,
        ],
        check=True,
    )


def run_slipstream(url: str, out: Path, coordinator: str, secret: str) -> None:
    env = {**os.environ, "SLIPSTREAM_COORDINATOR": coordinator}
    if secret:
        env["SLIPSTREAM_SECRET"] = secret
    extra_args = shlex.split(os.environ.get("SLIPSTREAM_ARGS", ""))
    subprocess.run(
        ["slipstream", "-f", url, "-o", str(out), *extra_args],
        check=True,
        env=env,
    )


def measure(
    method: str, url: str, trial: int, workdir: Path, coordinator: str, secret: str
) -> dict:
    out = workdir / f"{method}.{trial}.bin"
    out.unlink(missing_ok=True)

    t0 = time.perf_counter()
    err = None
    try:
        if method == "curl":
            run_curl(url, out)
        elif method == "aria2c":
            run_aria(url, out)
        elif method == "slipstream":
            run_slipstream(url, out, coordinator, secret)
        else:
            raise ValueError(f"unknown method {method!r}")
    except subprocess.CalledProcessError as e:
        err = f"{method} exited with {e.returncode}"
    except Exception as e:  # noqa: BLE001
        err = f"{method} raised: {e}"
    elapsed = time.perf_counter() - t0

    if err:
        out.unlink(missing_ok=True)
        return {
            "method": method,
            "trial": trial,
            "url": url,
            "ok": False,
            "elapsed_s": round(elapsed, 3),
            "error": err,
        }

    sz = out.stat().st_size
    sha = sha256_of(out)
    out.unlink(missing_ok=True)
    return {
        "method": method,
        "trial": trial,
        "url": url,
        "ok": True,
        "bytes": sz,
        "elapsed_s": round(elapsed, 3),
        "throughput_mbps": round(sz * 8 / elapsed / 1e6, 2),
        "sha256": sha,
    }


def summarize_trials(results: list[dict], url: str, method: str) -> dict:
    subset = [r for r in results if r["url"] == url and r["method"] == method]
    ok = [r for r in subset if r["ok"]]
    failed = len(subset) - len(ok)
    if not ok:
        return {"ok": False, "failed": failed, "trials": len(subset)}
    mbps = [float(r["throughput_mbps"]) for r in ok]
    elapsed = [float(r["elapsed_s"]) for r in ok]
    size = int(ok[0]["bytes"])
    avg = mean(mbps)
    sd = stdev(mbps) if len(mbps) > 1 else 0.0
    return {
        "ok": True,
        "trials": len(subset),
        "successes": len(ok),
        "failed": failed,
        "bytes": size,
        "median_mbps": median(mbps),
        "mean_mbps": avg,
        "min_mbps": min(mbps),
        "max_mbps": max(mbps),
        "stdev_mbps": sd,
        "cv": sd / avg if avg else 0.0,
        "median_elapsed_s": median(elapsed),
        "mean_elapsed_s": mean(elapsed),
    }


def write_csv(results: list[dict], path: Path) -> None:
    fieldnames = [
        "timestamp",
        "url",
        "method",
        "trial",
        "ok",
        "bytes",
        "elapsed_s",
        "throughput_mbps",
        "sha256",
        "error",
    ]
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in results:
            writer.writerow({field: row.get(field, "") for field in fieldnames})


def build_report(results: list[dict], meta: dict, methods: list[str], urls: list[str]) -> str:
    lines: list[str] = []
    lines.append("# Slipstream Benchmark Report")
    lines.append("")
    lines.append(f"- Generated: `{meta['generated_at']}`")
    lines.append(f"- Client host: `{meta['client_host']}`")
    lines.append(f"- Trials per method: **{meta['trials']}**")
    lines.append(f"- Methods: {', '.join(f'`{m}`' for m in methods)}")
    lines.append(f"- Coordinator: `{meta['coordinator']}`")
    lines.append("")

    lines.append("## Summary")
    lines.append("")
    header = [
        "URL",
        "Method",
        "Size",
        "Median Mbps",
        "Mean Mbps",
        "Min-Max",
        "Std dev",
        "CV",
        "Failures",
        "Median elapsed",
        "Speedup vs curl",
        "Median time saved",
    ]
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join(["---"] * len(header)) + " |")
    for url in urls:
        summaries = {method: summarize_trials(results, url, method) for method in methods}
        curl = summaries.get("curl", {})
        for method in methods:
            summary = summaries[method]
            row = [f"`{url_short(url)}`", f"`{method}`"]
            if not summary["ok"]:
                row.extend(["—", "—", "—", "—", "—", "—", str(summary["failed"]), "—", "n/a", "n/a"])
            else:
                speedup = "n/a"
                saved = "n/a"
                if curl.get("ok") and method != "curl":
                    speedup = f"{summary['median_mbps'] / curl['median_mbps']:.2f}x"
                    saved_s = curl["median_elapsed_s"] - summary["median_elapsed_s"]
                    saved = f"{saved_s:.2f}s"
                row.extend(
                    [
                        f"{summary['bytes']:,}",
                        f"{summary['median_mbps']:.2f}",
                        f"{summary['mean_mbps']:.2f}",
                        f"{summary['min_mbps']:.2f}-{summary['max_mbps']:.2f}",
                        f"{summary['stdev_mbps']:.2f}",
                        f"{summary['cv']:.3f}",
                        str(summary["failed"]),
                        f"{summary['median_elapsed_s']:.2f}s",
                        speedup,
                        saved,
                    ]
                )
            lines.append("| " + " | ".join(row) + " |")
    lines.append("")

    lines.append("## Integrity check")
    lines.append("")
    lines.append("All methods should produce the exact same bytes for a given URL.")
    lines.append("")
    any_mismatch = False
    for url in urls:
        shas = {}
        for method in methods:
            subset = [r for r in results if r["url"] == url and r["method"] == method and r["ok"]]
            if subset:
                shas[method] = subset[0]["sha256"]
        if len(set(shas.values())) <= 1:
            sha = next(iter(shas.values()), "—")
            lines.append(f"- `{url_short(url)}`: ✅ all methods match (`{sha[:16]}…`)")
        else:
            any_mismatch = True
            lines.append(f"- `{url_short(url)}`: ❌ **SHA256 MISMATCH across methods**")
            for method, sha in shas.items():
                lines.append(f"    - `{method}` → `{sha}`")
    if any_mismatch:
        lines.append("")
        lines.append("> **A mismatch means at least one method produced wrong bytes. Do not publish.**")
    lines.append("")

    lines.append("## Raw trial data")
    lines.append("")
    lines.append("| # | method | trial | bytes | elapsed_s | Mbps | ok | sha256 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for i, r in enumerate(results, 1):
        if r["ok"]:
            lines.append(
                f"| {i} | `{r['method']}` | {r['trial']} | {r['bytes']:,} | "
                f"{r['elapsed_s']} | {r['throughput_mbps']} | yes | `{r['sha256'][:16]}…` |"
            )
        else:
            lines.append(
                f"| {i} | `{r['method']}` | {r['trial']} | — | {r['elapsed_s']} | — | **no** | {r.get('error', '?')} |"
            )
    lines.append("")

    lines.append("## Methodology")
    lines.append("")
    lines.append("- `curl`: single TCP connection, direct from client to source.")
    lines.append("- `aria2c` (if tested): 16 parallel range connections, all from client IP.")
    lines.append("- `slipstream`: adaptive ranged fetches across direct and helper lanes selected by the client.")
    lines.append("- Each trial downloads the file to a temp path and computes SHA-256.")
    lines.append("- Throughput = bytes × 8 / elapsed / 1e6, reported in Mbps.")
    lines.append("- Summary reports median, mean, min, max, standard deviation, coefficient of variation, and failed trial count.")
    lines.append("- A CSV sidecar is written next to this markdown report for charting.")
    lines.append("")
    lines.append("Caveats:")
    lines.append("- Network conditions vary across trials; run more trials for tighter bounds.")
    lines.append("- Source caches may warm up between the first trial and later ones.")
    lines.append("- Slipstream speedup depends on helper placement relative to the source; a helper colocated with the source is required for the thesis to hold.")
    return "\n".join(lines)


def url_short(url: str) -> str:
    # Keep URL readable in markdown but truncate long paths.
    if len(url) <= 70:
        return url
    return url[:40] + "…" + url[-27:]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("urls", nargs="+", help="source URL(s) to benchmark")
    ap.add_argument("-n", "--trials", type=int, default=3, help="trials per method (default: 3)")
    ap.add_argument(
        "--methods",
        default="curl,slipstream",
        help="comma-separated list; 'aria2c' optional if installed",
    )
    ap.add_argument(
        "-c",
        "--coordinator",
        default=os.environ.get("SLIPSTREAM_COORDINATOR", "http://localhost:8000"),
    )
    ap.add_argument("-s", "--secret", default=os.environ.get("SLIPSTREAM_SECRET", ""))
    ap.add_argument("--out", default="bench/out/results", help="output basename (no suffix)")
    args = ap.parse_args()

    methods = [m.strip() for m in args.methods.split(",") if m.strip()]
    known = {"curl", "aria2c", "slipstream"}
    unknown = set(methods) - known
    if unknown:
        print(f"error: unknown method(s): {unknown}", file=sys.stderr)
        return 2

    for method in list(methods):
        binname = method if method != "slipstream" else "slipstream"
        if not shutil.which(binname):
            print(f"warning: `{binname}` not on PATH; dropping from methods", file=sys.stderr)
            methods.remove(method)

    if not methods:
        print("error: no runnable methods", file=sys.stderr)
        return 2

    out_base = Path(args.out)
    out_base.parent.mkdir(parents=True, exist_ok=True)

    workdir = Path(tempfile.mkdtemp(prefix="slipbench-"))
    results: list[dict] = []
    try:
        for url in args.urls:
            print(f"\n=== {url} ===")
            for method in methods:
                print(f"  [{method}]")
                for trial in range(1, args.trials + 1):
                    r = measure(method, url, trial, workdir, args.coordinator, args.secret)
                    r["timestamp"] = datetime.now(timezone.utc).isoformat()
                    results.append(r)
                    if r["ok"]:
                        print(
                            f"    trial {trial}: {r['elapsed_s']:>6.2f}s  "
                            f"{r['throughput_mbps']:>7.2f} Mbps  {r['bytes']:>12,} bytes"
                        )
                    else:
                        print(f"    trial {trial}: FAILED after {r['elapsed_s']}s: {r['error']}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    meta = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "client_host": socket.gethostname(),
        "trials": args.trials,
        "coordinator": args.coordinator,
    }

    json_path = out_base.with_suffix(".json")
    md_path = out_base.with_suffix(".md")
    csv_path = out_base.with_suffix(".csv")
    json_path.write_text(json.dumps({"meta": meta, "results": results}, indent=2))
    md_path.write_text(build_report(results, meta, methods, args.urls))
    write_csv(results, csv_path)

    print(f"\nwrote {md_path}")
    print(f"wrote {json_path}")
    print(f"wrote {csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
