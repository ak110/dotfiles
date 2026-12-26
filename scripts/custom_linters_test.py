from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from agent_toolkit._testing.git_repository import commit_all, init_repository

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_validate_claude_plugins_processes_each_file(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    stub = bin_dir / "claude"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n', encoding="utf-8")
    stub.chmod(0o755)
    env = os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CALL_LOG": str(log)}

    result = subprocess.run(
        [str(REPO_ROOT / "scripts/validate-claude-plugins.sh"), "first.json", "second.json"],
        cwd=REPO_ROOT,
        env=env,
        check=False,
    )

    assert result.returncode == 0
    assert log.read_text(encoding="utf-8").splitlines() == [
        "plugin validate --strict first.json",
        "plugin validate --strict second.json",
    ]


def test_cmd_encoding_checks_repository_files_in_one_python_process(tmp_path: Path) -> None:
    repo = init_repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (repo / "ignored").mkdir()
    (repo / "ignored/broken.cmd").write_bytes(b"\x82")
    (repo / "valid.cmd").write_bytes("rem 日本語\r\n".encode("cp932"))
    (repo / "other.cmd").write_bytes(b"echo ok\r\n")
    commit_all(repo, "追加")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    stub = bin_dir / "uv"
    stub.write_text(f'#!/bin/sh\necho call >> "$CALL_LOG"\nshift 3\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    env = os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CALL_LOG": str(calls)}

    def check() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(REPO_ROOT / "scripts/check-cmd-encoding.sh"), str(repo)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    assert check().returncode == 0
    assert calls.read_text(encoding="utf-8").splitlines() == ["call"]
    (repo / "new.cmd").write_bytes(b"rem \x82")
    failed = check()
    assert failed.returncode == 1
    assert "new.cmd" in failed.stdout
