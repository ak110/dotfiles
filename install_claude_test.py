"""単体インストーラー（agent-basicsだけを導入する）の公開契約を検証する。"""

import pathlib

import pytest

from _test_helpers import installer_runners, make_command_stubs, read_log_lines, run_installer
from _test_helpers import raw_base_url_fixture as _raw_base_url_fixture  # noqa: F401  # pytestがfixtureとして収集する。


@pytest.mark.parametrize("kind", installer_runners())
def test_without_basics_only_refuses_and_changes_nothing(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    """agent-toolkitの単体導入は非対応のため、--basics-only無しの起動はCLIを呼ばず案内して終了コード2で止まる。"""
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(kind, home, raw_base_url, stub_bin=stub_bin, stub_log=stub_log, basics_only=False, check=False)

    assert result.returncode == 2
    assert "--basics-only" in result.stderr or "-BasicsOnly" in result.stderr
    assert "設定が完了しました。" not in result.stdout
    assert read_log_lines(stub_log) == []
    # PowerShell自身が作る.cache・.local・.configと、テスト補助が置くcodex-marketplaceは対象外にする。
    assert {path.name for path in home.iterdir()} <= {"codex-marketplace", ".cache", ".local", ".config"}
    assert not (home / ".local/bin").exists()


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
    """basics更新の成功・失敗を検収し、CLIが削除する既存cacheを全版復旧する。"""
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
