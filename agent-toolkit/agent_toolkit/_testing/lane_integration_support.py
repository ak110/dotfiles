from __future__ import annotations

import json
import pathlib
import shlex
import subprocess
import sys
import time
from typing import Any, Literal

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane, lane_integration_steps, run_command
from agent_toolkit._common import session_registry, task_documents
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_support import _create, _invoke


def _finalize_lane_for_cleanup(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    feature_name: str,
    feature_text: str,
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path, str]:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / feature_name).write_text(feature_text, encoding="utf-8")
    head = git_repository.commit_all(worktree, feature_text)
    code, integrated, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 0 and integrated["phase"] == "finalized", stderr
    return repo, record, worktree, head


def _integration_args(record: dict[str, Any], repo: pathlib.Path, head: str, *options: str) -> tuple[str, ...]:
    """先端のレビューを終えたと示して、作業ツリーの外から渡す引数。  pyfltr: allow-comment"""
    return ("submit", "--lane", record["lane"], "--reviewed-head", head, *options)


def _verify_with(argv: list[str]) -> tuple[str, str]:
    return "--run-verification", shlex.join(argv)


def _integration_setup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, repo: pathlib.Path, *, state: str = "adopted"
) -> None:
    """既定では終わった作業項目を置き、採否の操作を伴わないGitの統合だけを試す。  pyfltr: allow-comment"""
    # WIの所属と統合先の識別子を揃え、模擬remoteへの外部fetchは行わない。
    git_repository.run_git(repo, "remote", "add", "origin", "https://github.com/test/repo.git")
    git_repository.run_git(repo, "config", "remote.origin.skipFetchAll", "true")
    notes = tmp_path / "notes"
    wi_entry_files.entry_path(notes, "20261023-000000-001.md", state=state).write_text(
        f"---\ntype: awi\nstate: {state}\nsource: test\ntarget_repo: github.com/test/repo\n---\n\n# 観測\n\n"
        "## 反映内容と反映先\n\n観測を保存する。\n\n## 完成条件\n\n観測を完了する。\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))


def _skip_adoption(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """採否の操作を実行せず、渡したargvを記録する。  pyfltr: allow-comment"""
    run = lane_integration_steps.integration_command
    finalized: list[list[str]] = []

    def finalization(*args: Any, **kwargs: Any) -> None:
        if args[2].startswith("wis:"):
            finalized.append(args[3])
            return
        run(*args, **kwargs)

    monkeypatch.setattr(lane_integration_steps, "integration_command", finalization)
    return finalized


def prepare_lane_verification(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verification_argv: list[str],
) -> list[str]:
    """共有実行枠の競合試験へ、公開createで準備した`atk lane submit`のargvを渡す。  pyfltr: allow-comment"""
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    head = git_repository.git_output(pathlib.Path(record["worktree"]), "rev-parse", "HEAD")
    return [
        sys.executable,
        str(pathlib.Path(atk.__file__).resolve()),
        "lane",
        *_integration_args(record, repo, head, *_verify_with(verification_argv)),
    ]


def _merged_integration(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    failed: bool = False,
) -> tuple[pathlib.Path, dict[str, Any], dict[str, Any]]:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("成果", encoding="utf-8")
    reviewed = git_repository.commit_all(worktree, "成果")
    (repo / "upstream").write_text("先行統合", encoding="utf-8")
    git_repository.commit_all(repo, "先行統合")
    verification = [sys.executable, "-c", "raise SystemExit(3)" if failed else "pass"]
    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed, *_verify_with(verification)))
    assert code == (2 if failed else 0), stderr
    if failed:
        assert "verification-0" in stderr
    state = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]
    return repo, record, state


def _timed_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, rebased: bool
) -> tuple[pathlib.Path, dict[str, Any], str, list[str]]:
    # 実Gitの準備の余裕は保ち、対象argvだけ準備通知後に短い期限を開始する。
    repo, record = _create(tmp_path, monkeypatch, capsys, "--timeout", "5")
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果")
    if rebased:
        (repo / "upstream").write_text("先行統合", encoding="utf-8")
        git_repository.commit_all(repo, "先行統合")
    ready, release = tmp_path / "ready", tmp_path / "release"
    script = (
        "import pathlib,sys,time; ready,release=map(pathlib.Path,sys.argv[1:]); ready.touch(); "
        "deadline=time.monotonic()+30; "
        "exec('while not release.exists():\\n assert time.monotonic()<deadline\\n time.sleep(0.01)')"
    )
    argv = [sys.executable, "-c", script, str(ready), str(release)]
    execute = run_command.execute

    class ReadyPopen(subprocess.Popen):
        def wait(self, timeout=None):
            if self.args == argv and not ready.exists():
                deadline = time.monotonic() + 30
                while not ready.exists():
                    assert self.poll() is None and time.monotonic() < deadline
                    time.sleep(0.01)
            if self.args == argv and timeout is None:
                release.touch()
            return super().wait(timeout=timeout)

    def timed_execute(command, cwd, timeout, **kwargs):
        if command == argv and timeout is not None:
            assert timeout == 5
            timeout = 0.05
        return execute(command, cwd, timeout, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", ReadyPopen)
    monkeypatch.setattr(run_command, "execute", timed_execute)
    return repo, record, head, argv


_PLUGIN_ROOT = pathlib.Path(lane.__file__).resolve().parents[2]


def _role_document(role: str) -> pathlib.Path:
    """役割名に対応する配布物の`<役割名>.subagent.md`を、役割文書の置き場所から返す。"""
    return task_documents.require_role_document(_PLUGIN_ROOT, role)


def _caller(monkeypatch: pytest.MonkeyPatch, *, claude: str | None = None, codex: str | None = None) -> None:

    for name, value in (("CLAUDE_CODE_SESSION_ID", claude), ("CODEX_THREAD_ID", codex)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def _running(
    session_id: str,
    cwd: pathlib.Path,
    *,
    role: str | None = None,
    prompt: str = "自由本文の依頼",
    kind: Literal["delegate", "explore", "shell", "write"] = "delegate",
    launcher: str | None = None,
    terminal: bool = False,
) -> None:
    if role is not None:
        prompt = task_documents.task_prompt_header(_role_document(role)) + "\n本文"
    session_registry.publish(
        session_id,
        state=session_registry.PublicationState.RESULT_COMPLETED
        if terminal
        else session_registry.PublicationState.PENDING_RUNNING,
        cwd=str(cwd),
        launch_kind=kind,
        launch_info=session_registry.LaunchInfo(label=f"{session_id}-label", prompt=prompt),
        launcher_session_id=launcher,
    )
