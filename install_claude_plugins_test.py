"""統合インストーラーの主題別公開契約を検証する。"""

import json
import os
import pathlib
import shutil
import sys
import tempfile

import pytest

from _test_helpers import installer_runners, make_command_stubs, read_log_lines, run_installer
from _test_helpers import raw_base_url_fixture as _raw_base_url_fixture  # noqa: F401  # pytestがfixtureとして収集する。
from pytools._internal import common


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize(
    ("before_state", "after_state", "daemon_running", "expect_notice"),
    [
        pytest.param(("1.2.3", True), ("1.2.3", True), True, False, id="unchanged-running"),
        pytest.param(("1.2.3", True), ("1.2.3", True), False, False, id="unchanged-stopped"),
        pytest.param(("1.2.2", True), ("1.2.3", True), True, True, id="version-updated-running"),
        pytest.param(("1.2.2", True), ("1.2.3", True), False, False, id="version-updated-stopped"),
    ],
)
def test_restart_notice_requires_codex_plugin_state_change(
    kind: str,
    before_state: tuple[str, bool],
    after_state: tuple[str, bool],
    daemon_running: bool,
    expect_notice: bool,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before=before_state,
        codex_plugin_after=after_state,
        codex_daemon_running=daemon_running,
    )

    lines = read_log_lines(stub_log)
    assert sum("codex plugin list --json" in line for line in lines) == 4
    assert ("codex app-server daemon version" in lines) is (before_state != after_state)
    assert ("codex app-server daemon restart" in result.stderr) is expect_notice
    assert ("更新を担当するエージェント:" in result.stderr) is expect_notice
    assert ("接続中のセッションがないことを確認" in result.stderr) is expect_notice
    assert ("ユーザーに再起動を依頼しない" in result.stderr) is expect_notice
    assert ("すべての進行中の作業が終わるまで待つ" in result.stderr) is expect_notice
    assert ("安全に切断できない場合" in result.stderr) is expect_notice
    assert ("実行直前に対象daemonが稼働中であることを確認" in result.stderr) is expect_notice
    assert ("停止中または稼働が不明なら実行しない" in result.stderr) is expect_notice
    assert ("終了コードが0で、JSON応答のstatusがrestarted" in result.stderr) is expect_notice


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize("disabled", ["agent-basics", "agent-toolkit"])
def test_preserves_disabled_codex_plugin(kind: str, disabled: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cache_root = home / ".codex/plugins/cache/ak110-dotfiles"
    old = cache_root / disabled / "0.9.0" / "marker"
    old.parent.mkdir(parents=True)
    old.write_text("disabled cache", encoding="utf-8")
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before=("1.2.2", disabled != "agent-toolkit"),
        codex_plugin_after=("1.2.3", True),
        extra_env={
            "CODEX_BASICS_DISABLED": str(int(disabled == "agent-basics")),
            "CODEX_STUB_MARKETPLACE_REPLACED_PLUGIN": disabled,
        },
    )

    lines = read_log_lines(stub_log)
    other = "agent-toolkit" if disabled == "agent-basics" else "agent-basics"
    assert lines.count("codex plugin marketplace upgrade ak110-dotfiles --json") == 1
    assert f"codex plugin add {disabled}@ak110-dotfiles --json" not in lines
    assert f"codex plugin add {other}@ak110-dotfiles --json" in lines
    assert old.read_text(encoding="utf-8") == "disabled cache"
    assert f"Codex側の{disabled} は無効に設定されているため、更新しません。" in result.stdout
    if disabled == "agent-toolkit":
        assert not any("codex app-server daemon" in line for line in lines)
        assert not any(str(cache_root) in line for line in lines if line.startswith("uv "))
        assert "codex app-server daemon restart" not in result.stderr


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize("other_volume", [False, True], ids=["same-volume", "other-volume"])
def test_plugin_update_preserves_all_previous_cache_versions(
    kind: str, other_volume: bool, tmp_path: pathlib.Path, raw_base_url: str, request: pytest.FixtureRequest
) -> None:
    """更新時は全ての通常versionディレクトリを保持し、互換リンクは復元しない。

    Codexのpluginsが別ボリュームへのリンクの配下にあり、退避先との間で名前の変更による移動ができない構成も含む。
    """
    home = tmp_path / "home"
    home.mkdir()
    codex_home = tmp_path / "custom-codex"
    codex_home.mkdir()
    if other_volume:
        shm = pathlib.Path("/dev/shm")
        if not shm.is_dir() or shm.stat().st_dev == tmp_path.stat().st_dev:
            pytest.skip("試験用の一時ディレクトリと別のボリュームが無い")
        plugins = pathlib.Path(tempfile.mkdtemp(prefix="codex-plugins-", dir=shm))
        request.addfinalizer(lambda: shutil.rmtree(plugins))
        (codex_home / "plugins").symlink_to(plugins, target_is_directory=True)
    cache_root = codex_home / "plugins/cache/ak110-dotfiles/agent-toolkit"
    old_compat = cache_root / "1.2.1"
    old_compat.parent.mkdir(parents=True)
    old_compat.symlink_to("1.2.2", target_is_directory=True)
    older = cache_root / "1.2.0" / "scripts"
    older.mkdir(parents=True)
    (older / "hook.py").write_text("older hook\n", encoding="utf-8")
    stub_bin, stub_log = make_command_stubs(tmp_path)

    run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before=("1.2.2", True),
        codex_plugin_after=("1.2.3", True),
        codex_home=codex_home,
    )

    assert not (codex_home / "plugins/cache-compat/ak110-dotfiles/agent-toolkit/versions").exists()
    assert not old_compat.is_symlink()
    assert {path.name for path in cache_root.iterdir()} == {"1.2.0", "1.2.2", "1.2.3"}
    assert (cache_root / "1.2.0" / "scripts" / "hook.py").read_text(encoding="utf-8") == "older hook\n"
    assert (cache_root / "1.2.2" / "scripts" / "hook.py").read_text(encoding="utf-8") == "old hook\n"
    assert not (codex_home / ".dotfiles-plugin-cache-saved").exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="実行名をsymlinkで与える常駐プロセスはLinuxで起動する")
