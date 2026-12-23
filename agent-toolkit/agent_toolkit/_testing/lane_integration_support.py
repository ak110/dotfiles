from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import time
from typing import Any, Literal

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane, run_command
from agent_toolkit._common import session_registry, task_documents
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_support import _create, _invoke


def _cleanup_integration_manifest(tmp_path: pathlib.Path, *, handoff_text: str) -> pathlib.Path:
    handoff = tmp_path / "handoff.md"
    handoff.write_text(handoff_text, encoding="utf-8")
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [{"name": "20261023-000000-001.md", "commands": []}],
                "verification": [],
            }
        ),
        encoding="utf-8",
    )
    return manifest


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
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済み")
    code, integrated, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert code == 0 and integrated["phase"] == "finalized", stderr
    return repo, record, worktree, head


def _integration_args(record: dict[str, Any], repo: pathlib.Path, manifest: pathlib.Path, head: str) -> tuple[str, ...]:
    return (
        "integrate",
        "--record",
        record["record_path"],
        "--reviewed-head",
        head,
        "--target-worktree",
        str(repo),
        "--target-branch",
        "main",
        "--manifest",
        str(manifest),
    )


def _integration_setup(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, repo: pathlib.Path) -> None:
    # WIの所属と統合先の識別子を揃え、模擬remoteへの外部fetchは行わない。
    git_repository.run_git(repo, "remote", "add", "origin", "https://github.com/test/repo.git")
    git_repository.run_git(repo, "config", "remote.origin.skipFetchAll", "true")
    notes = tmp_path / "notes"
    wi_entry_files.entry_path(notes, "20261023-000000-001.md", state="processing").write_text(
        "---\ntype: awi\nstate: processing\nsource: test\ntarget_repo: github.com/test/repo\n---\n\n# 観測\n\n"
        "## 反映内容と反映先\n\n観測を保存する。\n\n## 完成条件\n\n観測を完了する。\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))


def prepare_lane_verification(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verification_argv: list[str],
) -> list[str]:
    """共有実行枠の競合試験へ、公開createで準備したlane integrateのargvを渡す。"""
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    head = git_repository.git_output(pathlib.Path(record["worktree"]), "rev-parse", "HEAD")
    handoff = tmp_path / "handoff.md"
    handoff.write_text("共有実行枠の観測", encoding="utf-8")
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [{"name": "20261023-000000-001.md", "commands": []}],
                "verification": [verification_argv],
            }
        ),
        encoding="utf-8",
    )
    return [
        sys.executable,
        str(pathlib.Path(atk.__file__).resolve()),
        "lane",
        *_integration_args(record, repo, manifest, head),
        "--run-verification",
    ]


def _write_empty_finalization_manifest(tmp_path: pathlib.Path) -> pathlib.Path:
    handoff = tmp_path / "handoff.md"
    handoff.touch()
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [{"name": "20261023-000000-001.md", "commands": []}],
                "verification": [[sys.executable, "-c", "pass"]],
            }
        ),
        encoding="utf-8",
    )
    return manifest


def _merged_integration(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    failed: bool = False,
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path, dict[str, Any], dict[str, Any]]:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("成果", encoding="utf-8")
    reviewed = git_repository.commit_all(worktree, "成果")
    (repo / "upstream").write_text("先行統合", encoding="utf-8")
    git_repository.commit_all(repo, "先行統合")
    handoff = tmp_path / "handoff.md"
    handoff.touch()
    manifest = tmp_path / "integration.json"
    value: dict[str, Any] = {
        "plans": [],
        "wis": [{"name": "20261023-000000-001.md", "commands": []}],
        "verification": [[sys.executable, "-c", "raise SystemExit(3)" if failed else "pass"]],
    }
    manifest.write_text(json.dumps(value), encoding="utf-8")
    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, reviewed), "--run-verification")
    assert code == (2 if failed else 0), stderr
    if failed:
        assert "verification-0" in stderr
    state = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]
    return repo, record, manifest, value, state


def _timed_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, rebased: bool
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path, str, list[str]]:
    # 実Gitの準備の余裕は保ち、対象argvだけ準備通知後に短い期限を開始する。
    repo, record = _create(tmp_path, monkeypatch, capsys, "--timeout", "5")
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果")
    if rebased:
        (repo / "upstream").write_text("先行統合", encoding="utf-8")
        git_repository.commit_all(repo, "先行統合")
    handoff = tmp_path / "handoff.md"
    handoff.touch()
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
    return repo, record, handoff, head, argv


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


def _finalization_manifest(tmp_path: pathlib.Path, **extra: Any) -> pathlib.Path:
    handoff = tmp_path / "handoff.md"
    handoff.write_text("検収済み採否", encoding="utf-8")
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps({"plans": [], "wis": [{"name": "20261023-000000-001.md", "commands": []}], **extra}),
        encoding="utf-8",
    )
    return manifest


def _write_args(output: pathlib.Path) -> list[str]:
    return [
        sys.executable,
        "-c",
        "import pathlib,sys;pathlib.Path(sys.argv[1]).write_text(' '.join(sys.argv[2:]),encoding='utf-8')",
        str(output),
        "{{integrated_head_short}}",
        "{{completed_at}}",
        "{{lane_seconds}}",
    ]
