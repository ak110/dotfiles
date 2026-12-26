from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import shutil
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


def _cleanup(prepared: dict) -> int:
    assert prepared["cleanup"][0] == "atk"
    output = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    try:
        with contextlib.redirect_stdout(output):
            atk.main(prepared["cleanup"][1:])
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else int(error.code is not None)
    return 0


def _results(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    return [json.loads(line) for line in split_lines(capsys.readouterr().out)]


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def _case_repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str, str, str]:
    template = tmp_path.parent / "review-eval-template"
    if not template.exists():
        _create_case_repository(template)
    repo = tmp_path / "repo"
    shutil.copytree(template, repo)
    base, old, new = _git(repo, "rev-list", "--reverse", "HEAD").splitlines()
    return repo, base, old, new


def _create_case_repository(repo: pathlib.Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-q")
    for message in ("base", "old", "new"):
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", message)