@pytest.mark.parametrize("kind", installer_runners())
def test_running_codex_updates_and_preserves_previous_cache(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    """Codexセッションの稼働中も更新し、CLIが削除した旧cacheを同じ絶対パスへ戻す。"""
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    old_hook = codex_home / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.2/scripts/hook.py"
    stub_bin, stub_log = make_command_stubs(tmp_path)
    sleep = shutil.which("sleep")
    assert sleep is not None
    session_executable = tmp_path / "resident-bin" / "codex"
    session_executable.parent.mkdir()
    session_executable.symlink_to(sleep)
    with common.process_scope([str(session_executable), "600"]):
        result = run_installer(
            kind,
            home,
            raw_base_url,
            stub_bin=stub_bin,
            stub_log=stub_log,
            codex_plugin_before=("1.2.2", True),
            codex_plugin_after=("1.2.3", True),
            codex_home=codex_home,
        )
        assert any("codex plugin add agent-toolkit@ak110-dotfiles --json" in line for line in read_log_lines(stub_log))
        assert old_hook.read_text(encoding="utf-8") == "old hook\n"
        assert (codex_home / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.3/agent_toolkit/hook.py").is_file()
        assert "更新を延期" not in result.stderr


@pytest.mark.parametrize("kind", installer_runners())
def test_plugin_state_failure_stops_before_plugin_add(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        fail_pattern="codex plugin list --json",
        codex_plugin_before=("1.2.2", True),
        check=False,
    )

    assert result.returncode != 0
    assert not any("codex plugin add agent-toolkit@" in line for line in read_log_lines(stub_log))


def _assert_invalid_plugin_state_stops_before_plugin_add(
    kind: str,
    plugin_state: object,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    """plugin状態の不正応答で失敗し、更新を開始しない共通契約を確認する。"""
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before=("1.2.2", True),
        codex_plugin_before_json=json.dumps(plugin_state),
        check=False,
    )

    assert result.returncode != 0
    assert not any("codex plugin add agent-toolkit@" in line for line in read_log_lines(stub_log))


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
@pytest.mark.parametrize("plugin_state", [{}, {"installed": None}, {"installed": "x"}])
def test_powershell_invalid_plugin_state_stops_before_plugin_add(
    plugin_state: object,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    """PowerShellではinstalledが配列でない応答を取得失敗として扱う。"""
    _assert_invalid_plugin_state_stops_before_plugin_add("ps1", plugin_state, tmp_path, raw_base_url)


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize(
    "plugin_state",
    [
        {"installed": [{"version": "1.2.2", "enabled": True}]},
        {"installed": [{"pluginId": "agent-toolkit@ak110-dotfiles", "version": 122, "enabled": True}]},
        {"installed": [{"pluginId": "agent-toolkit@ak110-dotfiles", "version": "1.2.2", "enabled": "true"}]},
    ],
)
def test_invalid_target_plugin_entry_stops_before_plugin_add(
    kind: str,
    plugin_state: object,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    _assert_invalid_plugin_state_stops_before_plugin_add(kind, plugin_state, tmp_path, raw_base_url)


@pytest.mark.parametrize("kind", installer_runners())
def test_other_plugin_details_do_not_block_install(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)
    plugin_state = {"installed": [{"pluginId": "other@marketplace", "version": 1, "enabled": "true"}]}

    run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before_json=json.dumps(plugin_state),
    )

    assert any("codex plugin add agent-toolkit@ak110-dotfiles --json" in line for line in read_log_lines(stub_log))


@pytest.mark.parametrize("kind", installer_runners())
def test_same_version_does_not_create_compat_ledger(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    """同version再実行でも廃止した互換台帳を新設しない。"""
    home = tmp_path / "home"
    home.mkdir()
    codex_home = tmp_path / "custom-codex"
    stub_bin, stub_log = make_command_stubs(tmp_path)

    run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before=("1.2.3", True),
        codex_plugin_after=("1.2.3", True),
        codex_home=codex_home,
    )

    versions = codex_home / "plugins/cache-compat/ak110-dotfiles/agent-toolkit/versions"
    assert not versions.exists()


@pytest.mark.parametrize("kind", installer_runners())
def test_plugin_add_failure_restores_previous_cache(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    """plugin addが旧cacheを削除して失敗した場合は、更新前の全versionを復旧する。"""
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    cache_root = codex_home / "plugins/cache/ak110-dotfiles/agent-toolkit"
    older = cache_root / "1.2.1" / "scripts"
    older.mkdir(parents=True)
    (older / "hook.py").write_text("older hook\n", encoding="utf-8")
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        fail_pattern="codex plugin add",
        codex_plugin_before=("1.2.2", True),
        codex_home=codex_home,
        delete_cache_before_failure=True,
        check=False,
    )

    assert result.returncode != 0
    assert (older / "hook.py").read_text(encoding="utf-8") == "older hook\n"
    assert (cache_root / "1.2.2/scripts/hook.py").read_text(encoding="utf-8") == "old hook\n"


@pytest.mark.parametrize("kind", installer_runners())
def test_cache_restore_failure_reports_retained_backup(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    """更新と復元を失敗させ、全退避bytesと失敗理由・保存先・次の操作を保持し、次回の実行で戻す。"""
    home = tmp_path / "home"
    home.mkdir()
    cache_root = home / ".codex/plugins/cache/ak110-dotfiles/agent-toolkit"
    original = {"1.2.0/data.bin": b"\x00\xff\r\n", "1.2.1/nested/marker": "旧版".encode()}
    for relative, body in original.items():
        path = cache_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    stub_bin, stub_log = make_command_stubs(tmp_path)
    stub = stub_bin / "codex"
    source = stub.read_text(encoding="utf-8")
    delete = '            rm -rf "$CODEX_PLUGIN_CACHE_ROOT"'
    assert source.count(delete) == 1
    stub.write_text(
        source.replace(delete, delete + '\n            printf blocked > "$CODEX_PLUGIN_CACHE_ROOT"'), encoding="utf-8"
    )

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        fail_pattern="codex plugin add agent-toolkit",
        codex_plugin_before=("1.2.2", True),
        codex_home=home / ".codex",
        delete_cache_before_failure=True,
        check=False,
    )

    assert result.returncode != 0
    assert "stub failure: codex plugin add agent-toolkit" in result.stderr
    assert "復旧に失敗" in result.stderr
    assert "退避先を変更せず" in result.stderr and "作者へ報告" in result.stderr
    backup = home / ".codex/.dotfiles-plugin-cache-saved/ak110-dotfiles/agent-toolkit"
    assert str(backup) in result.stderr
    for relative, body in original.items():
        assert (backup / relative).read_bytes() == body
    assert (backup / "1.2.2/scripts/hook.py").read_bytes() == b"old hook\n"

    cache_root.unlink()
    stub.write_text(source, encoding="utf-8")
    run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before=("1.2.3", True),
        codex_home=home / ".codex",
    )
    for relative, body in original.items():
        assert (cache_root / relative).read_bytes() == body
    assert (cache_root / "1.2.2/scripts/hook.py").read_bytes() == b"old hook\n"
    assert not (home / ".codex/.dotfiles-plugin-cache-saved").exists()


@pytest.mark.parametrize("kind", installer_runners())
def test_interrupted_restore_leftovers_are_cleaned_by_next_run(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    cache_root = codex_home / "plugins/cache/ak110-dotfiles/agent-toolkit"
    saved_root = codex_home / ".dotfiles-plugin-cache-saved/ak110-dotfiles/agent-toolkit"
    for path in (cache_root / "1.2.0", cache_root / "1.2.1", cache_root / "1.2.1~restoring", saved_root / "1.2.1"):
        (path / "scripts").mkdir(parents=True)
        (path / "scripts/hook.py").write_text("older hook\n", encoding="utf-8")
    (saved_root / "1.2.0~replace").touch()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    for _ in range(2):
        run_installer(
            kind,
            home,
            raw_base_url,
            stub_bin=stub_bin,
            stub_log=stub_log,
            codex_plugin_before=("1.2.2", True),
            codex_home=codex_home,
        )

    assert not [path.name for path in cache_root.iterdir() if "~" in path.name]
    assert (cache_root / "1.2.0/scripts/hook.py").read_text(encoding="utf-8") == "older hook\n"
    assert (cache_root / "1.2.1/scripts/hook.py").read_text(encoding="utf-8") == "older hook\n"
    assert not (codex_home / ".dotfiles-plugin-cache-saved").exists()


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="権限で削除と移動を妨げられる一般のOSアカウントで試す"
)
@pytest.mark.parametrize("add_succeeds", [True, False], ids=["add-succeeds", "add-fails"])
@pytest.mark.parametrize("kind", installer_runners())
def test_partially_removed_copy_is_completed_from_backup(
    kind: str, add_succeeds: bool, tmp_path: pathlib.Path, raw_base_url: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    locked = codex_home / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.1"
    (locked / "scripts").mkdir(parents=True)
    (locked / "scripts/hook.py").write_text("older hook\n", encoding="utf-8")
    # 書込みを拒む版は移動できずに複製で退避され、配下の削除は中身だけ消えて途中で失敗する。
    locked.chmod(0o555)
    stub_bin, stub_log = make_command_stubs(tmp_path)
    try:
        result = run_installer(
            kind,
            home,
            raw_base_url,
            stub_bin=stub_bin,
            stub_log=stub_log,
            fail_pattern="__never_match__" if add_succeeds else "codex plugin add agent-toolkit",
            codex_plugin_before=("1.2.2", True),
            codex_home=codex_home,
            delete_cache_before_failure=True,
            check=False,
        )
        if not add_succeeds:
            assert result.returncode != 0
        assert (locked / "scripts/hook.py").read_text(encoding="utf-8") == "older hook\n"
    finally:
        # 使用の終了に当たる。複製が権限を引き継ぐ実装では退避した側の削除も失敗するため、退避した側も戻す。
        for path in (locked, codex_home / ".dotfiles-plugin-cache-saved/ak110-dotfiles/agent-toolkit/1.2.1"):
            if path.is_dir():
                path.chmod(0o755)

    run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before=("1.2.3", True),
        codex_home=codex_home,
    )
    assert (locked / "scripts/hook.py").read_text(encoding="utf-8") == "older hook\n"
    assert not (codex_home / ".dotfiles-plugin-cache-saved").exists()


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize(
    ("fail_pattern", "block_atk_wrapper", "expect_notice"),
    [
        pytest.param("claude plugin marketplace update", False, False, id="before-codex-plugin"),
        pytest.param("codex plugin marketplace upgrade", False, False, id="marketplace-upgrade"),
        pytest.param("codex plugin add", False, False, id="plugin-add"),
        pytest.param("__never_match__", True, False, id="before-plugin-atk-wrapper"),
    ],
)
def test_notice_contract_by_failure_stage(
    kind: str,
    fail_pattern: str,
    block_atk_wrapper: bool,
    expect_notice: bool,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    """Codex plugin更新後だけ、後続失敗時も最終案内を保持する。"""
    home = tmp_path / "home"
    home.mkdir()
    if block_atk_wrapper:
        local_dir = home / ".local"
        local_dir.mkdir()
        (local_dir / "bin").write_text("ディレクトリ作成を阻害する", encoding="utf-8")
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        fail_pattern=fail_pattern,
        check=False,
    )

    assert result.returncode != 0
    stderr_lines = result.stderr.splitlines()
    assert (bool(stderr_lines) and stderr_lines[-1] == "codex app-server daemon restart") is expect_notice
    assert ("Codex pluginを更新しました。" in result.stderr) is expect_notice
    if expect_notice and not block_atk_wrapper:
        assert result.stderr.index("stub failure:") < result.stderr.index("Codex pluginを更新しました。")
