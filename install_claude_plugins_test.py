import json
import os
import pathlib
import shutil
import sys
import tempfile

import pytest
from agent_toolkit._common import process_tree

from _test_helpers import installer_runners, make_command_stubs, read_log_lines, run_installer
from _test_helpers import raw_base_url_fixture as _raw_base_url_fixture  # noqa: F401  # pytestがフィクスチャとして収集する。


@pytest.mark.parametrize("kind", installer_runners())
def test_preserves_disabled_codex_plugin(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    old = home / ".codex/plugins/cache/ak110-dotfiles/agent-basics/0.9.0/marker"
    old.parent.mkdir(parents=True)
    old.write_text("disabled cache", encoding="utf-8")
    toolkit_old = home / ".codex/plugins/cache/ak110-dotfiles/agent-toolkit/0.9.0/marker"
    toolkit_old.parent.mkdir(parents=True)
    toolkit_old.write_text("toolkit cache", encoding="utf-8")
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before=("1.2.2", False),
        extra_env={"CODEX_STUB_MARKETPLACE_REPLACES_CACHE": "1"},
    )

    lines = read_log_lines(stub_log)
    assert lines.count("codex plugin marketplace upgrade ak110-dotfiles --json") == 1
    assert "codex plugin add agent-basics@ak110-dotfiles --json" not in lines
    assert old.read_text(encoding="utf-8") == "disabled cache"
    assert toolkit_old.read_text(encoding="utf-8") == "toolkit cache"
    assert not (home / ".codex/.dotfiles-plugin-cache-saved").exists()
    assert "Codex側のagent-basics は無効に設定されているため、更新しません。" in result.stdout


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize("other_volume", [False, True], ids=["same-volume", "other-volume"])
def test_plugin_update_preserves_all_previous_cache_versions(
    kind: str, other_volume: bool, tmp_path: pathlib.Path, raw_base_url: str, request: pytest.FixtureRequest
) -> None:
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
    cache_root = codex_home / "plugins/cache/ak110-dotfiles/agent-basics"
    old_compat = cache_root / "1.2.1"
    old_compat.parent.mkdir(parents=True)
    old_compat.symlink_to("1.2.2", target_is_directory=True)
    older = cache_root / "1.2.0" / "skills/old"
    older.mkdir(parents=True)
    (older / "SKILL.md").write_text("older skill\n", encoding="utf-8")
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

    assert not (codex_home / "plugins/cache-compat/ak110-dotfiles/agent-basics/versions").exists()
    assert not old_compat.is_symlink()
    assert {path.name for path in cache_root.iterdir()} == {"1.2.0", "1.2.2", "1.2.3"}
    assert (cache_root / "1.2.0" / "skills/old" / "SKILL.md").read_text(encoding="utf-8") == "older skill\n"
    assert (cache_root / "1.2.2" / "skills/old" / "SKILL.md").read_text(encoding="utf-8") == "old skill\n"
    assert not (codex_home / ".dotfiles-plugin-cache-saved").exists()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="実行名をシンボリックリンクで与える常駐プロセスはLinuxで起動する"
)
@pytest.mark.parametrize("kind", installer_runners())
def test_running_codex_updates_and_preserves_previous_cache(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    old_hook = codex_home / "plugins/cache/ak110-dotfiles/agent-basics/1.2.2/skills/old/SKILL.md"
    stub_bin, stub_log = make_command_stubs(tmp_path)
    sleep = shutil.which("sleep")
    assert sleep is not None
    session_executable = tmp_path / "resident-bin" / "codex"
    session_executable.parent.mkdir()
    session_executable.symlink_to(sleep)
    with process_tree.process_scope([str(session_executable), "600"]):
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
        assert any("codex plugin add agent-basics@ak110-dotfiles --json" in line for line in read_log_lines(stub_log))
        assert old_hook.read_text(encoding="utf-8") == "old skill\n"
        assert (codex_home / "plugins/cache/ak110-dotfiles/agent-basics/1.2.3/skills/writing-standards/SKILL.md").is_file()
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
    assert not any("codex plugin add agent-basics@" in line for line in read_log_lines(stub_log))


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (None, "Codexマーケットプレイス一覧を取得できません"),
        ("not json", "JSONとして読み取れません"),
        ('{"marketplaces": []}', "登録先を取得できません"),
        ('{"marketplaces": [{"name": "ak110-dotfiles", "root": "/nonexistent"}]}', "versionを取得できません"),
    ],
    ids=["command-fails", "not-json", "unregistered", "unreadable-manifest"],
)
def test_unreadable_marketplace_reports_the_reason(
    kind: str, response: str | None, reason: str, tmp_path: pathlib.Path, raw_base_url: str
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
        fail_pattern="codex plugin marketplace list" if response is None else "__never_match__",
        check=False,
        extra_env={"CODEX_STUB_MARKETPLACE_JSON": response or ""},
    )

    assert result.returncode != 0
    assert reason in result.stderr
    assert result.stderr.count("次の操作: ") == 1 and "Traceback" not in result.stderr
    assert not any("codex plugin add agent-basics@" in line for line in read_log_lines(stub_log))


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize("command", ["list", "add agent-basics@", "marketplace upgrade"])
def test_codex_failure_shows_the_next_action(kind: str, command: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        fail_pattern=f"codex plugin {command}",
        check=False,
    )

    assert result.returncode != 0
    assert result.stderr.count("次の操作: ") == 1


