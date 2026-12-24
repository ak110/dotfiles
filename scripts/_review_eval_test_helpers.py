from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import psutil
import pytest
from agent_toolkit import atk
from agent_toolkit._atk import worktree_usage
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._testing import isolation

_OWNED_PIDS = "REVIEW_EVAL_TEST_OWNED_PIDS"


def _owned_pids(*own: int) -> set[int]:
    return {*own, *(int(pid) for pid in os.environ.get(_OWNED_PIDS, "").split(",") if pid)}


class _OwnedProcesses:
    def __getattr__(self, name: str) -> object:
        return getattr(psutil, name)

    def process_iter(self, *args, **kwargs):
        owned = _owned_pids(os.getpid())
        return (process for process in isolation.unrestricted_process_iter(*args, **kwargs) if process.pid in owned)


# 共用ホストの別作業に合否を左右されないよう、観測だけを試験が起動したプロセスに限る。  # pyfltr: allow-comment
_OWNED_CLEANUP = f"""\
import os
import runpy
import sys

import psutil
from agent_toolkit._atk import worktree_usage

every = psutil.process_iter
listed = os.environ.get({_OWNED_PIDS!r}, "")
owned = {{os.getpid(), os.getppid(), *(int(pid) for pid in listed.split(",") if pid)}}


class OwnedProcesses:
    def __getattr__(self, name):
        return getattr(psutil, name)

    def process_iter(self, *args, **kwargs):
        return (process for process in every(*args, **kwargs) if process.pid in owned)


worktree_usage.psutil = OwnedProcesses()
script = sys.argv[1]
sys.argv[:] = sys.argv[1:]
runpy.run_path(script, run_name="__main__")
"""


@pytest.fixture(autouse=True)
def _trial_root(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))
    monkeypatch.delenv(_OWNED_PIDS, raising=False)
    monkeypatch.setattr(worktree_usage, "psutil", _OwnedProcesses())


def _cleanup_argv(prepared: dict) -> list[str]:
    argv = prepared["cleanup"]
    assert argv[0] == "atk"
    return [sys.executable, "-c", _OWNED_CLEANUP, str(pathlib.Path(atk.__file__).resolve()), *argv[1:]]


def _results(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    return [json.loads(line) for line in split_lines(capsys.readouterr().out)]


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def _case_repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "old")
    old = _git(repo, "rev-parse", "HEAD")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "new")
    new = _git(repo, "rev-parse", "HEAD")
    return repo, base, old, new
