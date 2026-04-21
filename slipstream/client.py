"""Backward-compatible facade for ``slipstream.client``.

In v1 this file contained the entire CLI, engine, manifest, and probing logic.
Phase 0 of the v2 blueprint split that logic into focused packages:

* :mod:`slipstream.constants` — tunables and timeouts
* :mod:`slipstream.errors` — exception types
* :mod:`slipstream.models` — transfer dataclasses
* :mod:`slipstream.utils` — pure helpers (safe_filename, parse_size, hashing)
* :mod:`slipstream.chunking` — chunk sizing and range slicing
* :mod:`slipstream.scoring` — lane scoring and selection
* :mod:`slipstream.probes` — source / direct / helper probing
* :mod:`slipstream.manifests` — resumable download/upload manifests
* :mod:`slipstream.engine` — download + upload orchestration
* :mod:`slipstream.cli` — argparse entrypoints

This module re-exports the symbols that other packages (daemon, tests,
external scripts) historically imported from :mod:`slipstream.client`. The
``slipstream`` and ``slipstream-upload`` console scripts still point at
``slipstream.client:main`` and ``slipstream.client:upload_cli_main`` via
``pyproject.toml``.
"""

from __future__ import annotations

from .chunking import build_chunks, choose_chunk_size
from .cli.download import main
from .cli.upload import upload_cli_main
from .constants import (
    DEFAULT_PROBE_BYTES,
    DIRECT_BYPASS_FACTOR,
    FETCH_TIMEOUT,
    KIB,
    MANIFEST_VERSION,
    MAX_AUTO_CHUNK,
    MAX_UPLOAD_PROBE_BYTES,
    MIB,
    MIN_AUTO_CHUNK,
    planner_enabled_from_env,
    SLOW_HELPER_KEEP_FACTOR,
    SMALL_FILE_THRESHOLD,
    STREAM_CHUNK_SIZE,
    TARGET_CHUNKS_PER_HELPER,
)
from .engine.download import (
    download,
    download_direct_whole,
    fetch_range_once,
    run_chunk_queue,
)
from .engine.upload import (
    iter_file_range,
    run_upload_queue,
    upload_chunk_once,
    upload_file,
    upload_single_put,
)
from .errors import DownloadError, UploadError
from .manifests.download import (
    chunks_from_manifest,
    make_manifest,
    manifest_is_compatible,
    manifest_path_for,
    mark_chunk_done,
    part_path_for,
    prepare_resume_state,
)
from .manifests.receipts import (
    download_receipt_path,
    upload_receipt_path,
    verify_receipt,
    write_download_receipt,
    write_upload_receipt,
)
from .manifests.upload import (
    make_upload_manifest,
    mark_upload_chunk_done,
    prepare_upload_resume_state,
    upload_manifest_is_compatible,
    upload_manifest_path_for,
)
from .models import DirectProbe, HelperProbe, Lane, RangeChunk, SourceInfo
from .probes import (
    probe_direct,
    probe_direct_upload_target,
    probe_helper,
    probe_upload_helper,
    probe_upload_target,
    resolve_source,
    select_helpers,
    select_upload_helpers,
)
from .scoring import choose_lanes, choose_upload_lanes, helper_probe_to_lane, helper_score
from .utils import (
    atomic_write_json,
    encode_header_values,
    hash_file_range,
    helper_label,
    parse_headers,
    parse_size,
    safe_filename,
    utc_now,
)

__all__ = [
    "DEFAULT_PROBE_BYTES",
    "DIRECT_BYPASS_FACTOR",
    "DirectProbe",
    "DownloadError",
    "FETCH_TIMEOUT",
    "HelperProbe",
    "KIB",
    "Lane",
    "MANIFEST_VERSION",
    "MAX_AUTO_CHUNK",
    "MAX_UPLOAD_PROBE_BYTES",
    "MIB",
    "MIN_AUTO_CHUNK",
    "RangeChunk",
    "SLOW_HELPER_KEEP_FACTOR",
    "SMALL_FILE_THRESHOLD",
    "STREAM_CHUNK_SIZE",
    "SourceInfo",
    "TARGET_CHUNKS_PER_HELPER",
    "UploadError",
    "atomic_write_json",
    "build_chunks",
    "choose_chunk_size",
    "choose_lanes",
    "choose_upload_lanes",
    "chunks_from_manifest",
    "download",
    "download_direct_whole",
    "download_receipt_path",
    "encode_header_values",
    "fetch_range_once",
    "hash_file_range",
    "helper_label",
    "helper_probe_to_lane",
    "helper_score",
    "iter_file_range",
    "main",
    "make_manifest",
    "make_upload_manifest",
    "manifest_is_compatible",
    "manifest_path_for",
    "mark_chunk_done",
    "mark_upload_chunk_done",
    "parse_headers",
    "parse_size",
    "part_path_for",
    "planner_enabled_from_env",
    "prepare_resume_state",
    "prepare_upload_resume_state",
    "probe_direct",
    "probe_direct_upload_target",
    "probe_helper",
    "probe_upload_helper",
    "probe_upload_target",
    "resolve_source",
    "run_chunk_queue",
    "run_upload_queue",
    "safe_filename",
    "select_helpers",
    "select_upload_helpers",
    "upload_chunk_once",
    "upload_cli_main",
    "upload_file",
    "upload_manifest_is_compatible",
    "upload_manifest_path_for",
    "upload_receipt_path",
    "upload_single_put",
    "utc_now",
    "verify_receipt",
    "write_download_receipt",
    "write_upload_receipt",
]


if __name__ == "__main__":
    main()