def _assert_invalid_plugin_state_stops_before_plugin_add(
    kind: str,
    plugin_state: object,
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
        codex_plugin_before=("1.2.2", True),
        codex_plugin_before_json=json.dumps(plugin_state),
        check=False,
    )

    assert result.returncode != 0
    assert not any("codex plugin add agent-basics@" in line for line in read_log_lines(stub_log))


@pytest.mark.linux_vm
@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
@pytest.mark.parametrize("plugin_state", [{}, {"installed": None}, {"installed": "x"}])
def test_powershell_invalid_plugin_state_stops_before_plugin_add(
    plugin_state: object,
    tmp_path: pathlib.Path,
    raw_base_url: str,
) -> None:
    _assert_invalid_plugin_state_stops_before_plugin_add("ps1", plugin_state, tmp_path, raw_base_url)


@pytest.mark.parametrize("kind", installer_runners())
@pytest.mark.parametrize(
    "plugin_state",
    [
        {"installed": [{"version": "1.2.2", "enabled": True}]},
        {"installed": [{"pluginId": "agent-basics@ak110-dotfiles", "version": 122, "enabled": True}]},
        {"installed": [{"pluginId": "agent-basics@ak110-dotfiles", "version": "1.2.2", "enabled": "true"}]},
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

    assert any("codex plugin add agent-basics@ak110-dotfiles --json" in line for line in read_log_lines(stub_log))


@pytest.mark.parametrize("kind", installer_runners())
def test_plugin_add_failure_restores_previous_cache(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    cache_root = codex_home / "plugins/cache/ak110-dotfiles/agent-basics"
    older = cache_root / "1.2.1" / "skills/old"
    older.mkdir(parents=True)
    (older / "SKILL.md").write_text("older skill\n", encoding="utf-8")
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
    assert (older / "SKILL.md").read_text(encoding="utf-8") == "older skill\n"
    assert (cache_root / "1.2.2/skills/old/SKILL.md").read_text(encoding="utf-8") == "old skill\n"


@pytest.mark.parametrize("kind", installer_runners())
def test_cache_restore_failure_reports_retained_backup(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cache_root = home / ".codex/plugins/cache/ak110-dotfiles/agent-basics"
    original = {"1.2.0/data.bin": b"\x00\xff\r\n", "1.2.1/nested/marker": "旧バージョン".encode()}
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
        fail_pattern="codex plugin add agent-basics",
        codex_plugin_before=("1.2.2", True),
        codex_home=home / ".codex",
        delete_cache_before_failure=True,
        check=False,
    )

    assert result.returncode != 0
    assert "stub failure: codex plugin add agent-basics" in result.stderr
    assert "復旧に失敗" in result.stderr
    assert "退避先を変更せず" in result.stderr and "作者へ報告" in result.stderr
    backup = home / ".codex/.dotfiles-plugin-cache-saved/ak110-dotfiles/agent-basics"
    assert str(backup) in result.stderr
    for relative, body in original.items():
        assert (backup / relative).read_bytes() == body
    assert (backup / "1.2.2/skills/old/SKILL.md").read_bytes() == b"old skill\n"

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
    assert (cache_root / "1.2.2/skills/old/SKILL.md").read_bytes() == b"old skill\n"
    assert not (home / ".codex/.dotfiles-plugin-cache-saved").exists()


@pytest.mark.parametrize("kind", installer_runners())
def test_marketplace_upgrade_restores_toolkit_cache_when_basics_restore_fails(
    kind: str, tmp_path: pathlib.Path, raw_base_url: str
) -> None:
    home = tmp_path / "home"
    caches = home / ".codex/plugins/cache/ak110-dotfiles"
    toolkit_old = caches / "agent-toolkit/0.9.0/marker"
    toolkit_old.parent.mkdir(parents=True)
    toolkit_old.write_text("toolkit cache", encoding="utf-8")
    stub_bin, stub_log = make_command_stubs(tmp_path)
    stub = stub_bin / "codex"
    source = stub.read_text(encoding="utf-8")
    delete = '    rm -rf "$CODEX_PLUGIN_CACHE_ROOT" "${CODEX_PLUGIN_CACHE_ROOT%/*}/agent-toolkit"'
    assert source.count(delete) == 1
    stub.write_text(source.replace(delete, delete + '\n    printf blocked > "$CODEX_PLUGIN_CACHE_ROOT"'), encoding="utf-8")

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        codex_plugin_before=("1.2.2", True),
        extra_env={"CODEX_STUB_MARKETPLACE_REPLACES_CACHE": "1"},
        check=False,
    )

    assert result.returncode != 0
    assert toolkit_old.read_text(encoding="utf-8") == "toolkit cache"
    backup = home / ".codex/.dotfiles-plugin-cache-saved/ak110-dotfiles/agent-basics"
    assert (backup / "1.2.2/skills/old/SKILL.md").read_text(encoding="utf-8") == "old skill\n"
    assert str(backup) in result.stderr
    assert not any(line.startswith("codex plugin add") for line in read_log_lines(stub_log))


@pytest.mark.linux_vm
@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="権限で読み取りを妨げられる一般のOSアカウントで試す"
)
@pytest.mark.parametrize("kind", installer_runners())
def test_marketplace_upgrade_does_not_start_when_backup_fails(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    unreadable = home / ".codex/plugins/cache/ak110-dotfiles/agent-toolkit/0.9.0/marker"
    unreadable.parent.mkdir(parents=True)
    unreadable.write_text("toolkit cache", encoding="utf-8")
    unreadable.chmod(0)
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(
        kind,
        home,
        raw_base_url,
        stub_bin=stub_bin,
        stub_log=stub_log,
        extra_env={"CODEX_STUB_MARKETPLACE_REPLACES_CACHE": "1"},
        check=False,
    )

    assert result.returncode != 0
    assert not any(line.startswith("codex plugin marketplace upgrade") for line in read_log_lines(stub_log))
    unreadable.chmod(0o600)
    assert unreadable.read_text(encoding="utf-8") == "toolkit cache"


@pytest.mark.parametrize("kind", installer_runners())
def test_interrupted_restore_leftovers_are_cleaned_by_next_run(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    cache_root = codex_home / "plugins/cache/ak110-dotfiles/agent-basics"
    saved_root = codex_home / ".dotfiles-plugin-cache-saved/ak110-dotfiles/agent-basics"
    for path in (cache_root / "1.2.0", cache_root / "1.2.1", cache_root / "1.2.1~restoring", saved_root / "1.2.1"):
        (path / "skills/old").mkdir(parents=True)
        (path / "skills/old/SKILL.md").write_text("older skill\n", encoding="utf-8")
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
    assert (cache_root / "1.2.0/skills/old/SKILL.md").read_text(encoding="utf-8") == "older skill\n"
    assert (cache_root / "1.2.1/skills/old/SKILL.md").read_text(encoding="utf-8") == "older skill\n"
    assert not (codex_home / ".dotfiles-plugin-cache-saved").exists()


@pytest.mark.linux_vm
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
    locked = codex_home / "plugins/cache/ak110-dotfiles/agent-basics/1.2.1"
    (locked / "skills/old").mkdir(parents=True)
    (locked / "skills/old/SKILL.md").write_text("older skill\n", encoding="utf-8")
    locked.chmod(0o555)
    stub_bin, stub_log = make_command_stubs(tmp_path)
    try:
        result = run_installer(
            kind,
            home,
            raw_base_url,
            stub_bin=stub_bin,
            stub_log=stub_log,
            fail_pattern="__never_match__" if add_succeeds else "codex plugin add agent-basics",
            codex_plugin_before=("1.2.2", True),
            codex_home=codex_home,
            delete_cache_before_failure=True,
            check=False,
        )
        if not add_succeeds:
            assert result.returncode != 0
        assert (locked / "skills/old/SKILL.md").read_text(encoding="utf-8") == "older skill\n"
    finally:
        for path in (locked, codex_home / ".dotfiles-plugin-cache-saved/ak110-dotfiles/agent-basics/1.2.1"):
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
    assert (locked / "skills/old/SKILL.md").read_text(encoding="utf-8") == "older skill\n"
    assert not (codex_home / ".dotfiles-plugin-cache-saved").exists()
