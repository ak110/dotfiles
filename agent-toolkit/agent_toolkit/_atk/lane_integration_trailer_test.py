from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._atk import lane_integration_input
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _invoke


@pytest.mark.parametrize(
    ("action", "no_merge_row", "trailer", "allowed"),
    [
        ("adopt", False, False, False),
        ("adopt", False, True, True),
        ("adopt", True, False, True),
        ("reject", False, False, True),
    ],
)
def test_integrate_checks_wi_trailer_before_moving_target(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    no_merge_row: bool,
    trailer: bool,
    allowed: bool,
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    wi = "20261023-000000-001.md"
    manifest = _write_empty_finalization_manifest(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["wis"][0] = {"name": wi, "commands": [["atk", "wi", action, wi]], "no_merge": no_merge_row}
    manifest.write_text(json.dumps(data), encoding="utf-8")
    if not no_merge_row and action == "adopt":
        (worktree / "feature").write_text("実装\n", encoding="utf-8")
        head = git_repository.commit_all(worktree, f"実装\n\nWI: {wi}" if trailer else "対応付けの無い実装")
    else:
        head = base
    run = lane_integration_input.integration_command

    def finalization(*args, **kwargs):
        if args[2].startswith("wis:"):
            return
        run(*args, **kwargs)

    monkeypatch.setattr(lane_integration_input, "integration_command", finalization)

    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))

    if allowed:
        assert rc == 0 and result["phase"] == "finalized", stderr
    else:
        assert rc == 2 and wi in stderr and "--reviewed-head" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == (head if allowed else base)
