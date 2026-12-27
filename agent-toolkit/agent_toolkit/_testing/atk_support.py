from __future__ import annotations

import datetime
import os
import pathlib
import subprocess
import time
import types
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config as _config
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import alerts as _wi_alerts
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.mutations import transition_cli as _transition_cli
from agent_toolkit._common import codex_models
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing import wi_bodies as _wi_bodies
from agent_toolkit._testing.git_fakes import _FIXED_HEAD_COMMIT

_GitCall = dict[str, Any]

_ATK_PATH = pathlib.Path(atk.__file__).resolve()

_PROJECT_ROOT = _ATK_PATH.parents[1]


def _install_myrepo_git_fake(monkeypatch: pytest.MonkeyPatch, myrepo: pathlib.Path) -> list[_GitCall]:
    git_calls: list[_GitCall] = []

    def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
        git_calls.append({"cmd": list(cmd), "kwargs": dict(kwargs)})
        if cmd == ["git", "-C", str(myrepo), "rev-parse", "--is-inside-work-tree"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="true\n", stderr="")
        if cmd == ["git", "-C", str(myrepo), "remote", "get-url", "origin"]:
            url = "https://github.com/example/myrepo.git\n"
            stdout: Any = url if kwargs.get("text") else url.encode()
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=stdout, stderr="" if kwargs.get("text") else b"")
        if cmd == ["git", "-C", str(myrepo), "rev-parse", "--verify", "HEAD^{commit}"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=f"{_FIXED_HEAD_COMMIT}\n", stderr="")
        empty: Any = "" if kwargs.get("text") else b""
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return git_calls


_FIXED_DT = datetime.datetime(2024, 1, 15, 10, 30, 0)

_FIXED_TIMESTAMP = _FIXED_DT.strftime("%Y%m%d-%H%M%S")

_FIXED_ISO = _FIXED_DT.isoformat()


def _body_file_args(tmp_path: pathlib.Path, *messages: str) -> list[str]:
    args: list[str] = []
    for index, message in enumerate(messages):
        path = tmp_path / f"body-{index}.md"
        path.write_text(message, encoding="utf-8")
        args.extend(("--body-file", str(path)))
    return args


@pytest.fixture(autouse=True)
def _isolate_agent_and_managed_temp_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _child_config_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _config._MUTABLE_KEY_DEFAULTS:  # noqa: SLF001
        value = _config.mutable_setting_default(key)
        if key.endswith("_model"):
            candidates = _config.parse_stage_model_candidates(value)
            value = ",".join(
                f"{engine}:{'gpt-6-sol' if engine == 'codex' and model in codex_models.FAMILIES else model}"
                f"{'@' if engine == 'opencode' else '/'}{effort}"
                for engine, model, effort in candidates
            )
        env[f"AGENT_TOOLKIT_CONFIG_{key.upper()}"] = value
    return env


SHARED_REFS = "refs/heads/main\torigin\trefs/heads/main\trefs/remotes/origin/main\nrefs/remotes/origin/main\t\t\t\n"


