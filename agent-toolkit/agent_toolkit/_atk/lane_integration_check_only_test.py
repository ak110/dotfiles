from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_input
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _invoke

_WI = "20261023-000000-001.md"


def _prepare(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path, pathlib.Path]:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    return repo, record, pathlib.Path(record["worktree"]), _write_empty_finalization_manifest(tmp_path)


def _write_wis(manifest: pathlib.Path, rows: list[dict[str, Any]]) -> None:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["wis"] = rows
    manifest.write_text(json.dumps(data), encoding="utf-8")


def _commit(worktree: pathlib.Path, message: str) -> str:
    (worktree / "feature").write_text(message + "\n", encoding="utf-8")
    return git_repository.commit_all(worktree, message)


def _check(
    capsys: pytest.CaptureFixture[str], record: dict[str, Any], repo: pathlib.Path, manifest: pathlib.Path, head: str
) -> tuple[int, dict[str, Any], str]:
    return _invoke(capsys, *_integration_args(record, repo, manifest, head), "--check-only")


def _unchanged(repo: pathlib.Path, record: dict[str, Any], before: tuple[str, str]) -> None:
    saved = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(saved.get("integration"))) == before


@pytest.mark.parametrize(
    ("rows", "trailer", "expected"),
    [
        pytest.param([], True, "manifestのWI集合が選定の今回のレーン集合と一致しない", id="wi-set-mismatch"),
        pytest.param(
            [{"name": _WI, "commands": [["atk", "wi", "adopt", _WI]]}], False, "WI: trailerが無い", id="missing-trailer"
        ),
        pytest.param(
            [{"name": _WI, "commands": [["atk", "wi", "adopt", _WI, "--skip-push", "--expect-revision", "0" * 40]]}],
            True,
            f"wisの{_WI}の`atk wi adopt`: --expect-revisionは同期を省略せず",
            id="expect-revision-with-skip-push",
        ),
    ],
)
def test_check_only_rejects_like_integrate_without_changing_state(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rows: list[dict[str, Any]],
    trailer: bool,
    expected: str,
) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    _write_wis(manifest, rows)
    head = _commit(worktree, f"実装\n\nWI: {_WI}" if trailer else "対応付けの無い実装")
    before = (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(record.get("integration")))

    rc, _, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 2 and expected in stderr
    _unchanged(repo, record, before)
    rc, _, integrate_stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert rc == 2 and expected in integrate_stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == before[0]


def test_check_only_passes_and_integrate_accepts_same_input(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    _write_wis(manifest, [{"name": _WI, "commands": [["atk", "wi", "adopt", _WI, "--expect-revision", "0" * 40]]}])
    (worktree / "pyproject.toml").write_text(
        '[tool.agent-toolkit.lane-integration]\nverification = ["python", "check.py"]\n', encoding="utf-8"
    )
    head = _commit(worktree, f"実装\n\nWI: {_WI}")
    target = git_repository.git_output(repo, "rev-parse", "HEAD")
    before = (target, json.dumps(record.get("integration")))

    rc, result, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 0, stderr
    assert result["passed"] and result["adoptions"] == [_WI] and result["target_contained"]
    assert result["project_verification"] == [["python", "check.py", target]]
    _unchanged(repo, record, before)

    run = lane_integration_input.integration_command

    def finalization(*args: Any, **kwargs: Any) -> None:
        if args[2].startswith("wis:"):
            return
        run(*args, **kwargs)

    monkeypatch.setattr(lane_integration_input, "integration_command", finalization)
    monkeypatch.setattr(lane_integration_input, "project_verification", lambda *_: [])
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert rc == 0 and result["phase"] == "finalized", stderr


def test_check_only_reports_target_not_contained(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    head = _commit(worktree, f"実装\n\nWI: {_WI}")
    (repo / "other").write_text("統合先の前進\n", encoding="utf-8")
    git_repository.commit_all(repo, "統合先の前進")

    rc, result, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 0, stderr
    assert not result["target_contained"] and result["project_verification"] == []
