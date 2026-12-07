"""manifestの入力検査の拒否文が、直し方に要る値を示すことを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_input
from agent_toolkit._testing.lane_integration_support import _selection_with

_LANE_WIS = ["20261204-000000-001.md", "20261204-000000-002.md", "20261204-000000-003.md"]


def _check(tmp_path: pathlib.Path, manifest: dict[str, Any], record: dict[str, Any]) -> str:
    path = tmp_path / "integration.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    args = argparse.Namespace(manifest=path, restart_review=False, target_branch="main", no_merge=False)
    with pytest.raises(ValueError) as rejected:
        lane_integration_input.integration_input(args, record, reviewed="0" * 40, target=tmp_path)
    return str(rejected.value)


def _record(tmp_path: pathlib.Path) -> dict[str, Any]:
    selected = tmp_path / "selection.yaml"
    _selection_with(selected, _LANE_WIS, integrated=False)
    return {"selection_file": str(selected), "lane": "lane-01"}


def test_wi_set_mismatch_names_missing_and_extra_wis_with_selection_source(tmp_path: pathlib.Path) -> None:
    record = _record(tmp_path)
    manifest = {"plans": [], "wis": [{"name": _LANE_WIS[0], "commands": []}, {"name": "other.md", "commands": []}]}

    message = _check(tmp_path, manifest, record)

    assert "manifestのWI集合が選定の今回のレーン集合と一致しない" in message
    assert f"選定原本{record['selection_file']}のレーンlane-01" in message
    assert f"足りないWI: {_LANE_WIS[1]}, {_LANE_WIS[2]}" in message
    assert "commands: []でwisへ並べ" in message and "processed_wis" in message
    assert "余分なWI: other.md" in message


def test_wi_set_mismatch_reports_fallback_to_owner_record_selection(tmp_path: pathlib.Path) -> None:
    record = _record(tmp_path)
    record["selection"] = {"lane_wis": _LANE_WIS[:2], "processed_wis": [], "integrated": False}
    pathlib.Path(record["selection_file"]).unlink()
    manifest = {"plans": [], "wis": [{"name": _LANE_WIS[0], "commands": []}]}

    message = _check(tmp_path, manifest, record)

    assert "読めないため所有登録の割当の記録" in message
    assert f"足りないWI: {_LANE_WIS[1]}。" in message and "余分なWI" not in message
