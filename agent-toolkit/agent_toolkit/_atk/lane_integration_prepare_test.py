from __future__ import annotations

import json
import pathlib
import sys

import pytest

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_setup, _verify_with
from agent_toolkit._testing.lane_support import _create, _invoke

pytestmark = pytest.mark.usefixtures("own_process_tree")

_PREPARE = """
import pathlib, sys
log, worktree = map(pathlib.Path, sys.argv[1:])
wanted = worktree / "dependency"
with log.open("a") as out:
    out.write(f"prepare:{wanted.read_text() if wanted.exists() else 'none'} ")
raise SystemExit(log.with_name("broken").exists())
"""
_VERIFY = "import pathlib,sys; pathlib.Path(sys.argv[1]).open('a').write('verify ')"


@pytest.mark.parametrize("conflicts", [False, True], ids=["clean-merge", "conflict"])
def test_merged_dependencies_are_prepared_before_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], conflicts: bool
) -> None:
    log, broken = tmp_path / "log", tmp_path / "broken"
    commands = tmp_path / "commands.json"
    commands.write_text(json.dumps({"prepare": [sys.executable, "-c", _PREPARE, str(log), "{worktree}"]}), encoding="utf-8")
    repo, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / ("dependency" if conflicts else "feature")).write_text("old", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果\n\nWI: 20261023-000000-001.md")
    (repo / "dependency").write_text("new", encoding="utf-8")
    upstream = git_repository.commit_all(repo, "依存の変更")
    verification = _verify_with([sys.executable, "-c", _VERIFY, str(log)])
    log.unlink()

    broken.touch()
    if conflicts:
        code, _, stderr = _invoke(capsys, *_integration_args(record, repo, head, *verification))
        assert code == 2 and "競合した" in stderr and not log.exists(), stderr
        (worktree / "dependency").write_text("new", encoding="utf-8")
        head = git_repository.commit_all(worktree, "競合の解消")
    for attempts in (1, 2):
        code, _, stderr = _invoke(capsys, *_integration_args(record, repo, head, *verification))
        assert code == 2 and "準備コマンドが失敗した" in stderr and "次の操作: " in stderr, stderr
        assert log.read_text() == "prepare:new " * attempts, "準備の失敗の後に検証したか、再開で準備を飛ばした"
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == upstream
        head = git_repository.git_output(worktree, "rev-parse", "HEAD")

    broken.unlink()
    log.unlink()
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head, *verification))
    assert code == 0 and result["phase"] == "finalized", stderr
    assert log.read_text() == "prepare:new verify "

    log.unlink()
    (worktree / "next").write_text("次", encoding="utf-8")
    head = git_repository.commit_all(worktree, "追加成果\n\nWI: 20261023-000000-001.md")
    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, head, *verification))
    assert code == 0 and log.read_text() == "verify ", f"取り込みのない統合で準備した: {stderr}"


@pytest.mark.parametrize(
    ("stopped", "prepares"),
    [("conflict", True), ("failed-prepare", True), ("conflict", False)],
    ids=["conflict", "failed-prepare", "conflict-without-prepare"],
)
def test_verification_done_before_preparation_is_not_accepted(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stopped: str, prepares: bool
) -> None:
    log, broken = tmp_path / "log", tmp_path / "broken"
    argv = [sys.executable, "-c", _PREPARE, str(log), "{worktree}"]
    commands = tmp_path / "commands.json"
    commands.write_text(json.dumps({"prepare": argv} if prepares else {}), encoding="utf-8")
    repo, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / ("dependency" if stopped == "conflict" else "feature")).write_text("old", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果\n\nWI: 20261023-000000-001.md")
    (repo / "dependency").write_text("new", encoding="utf-8")
    upstream = git_repository.commit_all(repo, "依存の変更")
    broken.touch()
    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 2, stderr
    if stopped == "conflict":
        assert ("準備コマンドを実行してから検証する" in stderr) is prepares, stderr
        assert ("`--run-verification '<コマンド>'`を足して" in stderr) is prepares, stderr
        (worktree / "dependency").write_text("new", encoding="utf-8")
        git_repository.commit_all(worktree, "競合の解消")
    if prepares:
        _, result, _ = _invoke(capsys, "submit", "--lane", record["lane"], "--check-only")
        assert "--run-verification '<コマンド>'" in result["next_action"] and "--reviewed-head" not in result["next_action"]
    broken.unlink()
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    if prepares:
        assert code == 1 and result["merge_verification_required"] == head, stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == upstream
        code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 0 and result["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
