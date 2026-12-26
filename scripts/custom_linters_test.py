from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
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


def test_plugin_validation_resolves_root_and_continues_after_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = tmp_path / ".claude-plugin/plugin.json"
    plugin.parent.mkdir()
    plugin.touch()
    stub = tmp_path / "claude"
    stub.write_text('#!/bin/sh\necho "$4"\ntest "$4" != first.json\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    script = REPO_ROOT / "scripts/validate-claude-plugins.sh"
    result = subprocess.run(
        [script, "first.json", "hooks/foo.d.ts", "bar.d.ts"], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert [Path(line) for line in result.stdout.splitlines()] == [Path("first.json"), plugin.relative_to(tmp_path)]
    plugin.unlink()
    missing = subprocess.run([script, "bar.d.ts"], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert missing.returncode != 0 and not missing.stdout
    assert "bar.d.ts" in missing.stderr


def test_psscriptanalyzer_requires_files() -> None:
    result = subprocess.run(["bash", "scripts/run-psscriptanalyzer.sh"], capture_output=True, check=False)
    assert result.returncode != 0 and b".ps1" in result.stderr


@pytest.mark.linux_vm
@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
def test_powershell_template_with_quote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = tmp_path / "chezmoi"
    stub.write_text("#!/bin/sh\ncat\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    template = tmp_path / "a'b.ps1.tmpl"
    for source, expected in (("Write-Output 1", 0), ("if (", 1)):
        template.write_text(source, encoding="utf-8")
        result = subprocess.run(["bash", "scripts/check-templates.sh", template], capture_output=True, check=False)
        assert result.returncode == expected, result.stderr


def test_shell_template_shows_shellcheck_findings_below_the_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for command, source in (("chezmoi", "cat"), ("shellcheck", "echo SC1102; exit 1")):
        stub = tmp_path / command
        stub.write_text(f"#!/bin/sh\n{source}\n", encoding="utf-8")
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    template = tmp_path / "a.sh.tmpl"
    template.write_text("echo ok\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "scripts/check-templates.sh", template], capture_output=True, text=True, encoding="utf-8", check=False
    )
    lines = result.stderr.splitlines()
    assert result.returncode == 1 and lines[0].startswith("FAIL [shellcheck on rendered") and lines[1] == "SC1102"


def test_powershell_lint_stops_on_partial_git_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for command, source in (("pwsh", "exit 0"), ("git", r"printf 'sample.ps1\0'; exit 23")):
        stub = tmp_path / command
        stub.write_text(f"#!/bin/sh\n{source}\n", encoding="utf-8")
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    result = subprocess.run(["bash", "scripts/ci_powershell_lint.sh"], capture_output=True, check=False)
    assert result.returncode == 23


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
