"""Coordinator helpers.json cache behavior."""

from __future__ import annotations

import json
from unittest import mock

import pytest
from fastapi import HTTPException

import slipstream.coordinator as coord_module


def test_load_helpers_bad_json_raises_and_clears_stale_cache(tmp_path) -> None:
    f = tmp_path / "helpers.json"
    f.write_text(json.dumps(["https://ok.example/h"]))

    with mock.patch.object(coord_module, "HELPERS_FILE", f):
        coord_module._invalidate_helpers_cache()
        assert coord_module.load_helpers() == ["https://ok.example/h"]

        f.write_text("{")
        with pytest.raises(HTTPException):
            coord_module.load_helpers()
        assert coord_module._HELPERS_CACHE[0] is None

        f.write_text(json.dumps(["https://fixed.example/h"]))
        assert coord_module.load_helpers() == ["https://fixed.example/h"]
