from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_checks
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _invoke

_VERIFICATION = ["checker", "--verification-manages-slot"]
# 差分にPythonファイルがある時だけ3つの検査を選び、渡された基点も返す。  pyfltr: allow-comment
_LISTER = (
    "import json, subprocess, sys; "
    "names = subprocess.check_output(['git', 'diff', '--name-only', sys.argv[1], 'HEAD'], text=True).split(); "
    "print(json.dumps(['arid', 'unused-definitions', 'pyright'] if 'feature.py' in names else ['typos']))"
)


def _policy(lister: object | None) -> str:
    text = f"[tool.agent-toolkit.lane-integration]\nverification = {json.dumps(_VERIFICATION)}\n"
    if lister is not None:
        text += f"[tool.agent-toolkit.lane-integration-checks]\nlist = {json.dumps(lister)}\n"
    return text


def _check_only(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lister: object | None,
    changed: str = "feature.py",
    options: tuple[str, ...] = (),
) -> tuple[dict[str, Any], str]:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "pyproject.toml").write_text(_policy(lister), encoding="utf-8")
    (worktree / changed).write_text("x = 1\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "実装")
    manifest = _write_empty_finalization_manifest(tmp_path)
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head), "--check-only", *options)
    assert rc == 0, stderr
    return result, git_repository.git_output(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("changed", "expected"), [("feature.py", ["arid", "unused-definitions", "pyright"]), ("feature.txt", ["typos"])]
)
def test_check_only_names_checks_selected_for_the_difference_without_running_them(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: str,
    expected: list[str],
) -> None:
    result, target = _check_only(tmp_path, monkeypatch, capsys, [sys.executable, "-c", _LISTER], changed)

    argv = [*_VERIFICATION, target]
    assert result["passed"] and result["project_verification"] == [argv]
    assert result["project_verification_checks"] == [{"argv": argv, "status": "未実行", "checks": expected, "reason": None}]
    assert "この合格はproject_verificationの検査の合格を含まない" in result["next_action"]


@pytest.mark.parametrize(
    ("lister", "reason"),
    [
        pytest.param(None, "一覧の取得が未設定", id="unset"),
        pytest.param("list-checks", "argv配列でない", id="invalid"),
        pytest.param([sys.executable, "-c", "raise SystemExit('差分を読めない')"], "終了1: 差分を読めない", id="failed"),
        pytest.param([sys.executable, "-c", "print('arid')"], "JSONの配列でない", id="not-json"),
        pytest.param(["/nonexistent/lister"], "一覧を取得できない", id="missing"),
        pytest.param([sys.executable, "-c", "import time; time.sleep(60)"], "一覧を取得できない", id="timeout"),
    ],
)
def test_unavailable_listing_keeps_check_only_result(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lister: object | None,
    reason: str,
) -> None:
    if lister is not None and "sleep" in str(lister):
        monkeypatch.setattr(lane_integration_checks, "TIMEOUT_SECONDS", 0.2)

    result, _ = _check_only(tmp_path, monkeypatch, capsys, lister)

    [listing] = result["project_verification_checks"]
    assert result["passed"] and listing["checks"] is None and reason in listing["reason"], listing


def test_omitted_listing_is_not_run(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "listed"
    lister = [sys.executable, "-c", f"import pathlib; pathlib.Path({str(marker)!r}).touch(); print('[]')"]

    result, target = _check_only(tmp_path, monkeypatch, capsys, lister, options=("--omit-check-names",))

    [listing] = result["project_verification_checks"]
    assert result["passed"] and listing["argv"] == [*_VERIFICATION, target]
    assert listing["checks"] is None and "--omit-check-names" in listing["reason"]
    assert not marker.exists()