def _make_subprocess_fake(
    calls: list[_GitCall],
    *,
    has_upstream: bool = True,
) -> Callable[..., subprocess.CompletedProcess[Any]]:

    def fake(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
        del args
        calls.append({"cmd": list(cmd), "kwargs": dict(kwargs)})
        empty: Any = "" if kwargs.get("text") else b""
        if cmd[-4:] == ["rev-list", "--left-right", "--count", "HEAD...@{u}"]:
            counts = "0\t0\n" if kwargs.get("text") else b"0\t0\n"
            return subprocess.CompletedProcess(
                cmd, 0 if has_upstream else 128, stdout=counts if has_upstream else empty, stderr=empty
            )
        if has_upstream and ("for-each-ref" in cmd or "symbolic-ref" in cmd):
            answer = SHARED_REFS if "for-each-ref" in cmd else "refs/heads/main\n"
            listed: Any = answer if kwargs.get("text") else answer.encode()
            return subprocess.CompletedProcess(cmd, 0, stdout=listed, stderr=empty)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

    return fake


def _setup_notes(tmp_path: pathlib.Path, *, legacy_layout: bool = False) -> pathlib.Path:
    notes = tmp_path / "private-notes"
    notes.mkdir()
    if legacy_layout:
        (notes / "inbox").mkdir()
        (notes / "hold").mkdir()
    return notes


def _mark_fetched(notes: pathlib.Path, *, seconds_ago: float = 0) -> None:
    fetch_head = _wi_sync.sync_path(notes).with_suffix(".received")
    fetch_head.parent.mkdir(parents=True, exist_ok=True)
    fetch_head.touch()
    fetched = time.time() - seconds_ago
    os.utime(fetch_head, (fetched, fetched))


def _write_awi_file(
    notes: pathlib.Path,
    filename: str,
    target_repo: str = "github.com/example/foo",
    body: str = "テスト本文",
    source: str | None = None,
    legacy_layout: bool = False,
) -> pathlib.Path:
    path = wi_entry_files.entry_path(notes, filename, legacy_layout=legacy_layout)
    source_line = f"source: {source}\n" if source is not None else ""
    state_line = "" if legacy_layout else "state: inbox\n"
    path.write_text(
        f"---\n{state_line}target_repo: {target_repo}\ntype: awi\n{source_line}---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def _setup_notes_with_pending_commit(tmp_path: pathlib.Path, *, pending: bool = True) -> pathlib.Path:
    origin = tmp_path / "origin.git"
    git_repository.init_bare_repository(origin)
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(
        notes,
        initial_branch="main",
        origin=str(origin),
        files={".gitignore": "plans/.agent-toolkit-plan-create.lock\n"},
        commit_message="base",
    )
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    if not pending:
        return notes
    (notes / "pending.txt").write_text("pending\n", encoding="utf-8")
    git_repository.commit_all(notes, "pending")
    return notes


_SYNC_MUTATION_ENTRIES = ("wi start-processing",)

_NON_SAVING_ENTRIES = (
    "add --dry-run",
    "edit --dry-run",
    "edit --append --dry-run",
    "edit without diff",
    "answer without target",
    "check-alerts",
)

_EDIT_TARGET = "20260714-000001-001.md"


_EDIT_TARGET_REPO = "github.com/example/foo"

_DRY_RUN_SUCCESS = "成功: 投入前の検証が成立した（--dry-runのため保存していない）"


def _prepare_sync_mutation(entry: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    if entry == "wi start-processing":

        def commit_in_lock(_args: Any, notes: pathlib.Path, *_rest: Any) -> None:
            with _wi_sync.repo_lock(notes):
                (notes / "started.txt").write_text("started\n", encoding="utf-8")
                _wi_sync.commit_and_push(notes, "chore: start", ["started.txt"])

        monkeypatch.setattr(_transition_cli, "cmd_start_processing", commit_in_lock)
        return ["wi", "start-processing", "awi.md"]
    raise ValueError(entry)


def _prepare_non_saving_operation(
    entry: str, notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    body = tmp_path / "body.md"
    if entry == "add --dry-run":
        monkeypatch.setattr(_add, "resolve_add_target", lambda _value: ("github.com/example/repo", None))
        body.write_text("本文\n", encoding="utf-8")
        return ["wi", "add", "--dry-run", "--target-repo", "github.com/example/repo", "--body-file", str(body)]
    if entry == "edit --dry-run":
        body.write_text(f"{_wi_bodies.AGENT_AWI_BODY}\n追記\n", encoding="utf-8")
        return ["wi", "edit", _EDIT_TARGET, "--dry-run", "--target-repo", _EDIT_TARGET_REPO, "--body-file", str(body)]
    if entry == "edit --append --dry-run":
        body.write_text("## 補足\n\n追記\n", encoding="utf-8")
        return [
            "wi",
            "edit",
            _EDIT_TARGET,
            "--append",
            "--dry-run",
            "--target-repo",
            _EDIT_TARGET_REPO,
            "--body-file",
            str(body),
        ]
    if entry == "edit without diff":
        body.write_text(f"{_wi_bodies.AGENT_AWI_BODY}\n", encoding="utf-8")
        return ["wi", "edit", _EDIT_TARGET, "--target-repo", _EDIT_TARGET_REPO, "--body-file", str(body)]
    if entry == "answer without target":
        monkeypatch.setenv("EDITOR", "true")
        return ["wi", "answer"]
    del notes
    monkeypatch.setattr(
        _wi_alerts, "check_and_submit_alerts", lambda *_args, **_kwargs: types.SimpleNamespace(submitted=0, failures=())
    )
    return ["wi", "check-alerts"]


_CONCURRENT_PUSH_SCRIPT = """
import pathlib
import subprocess
import sys
import time

from agent_toolkit._atk import git_sync

notes = pathlib.Path(sys.argv[1])
ready = pathlib.Path(sys.argv[2])
release = pathlib.Path(sys.argv[3])
with git_sync.repo_lock(notes):
    (notes / "concurrent.txt").write_text("concurrent\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(notes), "add", "concurrent.txt"], check=True)
    subprocess.run(["git", "-C", str(notes), "commit", "-q", "-m", "concurrent"], check=True)
    ready.write_text("committed", encoding="utf-8")
    deadline = time.monotonic() + 30
    while not release.exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    subprocess.run(["git", "-C", str(notes), "push", "-q"], check=True)
"""


def _assert_review_table_recovery_error(error: str) -> None:
    error_lines = error.splitlines()
    assert error_lines[0].startswith("失敗: ")
    next_action = error_lines[1]
    assert next_action.startswith("次の操作: ")
    assert "期待列数は7" in next_action
    assert "trackの位置はroundの直後" in next_action
    assert "levelの位置はissueの直後" in next_action
    assert "plan-review, exec-review, plan-conformance, independent" in next_action
    assert "implementation-reviewはexec-reviewとして読み取る" in next_action


def _write_uwi_file(
    notes: pathlib.Path,
    filename: str,
    target_repo: str = "github.com/example/foo",
    question: str = "テスト質問",
    answer: str = "",
    source: str | None = None,
    legacy_layout: bool = False,
) -> pathlib.Path:
    path = wi_entry_files.entry_path(notes, filename, legacy_layout=legacy_layout)
    source_line = f"source: {source}\n" if source is not None else ""
    state_line = "" if legacy_layout else "state: inbox\n"
    path.write_text(
        f"---\n{state_line}created: {_FIXED_ISO}\ntarget_repo: {target_repo}\ntype: uwi\n"
        f"question_type: free-form\n{source_line}---\n\n"
        f"## 質問\n\n{question}\n\n## 回答\n\n{answer}",
        encoding="utf-8",
    )
    return path
