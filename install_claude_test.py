import codecs
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

from _test_helpers import assert_no_installer_writes, installer_runners, make_command_stubs, read_log_lines, run_installer
from _test_helpers import raw_base_url_fixture as _raw_base_url_fixture  # noqa: F401  # pytestがフィクスチャとして収集する。


@pytest.mark.parametrize("kind", installer_runners())
def test_without_basics_only_refuses_and_changes_nothing(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(kind, home, raw_base_url, stub_bin=stub_bin, stub_log=stub_log, basics_only=False, check=False)

    assert result.returncode == 2
    assert "--basics-only" in result.stderr or "-BasicsOnly" in result.stderr
    assert "設定が完了しました。" not in result.stdout
    assert read_log_lines(stub_log) == []
    assert_no_installer_writes(home, kind)


@pytest.mark.parametrize("kind", installer_runners())
def test_basics_only_preserves_rules_and_home_operations(kind: str, tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home[standalone]"
    home.mkdir()
    kept = {
        ".claude/rules/agent-toolkit/02-claude-code.md": "既存運用規範",
        ".claude/rules/agent-basics/legacy.md": "旧規範",
        ".local/bin/atk": "既存ラッパー",
        ".claude.json": '{"mcpServers":{"codex":{"command":"codex","args":["mcp-server"]}}}',
    }
    for name, body in kept.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    stub_bin, stub_log = make_command_stubs(tmp_path)
    run_installer(kind, home, "http://127.0.0.1:1/never-download", stub_bin=stub_bin, stub_log=stub_log)
    for name, body in kept.items():
        assert (home / name).read_text(encoding="utf-8") == body
    assert not (home / ".claude/rules-stage").exists()
    assert not (home / ".local/bin/atk-hook").exists()
    lines = read_log_lines(stub_log)
    assert lines.index("codex plugin marketplace upgrade ak110-dotfiles --json") < lines.index(
        "codex plugin add agent-basics@ak110-dotfiles --json"
    )
    assert not any("agent-toolkit@" in line or line.startswith(("uv ", "claude mcp ", "codex app-server ")) for line in lines)


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize("fault", ["", "add", "version", "enabled", "skills"])
def test_basics_install_verifies_update_and_retains_previous_caches(kind: str, tmp_path: pathlib.Path, fault: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cache = home / ".codex/plugins/cache/ak110-dotfiles/agent-basics"
    for version in ("0.8.0", "0.9.0"):
        marker = cache / version / "marker"
        marker.parent.mkdir(parents=True)
        marker.write_text(version, encoding="utf-8")
    stub_bin, stub_log = make_command_stubs(tmp_path)
    result = run_installer(
        kind,
        home,
        "http://127.0.0.1:1/never-download",
        stub_bin=stub_bin,
        stub_log=stub_log,
        check=False,
        extra_env={"CODEX_BASICS_FAULT": fault},
    )
    assert (result.returncode == 0) is (fault == ""), result.stderr
    for version in ("0.8.0", "0.9.0"):
        assert (cache / version / "marker").read_text(encoding="utf-8") == version
    if not fault:
        assert (cache / "1.2.3/skills/writing-standards/SKILL.md").is_file()
    assert not any(line.startswith("codex app-server ") for line in read_log_lines(stub_log))


_MIGRATION_SCRIPT = r"""
param([string] $Installer)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$null = $tokens = $errors = $null
$script:utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Installer, [ref] $tokens, [ref] $errors)
foreach ($name in 'Read-CodexMarketplaceResponse', 'Invoke-CodexMarketplaceScopeMigration') {
    $found = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $false)
    . ([scriptblock]::Create($found.Extent.Text))
}
try { Invoke-CodexMarketplaceScopeMigration; "migrated" } catch { $_.Exception.Message }
"""

_CODEX_SERVER = """
import json, os, sys
source = {
    "source_type": "git",
    "source": "https://github.com/ak110/dotfiles.git",
    "sparse_paths": [".claude-plugin", "agent-toolkit", "agent-basics"],
}
source.pop(os.environ["MISSING_KEY"], None)
user = {"name": {"type": "user"}, "config": {"marketplaces": {"ak110-dotfiles": source}}}
for line in sys.stdin.buffer:
    if line[:1] != b"{":
        continue
    request = json.loads(line)
    if "id" in request:
        print(json.dumps({"id": request["id"], "result": {"layers": [user]}}), flush=True)
"""


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32" or shutil.which("powershell") is None, reason="Windows PowerShellが必要")
@pytest.mark.parametrize("missing", ["", "source_type", "source"])
def test_marketplace_migration_reaches_codex_from_a_utf8_console(tmp_path: pathlib.Path, missing: str) -> None:
    (tmp_path / "server.py").write_text(_CODEX_SERVER, encoding="utf-8")
    (tmp_path / "codex.cmd").write_text(f'@"{sys.executable}" "{tmp_path / "server.py"}"\n', encoding="utf-8")
    script = tmp_path / "migrate.ps1"
    script.write_bytes(codecs.BOM_UTF8 + _MIGRATION_SCRIPT.encode("utf-8"))
    installer = pathlib.Path(__file__).with_name("install-claude.ps1")
    result = subprocess.run(
        f'cmd /d /s /c "chcp 65001 >nul & powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass'
        f' -File "{script}" "{installer}""',
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "MISSING_KEY": missing},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=50,
        check=False,
    )
    expected = "正規のGitHub登録と設定が一致しないため、既存の登録を保持した。" if missing else "migrated"
    assert result.stdout.strip() == expected, result.stderr
