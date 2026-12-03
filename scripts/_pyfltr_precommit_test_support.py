import datetime
import json
import pathlib
import subprocess
from typing import Any

import pyfltr_precommit_verification
import pytest
from agent_toolkit._testing.git_repository import commit_all, init_repository
from verification_targets import uncovered_tests

_VERSION = "3.30.1"

_RUN_STARTED_AT = "2000-01-01T00:00:00+00:00"


def _repository(tmp_path: pathlib.Path) -> pathlib.Path:
    repository = init_repository(tmp_path / "repo")
    (repository / "src").mkdir()
    (repository / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    commit_all(repository, "init")
    return repository


def _iso(offset_seconds: float) -> str:
    return (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=offset_seconds)).isoformat()


def _structured_input(**overrides: Any) -> dict[str, Any]:
    return {
        "mode": "run",
        "targets": [],
        "commands": None,
        "enable": None,
        "disable": None,
        "always_targets": True,
        "changed_since": False,
        "only_failed": False,
        "from_run": False,
        "additional_options_known": True,
        "non_pytest_tool_options_supplied": False,
        "no_fix": True,
        "pytest_options": {"known": True, "basetemp": None, "workers": None, "maxfail": None},
        **overrides,
    }


def _install_pyfltr(
    monkeypatch: pytest.MonkeyPatch,
    repository: pathlib.Path,
    *,
    pytest_started_at: str,
    argv: list[str] | None = None,
    cwd: pathlib.Path | str | None = None,
    version: str = _VERSION,
    pytest_status: str = "succeeded",
    launch_boundary_at: str | None = None,
    other_status: dict[str, str] | None = None,
    effective: dict[str, list[str]] | None = None,
    run_started_at: str = _RUN_STARTED_AT,
    pytest_options: list[str] | None = None,
    exit_code: int = 0,
) -> list[list[str]]:
    calls: list[list[str]] = []
    pytest_command = {
        "command": "pytest",
        "status": pytest_status,
        "started_at": pytest_started_at,
        "finished_at": _iso(120),
    }
    if launch_boundary_at is not None:
        pytest_command["launch_boundary_at"] = launch_boundary_at
    arguments = argv if argv is not None else ["run", "--no-fix", "src/a.py"]
    other = other_status or {}
    run = {
        "run_id": "01RUN",
        "started_at": run_started_at,
        "finished_at": _iso(120),
        "exit_code": exit_code,
        "commands": ["ruff-check", "pytest", *other],
    }
    command_rows = [
        {"command": "ruff-check", "status": "succeeded"},
        pytest_command,
        *({"command": command, "status": status, "started_at": pytest_started_at} for command, status in other.items()),
    ]
    shown = {
        "run_id": "01RUN",
        "meta": {
            "cwd": str(repository if cwd is None else cwd),
            "version": version,
            "argv": arguments,
            "started_at": run_started_at,
            "status": "completed",
            "exit_code": exit_code,
        },
        "commands": command_rows,
    }

    def _fake(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(cmd[1:])
        if cmd[1] == "--version":
            return subprocess.CompletedProcess(cmd, 0, f"pyfltr {_VERSION}\n", "")
        if cmd[1] == "list-runs":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"runs": [run]}), "")
        if cmd[-1].startswith("--commands="):
            requested = cmd[-1].removeprefix("--commands=").split(",")
            planned = [
                arg for arg in arguments[1:] if not arg.startswith("-") and (arg.endswith(".py") or (repository / arg).is_dir())
            ]
            files = sorted(
                path.relative_to(repository).as_posix()
                for path in repository.rglob("*.py")
                if not uncovered_tests(repository, [path.relative_to(repository).as_posix()], planned)
            )
            detail = []
            for row in command_rows:
                tool = row["command"]
                if tool not in requested:
                    continue
                reached = (effective or {}).get(tool, [p for p in files if tool != "pytest" or p.endswith("_test.py")])
                options = (pytest_options or []) if tool == "pytest" else []
                detail.append(
                    {
                        "command": {
                            **row,
                            "files": len(reached),
                            "commandline": ["uv", "run", "--frozen", tool, *options, *reached],
                        },
                        "diagnostics": [],
                    }
                )
            payload = (detail[0] if detail else {}) if len(requested) == 1 else {"commands": detail}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(shown), "")

    monkeypatch.setattr(pyfltr_precommit_verification, "run_subprocess", _fake)
    return calls
