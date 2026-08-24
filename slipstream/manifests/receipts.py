"""Final transfer receipts for completed artifacts."""

from __future__ import annotations

import hashlib
from pathlib import Path

from ..models import Lane
from ..utils import redact_url, utc_now
from .signing import SIGNATURE_FIELD, atomic_write_manifest, manifest_signing_key, verify_manifest_signature
from .upload import upload_manifest_path_for


def download_receipt_path(output: Path) -> Path:
    return output.with_name(f"{output.name}.slipstream-receipt.json")


def upload_receipt_path(file_path: Path, target_url: str) -> Path:
    manifest_path = upload_manifest_path_for(file_path, target_url)
    return manifest_path.with_suffix(".receipt.json")


def write_download_receipt(
    output: Path,
    source_url: str,
    *,
    size: int,
    wall_time_s: float,
    lanes: list[Lane],
    planner_expected_seconds: float | None = None,
) -> Path:
    receipt = _base_receipt(
        operation="download",
        artifact=str(output.resolve()),
        size=size,
        sha256=_file_sha256(output),
        wall_time_s=wall_time_s,
        lanes=lanes,
        planner_expected_seconds=planner_expected_seconds,
    )
    # Receipts are commonly attached to bug reports or shared with artifacts.
    # Preserve the useful origin/path while never persisting signed query
    # parameters or embedded credentials.
    receipt["source_url"] = redact_url(source_url)
    path = download_receipt_path(output)
    atomic_write_manifest(path, receipt)
    return path


def write_upload_receipt(
    file_path: Path,
    target_url: str,
    *,
    size: int,
    wall_time_s: float,
    lanes: list[Lane],
    planner_expected_seconds: float | None = None,
) -> Path:
    receipt = _base_receipt(
        operation="upload",
        artifact=str(file_path.resolve()),
        size=size,
        sha256=_file_sha256(file_path),
        wall_time_s=wall_time_s,
        lanes=lanes,
        planner_expected_seconds=planner_expected_seconds,
    )
    receipt["target_url"] = redact_url(target_url)
    path = upload_receipt_path(file_path, target_url)
    atomic_write_manifest(path, receipt)
    return path


def verify_receipt(path: Path) -> dict:
    """Verify receipt signature (when possible) and artifact SHA-256."""
    import json

    receipt = json.loads(path.read_text())
    if not isinstance(receipt, dict):
        raise ValueError("receipt must contain a JSON object")
    artifact = Path(str(receipt.get("artifact") or ""))
    expected_sha = str(receipt.get("sha256") or "")
    signature = receipt.get(SIGNATURE_FIELD)
    key = manifest_signing_key()
    if isinstance(signature, dict):
        signature_status = "valid" if key and verify_manifest_signature(receipt) else "unknown"
        if key and not verify_manifest_signature(receipt):
            signature_status = "invalid"
    else:
        signature_status = "unsigned"

    actual_sha = ""
    artifact_exists = artifact.exists() and artifact.is_file()
    if artifact_exists:
        actual_sha = _file_sha256(artifact)
    return {
        "receipt": str(path),
        "operation": receipt.get("operation"),
        "artifact": str(artifact),
        "artifact_exists": artifact_exists,
        "expected_sha256": expected_sha,
        "actual_sha256": actual_sha,
        "sha256_ok": artifact_exists and bool(expected_sha) and actual_sha == expected_sha,
        "signature_status": signature_status,
    }


def _base_receipt(
    *,
    operation: str,
    artifact: str,
    size: int,
    sha256: str,
    wall_time_s: float,
    lanes: list[Lane],
    planner_expected_seconds: float | None,
) -> dict:
    receipt = {
        "version": 1,
        "operation": operation,
        "artifact": artifact,
        "size": size,
        "sha256": sha256,
        "wall_time_s": round(wall_time_s, 3),
        "created_at": utc_now(),
        "lanes": [_lane_receipt(lane) for lane in lanes],
    }
    if planner_expected_seconds is not None:
        receipt["planner_expected_seconds"] = planner_expected_seconds
    return receipt


def _lane_receipt(lane: Lane) -> dict:
    return {
        "id": lane.id,
        "kind": lane.kind,
        "label": lane.label,
        "bytes_done": lane.bytes_done,
        "elapsed_s": lane.elapsed_s,
        "mbps": lane.measured_mbps,
        "errors": lane.errors,
        "cache_hits": lane.cache_hits,
        "retired": not lane.active,
    }


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()
