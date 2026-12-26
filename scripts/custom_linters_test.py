from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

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


def test_powershell_lint_stops_on_partial_git_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for command, source in (("pwsh", "exit 0"), ("git", r"printf 'sample.ps1\0'; exit 23")):
        stub = tmp_path / command
        stub.write_text(f"#!/bin/sh\n{source}\n", encoding="utf-8")
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    result = subprocess.run(["bash", "scripts/ci_powershell_lint.sh"], capture_output=True, check=False)
    assert result.returncode == 23
