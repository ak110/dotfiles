"""`scripts/`配下のテストが共有する補助関数と定数。

pytestのprependモードではリポジトリ直下と`scripts/`がともに`sys.path`へ入り、同名のトップレベルモジュールは
先に読み込んだ方だけが`sys.modules`に残る。直下の`_test_helpers.py`と衝突しないよう、本ファイルは別の名前にする。
"""

import datetime
import json
import pathlib
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from agent_toolkit._testing.git_repository import commit_all, init_repository

REPO_ROOT = Path(__file__).resolve().parents[1]
TWO_LAYER_WAIT_HEADING = "## agents_serverの二層待機"


def markdown_section(text: str, heading: str) -> str:
    match = re.search(rf"^{re.escape(heading)}\n(?P<body>.*?)(?=^#{{1,3}} |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match is not None
    return match.group("body")


def _write(tmp_path: pathlib.Path, body: str, *, name: str = "doc.md") -> pathlib.Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


_DENSITY_BODY = (
    "---\n"
    "title: 例\n"
    "---\n"
    "<!-- 注記の1行目\n"
    "注記の2行目\n"
    "-->\n"
    "前置きの文である。対象は変更しない。条件は変えない。順序は変えない。\n"
    "- 結合する項目は変更し\n"
    "ない。\n"
    "値を読む。値は書かない。出力は削らない。\n"
    "当該の値を記録する。当該の行を読む。\n" + "観測した値を記録する。\n" * 13
)


_VERSION = "3.30.1"

_RUN_STARTED_AT = "2000-01-01T00:00:00+00:00"


def precommit_repository(tmp_path: pathlib.Path) -> pathlib.Path:
    repository = init_repository(tmp_path / "repo")
    (repository / "src").mkdir()
    (repository / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    commit_all(repository, "init")
    return repository


def precommit_iso(offset_seconds: float) -> str:
    return (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=offset_seconds)).isoformat()


def install_precommit_pyfltr(
    monkeypatch: pytest.MonkeyPatch,
    repository: pathlib.Path,
    *,
    pytest_started_at: str,
    argv: list[str] | None = None,
    cwd: pathlib.Path | str | None = None,
    version: str = _VERSION,
    pytest_status: str = "succeeded",
    list_returncode: int = 0,
    launch_boundary_at: str | None = None,
) -> list[list[str]]:
    calls: list[list[str]] = []
    pytest_command: dict[str, str] = {"command": "pytest", "status": pytest_status, "started_at": pytest_started_at}
    if launch_boundary_at is not None:
        pytest_command["launch_boundary_at"] = launch_boundary_at
    run = {
        "run_id": "01RUN",
        "started_at": _RUN_STARTED_AT,
        "finished_at": precommit_iso(120),
        "exit_code": 0,
        "commands": ["ruff-check", "pytest"],
    }
    shown = {
        "run_id": "01RUN",
        "meta": {
            "cwd": str(repository if cwd is None else cwd),
            "version": version,
            "argv": argv if argv is not None else ["run", "--no-fix", "src/a.py"],
            "started_at": _RUN_STARTED_AT,
        },
        "commands": [{"command": "ruff-check", "status": "succeeded"}, pytest_command],
    }

    def _fake(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(cmd[1:])
        if cmd[1] == "--version":
            return subprocess.CompletedProcess(cmd, 0, f"pyfltr {_VERSION}\n", "")
        if cmd[1] == "list-runs":
            return subprocess.CompletedProcess(
                cmd, list_returncode, json.dumps({"runs": [run]}), "broken" if list_returncode else ""
            )
        return subprocess.CompletedProcess(cmd, 0, json.dumps(shown), "")

    monkeypatch.setattr("pyfltr_precommit.run_subprocess", _fake)
    return calls
