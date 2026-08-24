"""Enterprise-style usage metering: append-only JSONL for external billing systems.

Set ``SLIPSTREAM_BILLING_LOG`` to a file path; each completed transfer appends
one JSON line. Optional ``SLIPSTREAM_TENANT_ID`` / ``SLIPSTREAM_ORG_ID`` tag rows.

The coordinator can aggregate the same schema via ``POST /billing/events`` when
``SLIPSTREAM_BILLING_LOG`` is configured server-side.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from .utils import open_private_text, redact_url

log = logging.getLogger("slipstream.billing")


def billing_log_path() -> Path | None:
    raw = os.environ.get("SLIPSTREAM_BILLING_LOG", "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def record_billing_event(
    *,
    direction: str,
    bytes_total: int,
    resource_url: str = "",
    url_sha256: str | None = None,
    transfer_id: str | None = None,
    tenant_id: str | None = None,
    org_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Append one billing record if ``SLIPSTREAM_BILLING_LOG`` is set."""
    p = billing_log_path()
    if p is None:
        return
    if url_sha256 is None:
        if not resource_url:
            log.warning("billing: skip record (no resource_url or url_sha256)")
            return
        # Normalize away embedded credentials and signed query parameters so
        # metering groups the resource without retaining a credential-derived
        # fingerprint.
        digest = hashlib.sha256(redact_url(resource_url).encode()).hexdigest()
    else:
        digest = url_sha256
    tenant = tenant_id if tenant_id is not None else os.environ.get("SLIPSTREAM_TENANT_ID", "").strip() or None
    org = org_id if org_id is not None else os.environ.get("SLIPSTREAM_ORG_ID", "").strip() or None
    row: dict[str, Any] = {
        "ts": time.time(),
        "direction": direction,
        "bytes": int(bytes_total),
        "url_sha256": digest,
        "transfer_id": transfer_id,
        "tenant_id": tenant,
        "org_id": org,
    }
    if extra:
        row["extra"] = extra
    try:
        line = json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n"
        with open_private_text(p, "a") as f:
            f.write(line)
    except OSError as e:
        log.warning("could not append billing log %s: %s", p, e)
