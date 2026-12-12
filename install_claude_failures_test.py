"""単体インストーラー（agent-basicsだけを導入する）の失敗時の契約を検証する。"""

import pathlib

import pytest

from _test_helpers import assert_no_installer_writes, installer_runners, make_command_stubs, read_log_lines, run_installer
from _test_helpers import raw_base_url_fixture as _raw_base_url_fixture  # noqa: F401  # pytestがfixtureとして収集する。


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize("missing_command", ["claude", "codex"])
def test_exits_before_writing_when_required_command_is_missing(
    kind: str,
    missing_command: str,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path, omit=missing_command)

    result = run_installer(kind, home, raw_base_url, stub_bin=stub_bin, stub_log=stub_log, check=False)

    assert result.returncode != 0
    assert read_log_lines(stub_log) == []
    assert_no_installer_writes(home, kind)


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize(
    "fail_pattern",
    [
        "claude plugin marketplace update",
        "claude plugin update",
        "codex plugin marketplace upgrade",
        "codex plugin add",
    ],
)
def test_propagates_required_setup_failures(
    kind: str,
    fail_pattern: str,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind, home, raw_base_url, stub_bin=stub_bin, stub_log=stub_log, fail_pattern=fail_pattern, check=False
    )

    assert result.returncode != 0


_CLAUDE_DIAGNOSTIC_STUB = """#!/bin/sh
# CLAUDE_FAIL_COMMANDと一致する呼び出しだけ、標準出力と標準エラーへ別々の診断を書いて失敗する。
printf 'claude %s\\n' "$*" >> "$CLI_STUB_LOG"
if [ "claude $*" = "$CLAUDE_FAIL_COMMAND" ]; then
    echo "stdout diagnostic: marketplace unreachable"
    echo "stderr diagnostic: authentication required" >&2
    exit 7
fi
exit 0
"""


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize(
    "command",
    [
        pytest.param("claude plugin marketplace update ak110-dotfiles", id="marketplace"),
        pytest.param("claude plugin update agent-basics@ak110-dotfiles --scope=user", id="plugin"),
    ],
)
def test_required_claude_update_failure_keeps_diagnostics_and_next_action(
    kind: str,
    command: str,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    """必須のClaude更新が失敗したら、両ストリームの元診断・失敗コマンド・終了コード・次の操作を残して止まる。"""
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)
    (stub_bin / "claude").write_text(_CLAUDE_DIAGNOSTIC_STUB, encoding="utf-8")

    result = run_installer(
        kind, home, raw_base_url, stub_bin=stub_bin, stub_log=stub_log, check=False, extra_env={"CLAUDE_FAIL_COMMAND": command}
    )

    assert result.returncode != 0
    # 失敗した呼び出しで導入を止め、後続のコマンドを起動しない。
    assert read_log_lines(stub_log)[-1] == command
    failed_command = f"失敗したコマンド: {command}（終了コード: 7）"
    next_action = "次の操作: 上の診断から原因を解消し、失敗したコマンドを再実行"
    script_name = "install-claude.sh" if kind == "sh" else "install-claude.ps1"
    for expected in (
        "stdout diagnostic: marketplace unreachable",
        "stderr diagnostic: authentication required",
        failed_command,
        next_action,
        f"{script_name}を再実行してください。",
        "dotfilesの作者へ報告してください。",
    ):
        assert expected in result.stderr
    assert result.stderr.index("stdout diagnostic:") < result.stderr.index(failed_command) < result.stderr.index(next_action)
    assert "設定が完了しました。" not in result.stdout


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize("fail_pattern", ["claude plugin marketplace add", "claude plugin install"])
def test_ignorable_claude_failures_continue_without_failure_guidance(
    kind: str,
    fail_pattern: str,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    """後続の更新成功で目的を達成できるClaude呼び出しの失敗では、導入を続け、失敗の案内を出さない。"""
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(kind, home, raw_base_url, stub_bin=stub_bin, stub_log=stub_log, fail_pattern=fail_pattern)

    assert "claude plugin update agent-basics@ak110-dotfiles --scope=user" in read_log_lines(stub_log)
    assert "失敗したコマンド:" not in result.stderr
    assert "設定が完了しました。" in result.stdout


@pytest.mark.parametrize(
    "relative", [".unexpected", ".dotnet/settings.json", ".dotnet/corefx/Runtime/SharedMemory/.dotnet/shm/extra"]
)
def test_installer_check_detects_unexpected_writes(tmp_path: pathlib.Path, relative: str) -> None:
    target = tmp_path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch()
    with pytest.raises(AssertionError):
        assert_no_installer_writes(tmp_path, "ps1")
