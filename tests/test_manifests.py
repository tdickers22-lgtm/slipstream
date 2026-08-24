"""Regression tests for download + upload manifest helpers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from slipstream.chunking import build_chunks
from slipstream.constants import MANIFEST_VERSION
from slipstream.manifests.download import (
    chunks_from_manifest,
    make_manifest,
    manifest_is_compatible,
    manifest_path_for,
    mark_chunk_done,
    part_path_for,
    prepare_resume_state,
)
from slipstream.manifests.signing import SIGNATURE_FIELD, verify_manifest_signature
from slipstream.manifests.receipts import (
    download_receipt_path,
    upload_receipt_path,
    verify_receipt,
    write_download_receipt,
    write_upload_receipt,
)
from slipstream.manifests.upload import (
    make_upload_manifest,
    mark_upload_chunk_done,
    prepare_upload_resume_state,
    upload_manifest_is_compatible,
    upload_manifest_path_for,
)
from slipstream.models import Lane, SourceInfo


def _source(size: int = 1024) -> SourceInfo:
    return SourceInfo(final_url="https://example.com/file.bin", size=size, supports_ranges=True)


class TestDownloadManifestPaths:
    def test_part_path_appends_part(self, tmp_path: Path) -> None:
        output = tmp_path / "foo.iso"
        assert part_path_for(output).name == "foo.iso.part"

    def test_manifest_path_appends_manifest_json(self, tmp_path: Path) -> None:
        output = tmp_path / "foo.iso"
        assert manifest_path_for(output).name == "foo.iso.part.manifest.json"


class TestMakeManifest:
    def test_contains_version_and_chunks(self) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        m = make_manifest(source, 100, chunks)
        assert m["version"] == MANIFEST_VERSION
        assert m["size"] == 300
        assert m["chunk_size"] == 100
        assert len(m["chunks"]) == 3
        for item in m["chunks"]:
            assert item["status"] == "pending"

    def test_manifest_is_compatible_true_when_matching(self) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        m = make_manifest(source, 100, chunks)
        assert manifest_is_compatible(m, source)

    def test_manifest_is_compatible_false_when_size_differs(self) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        m = make_manifest(source, 100, chunks)
        other = _source(400)
        assert not manifest_is_compatible(m, other)

    def test_manifest_is_compatible_false_when_etag_differs(self) -> None:
        source = SourceInfo(
            final_url="https://example.com/file.bin",
            size=300,
            supports_ranges=True,
            etag='"old"',
        )
        chunks = build_chunks(size=300, chunk_size=100)
        m = make_manifest(source, 100, chunks)
        changed = SourceInfo(
            final_url=source.final_url,
            size=source.size,
            supports_ranges=True,
            etag='"new"',
        )
        assert not manifest_is_compatible(m, changed)

    def test_manifest_is_compatible_false_when_last_modified_differs(self) -> None:
        source = SourceInfo(
            final_url="https://example.com/file.bin",
            size=300,
            supports_ranges=True,
            last_modified="Tue, 21 Apr 2026 12:00:00 GMT",
        )
        chunks = build_chunks(size=300, chunk_size=100)
        m = make_manifest(source, 100, chunks)
        changed = SourceInfo(
            final_url=source.final_url,
            size=source.size,
            supports_ranges=True,
            last_modified="Wed, 22 Apr 2026 12:00:00 GMT",
        )
        assert not manifest_is_compatible(m, changed)


class TestChunksFromManifest:
    def test_all_chunks(self) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        m = make_manifest(source, 100, chunks)
        m["chunks"][0]["status"] = "done"
        m["chunks"][0]["sha256"] = "a" * 64
        assert len(chunks_from_manifest(m)) == 3

    def test_only_pending(self) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        m = make_manifest(source, 100, chunks)
        m["chunks"][0]["status"] = "done"
        m["chunks"][0]["sha256"] = "a" * 64
        pending = chunks_from_manifest(m, only_pending=True)
        assert len(pending) == 2
        assert pending[0].index == 1


class TestManifestStructure:
    @pytest.mark.parametrize("mutation", ["gap", "overlap", "duplicate", "status", "digest"])
    def test_rejects_non_partition_or_unverifiable_chunks(self, mutation: str) -> None:
        source = _source(300)
        manifest = make_manifest(source, 100, build_chunks(300, 100))
        if mutation == "gap":
            manifest["chunks"][1]["start"] = 101
        elif mutation == "overlap":
            manifest["chunks"][1]["start"] = 99
        elif mutation == "duplicate":
            manifest["chunks"][1]["index"] = 0
        elif mutation == "status":
            manifest["chunks"][0]["status"] = "surprise"
        else:
            manifest["chunks"][0]["status"] = "done"
            manifest["chunks"][0]["sha256"] = "not-a-digest"
        assert not manifest_is_compatible(manifest, source)


class TestPrepareResumeState:
    def test_creates_fresh_manifest_and_truncated_part(self, tmp_path: Path) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        output = tmp_path / "foo.bin"
        tmp, mf_path, manifest, pending, completed, reused = prepare_resume_state(
            output, source, 100, chunks, force=False, resume=True,
        )
        assert not reused
        assert completed == 0
        assert len(pending) == 3
        assert tmp.exists() and tmp.stat().st_size == 300
        assert mf_path.exists()

    def test_reuses_matching_manifest(self, tmp_path: Path) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        output = tmp_path / "foo.bin"

        _, mf_path, manifest, _, _, _ = prepare_resume_state(
            output, source, 100, chunks, force=False, resume=True,
        )

        tmp = part_path_for(output)
        with open(tmp, "r+b") as f:
            f.seek(0)
            f.write(b"A" * 100)
        import hashlib

        sha = hashlib.sha256(b"A" * 100).hexdigest()
        manifest["chunks"][0]["status"] = "done"
        manifest["chunks"][0]["sha256"] = sha
        mf_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))

        _, _, manifest2, pending, completed, reused = prepare_resume_state(
            output, source, 100, chunks, force=False, resume=True,
        )
        assert reused
        assert completed == 100
        assert len(pending) == 2

    def test_force_clears_state(self, tmp_path: Path) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        output = tmp_path / "foo.bin"
        prepare_resume_state(output, source, 100, chunks, force=False, resume=True)
        _, _, _, _, _, reused = prepare_resume_state(
            output, source, 100, chunks, force=True, resume=True
        )
        assert not reused

    def test_non_object_manifest_is_discarded(self, tmp_path: Path) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        output = tmp_path / "foo.bin"
        part_path_for(output).write_bytes(b"x" * 300)
        manifest_path_for(output).write_text("[]")

        _, _, manifest, pending, completed, reused = prepare_resume_state(
            output, source, 100, chunks, force=False, resume=True
        )

        assert not reused
        assert isinstance(manifest, dict)
        assert completed == 0
        assert len(pending) == 3

    def test_signed_manifest_rejects_tampering(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("SLIPSTREAM_MANIFEST_KEY", "test-key")
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        output = tmp_path / "foo.bin"
        _, mf_path, manifest, _, _, _ = prepare_resume_state(
            output, source, 100, chunks, force=False, resume=True,
        )
        assert SIGNATURE_FIELD in manifest
        assert verify_manifest_signature(manifest)

        tampered = json.loads(mf_path.read_text())
        tampered["chunks"][0]["status"] = "done"
        mf_path.write_text(json.dumps(tampered, indent=2, sort_keys=True))

        _, _, manifest2, pending, completed, reused = prepare_resume_state(
            output, source, 100, chunks, force=False, resume=True,
        )
        assert not reused
        assert completed == 0
        assert len(pending) == 3
        assert verify_manifest_signature(manifest2)


class TestMarkChunkDone:
    def test_marks_chunk_and_persists(self, tmp_path: Path) -> None:
        source = _source(300)
        chunks = build_chunks(size=300, chunk_size=100)
        output = tmp_path / "foo.bin"
        _, mf_path, manifest, _, _, _ = prepare_resume_state(
            output, source, 100, chunks, force=False, resume=True,
        )

        lane = Lane(kind="direct", label="direct")
        asyncio.run(
            mark_chunk_done(manifest, mf_path, asyncio.Lock(), chunks[0], "d" * 64, lane)
        )

        reloaded = json.loads(mf_path.read_text())
        assert reloaded["chunks"][0]["status"] == "done"
        assert reloaded["chunks"][0]["sha256"] == "d" * 64
        assert reloaded["chunks"][0]["lane"] == "direct"


class TestUploadManifest:
    def test_path_includes_url_hash(self, tmp_path: Path) -> None:
        f = tmp_path / "data.bin"
        f.write_bytes(b"x" * 10)
        p1 = upload_manifest_path_for(f, "https://a.example/x")
        p2 = upload_manifest_path_for(f, "https://b.example/x")
        assert p1 != p2
        assert p1.name.startswith("data.bin.upload-")

    def test_make_and_compatible(self, tmp_path: Path) -> None:
        f = tmp_path / "data.bin"
        f.write_bytes(b"x" * 300)
        chunks = build_chunks(size=300, chunk_size=100)
        manifest = make_upload_manifest(f, "https://a.example/x", 100, chunks)
        assert manifest["operation"] == "upload"
        assert manifest["size"] == 300
        assert upload_manifest_is_compatible(manifest, f, "https://a.example/x")

    def test_incompatible_when_target_differs(self, tmp_path: Path) -> None:
        f = tmp_path / "data.bin"
        f.write_bytes(b"x" * 300)
        chunks = build_chunks(size=300, chunk_size=100)
        manifest = make_upload_manifest(f, "https://a.example/x", 100, chunks)
        assert not upload_manifest_is_compatible(manifest, f, "https://other.example/x")


class TestPrepareUploadResumeState:
    def test_creates_fresh(self, tmp_path: Path) -> None:
        f = tmp_path / "data.bin"
        f.write_bytes(b"x" * 300)
        chunks = build_chunks(size=300, chunk_size=100)
        mf_path, manifest, pending, completed, reused = prepare_upload_resume_state(
            f, "https://a.example/x", 100, chunks, force=False, resume=True,
        )
        assert not reused
        assert completed == 0
        assert len(pending) == 3
        assert mf_path.exists()

    def test_mark_upload_chunk_done_persists(self, tmp_path: Path) -> None:
        f = tmp_path / "data.bin"
        f.write_bytes(b"x" * 300)
        chunks = build_chunks(size=300, chunk_size=100)
        mf_path, manifest, _, _, _ = prepare_upload_resume_state(
            f, "https://a.example/x", 100, chunks, force=False, resume=True,
        )
        lane = Lane(kind="helper", label="h1", helper_url="https://h1")
        asyncio.run(
            mark_upload_chunk_done(manifest, mf_path, asyncio.Lock(), chunks[0], "d" * 64, lane)
        )
        reloaded = json.loads(mf_path.read_text())
        assert reloaded["chunks"][0]["status"] == "done"
        assert reloaded["chunks"][0]["lane"] == "helper:https://h1"

    def test_non_object_upload_manifest_is_discarded(self, tmp_path: Path) -> None:
        f = tmp_path / "data.bin"
        f.write_bytes(b"x" * 300)
        chunks = build_chunks(size=300, chunk_size=100)
        path = upload_manifest_path_for(f, "https://a.example/x")
        path.write_text('"not an object"')

        _, manifest, pending, completed, reused = prepare_upload_resume_state(
            f,
            "https://a.example/x",
            100,
            chunks,
            force=False,
            resume=True,
        )

        assert not reused
        assert isinstance(manifest, dict)
        assert completed == 0
        assert len(pending) == 3

    def test_signed_upload_manifest_rejects_tampering(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("SLIPSTREAM_MANIFEST_KEY", "test-key")
        f = tmp_path / "data.bin"
        f.write_bytes(b"x" * 300)
        chunks = build_chunks(size=300, chunk_size=100)
        mf_path, manifest, _, _, _ = prepare_upload_resume_state(
            f, "https://a.example/x", 100, chunks, force=False, resume=True,
        )
        assert SIGNATURE_FIELD in manifest
        assert verify_manifest_signature(manifest)

        tampered = json.loads(mf_path.read_text())
        tampered["chunks"][0]["status"] = "done"
        mf_path.write_text(json.dumps(tampered, indent=2, sort_keys=True))

        _, manifest2, pending, completed, reused = prepare_upload_resume_state(
            f, "https://a.example/x", 100, chunks, force=False, resume=True,
        )
        assert not reused
        assert completed == 0
        assert len(pending) == 3
        assert verify_manifest_signature(manifest2)


class TestReceipts:
    def test_download_receipt_contains_artifact_hash(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("SLIPSTREAM_MANIFEST_KEY", "receipt-key")
        output = tmp_path / "out.bin"
        output.write_bytes(b"hello")
        path = write_download_receipt(
            output,
            "https://origin.example/out.bin",
            size=5,
            wall_time_s=1.25,
            lanes=[Lane(kind="direct", label="direct", bytes_done=5, elapsed_s=1.25)],
            planner_expected_seconds=1.5,
        )
        receipt = json.loads(path.read_text())
        assert path == download_receipt_path(output)
        assert receipt["operation"] == "download"
        assert receipt["size"] == 5
        assert receipt["sha256"]
        assert receipt["artifact"] == str(output.resolve())
        assert receipt["planner_expected_seconds"] == 1.5
        assert verify_manifest_signature(receipt)
        result = verify_receipt(path)
        assert result["sha256_ok"]
        assert result["signature_status"] == "valid"

    def test_receipt_verification_rejects_non_object_json(self, tmp_path: Path) -> None:
        path = tmp_path / "receipt.json"
        path.write_text("[]")
        with pytest.raises(ValueError, match="JSON object"):
            verify_receipt(path)

    def test_upload_receipt_path_is_target_specific(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("SLIPSTREAM_MANIFEST_KEY", "receipt-key")
        file_path = tmp_path / "in.bin"
        file_path.write_bytes(b"hello")
        path = write_upload_receipt(
            file_path,
            "https://target.example/upload",
            size=5,
            wall_time_s=1.0,
            lanes=[],
        )
        receipt = json.loads(path.read_text())
        assert path == upload_receipt_path(file_path, "https://target.example/upload")
        assert receipt["operation"] == "upload"
        assert receipt["target_url"] == "https://target.example/upload"
        assert verify_manifest_signature(receipt)

    def test_receipts_redact_url_credentials_and_query_parameters(
        self, tmp_path: Path
    ) -> None:
        output = tmp_path / "artifact.bin"
        output.write_bytes(b"payload")
        path = write_download_receipt(
            output,
            "https://user:password@example.test/file.bin?token=secret#fragment",
            size=7,
            wall_time_s=1.0,
            lanes=[],
        )
        receipt = json.loads(path.read_text())
        assert receipt["source_url"] == "https://example.test/file.bin"
        assert "password" not in path.read_text()
        assert "secret" not in path.read_text()

    def test_receipt_verification_detects_artifact_change(
        self, tmp_path: Path
    ) -> None:
        output = tmp_path / "out.bin"
        output.write_bytes(b"before")
        path = write_download_receipt(
            output,
            "https://origin.example/out.bin",
            size=6,
            wall_time_s=1.0,
            lanes=[],
        )
        output.write_bytes(b"after")
        result = verify_receipt(path)
        assert not result["sha256_ok"]
        assert result["signature_status"] == "unsigned"
