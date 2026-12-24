import contextlib
import errno
import shutil
from pathlib import Path
from typing import Any, cast

import pytest

from pytools._internal import (
    codex_processes,
    common,
    install_codex_plugins,
)
from pytools._internal.install_codex_plugins_test_helpers import (
    _TOOLKIT_PREFIX,
    _broken_legacy_link,
    _git_marketplace_config,
    _installed_state,
    _legacy_link,
    _local_marketplace,
    _recording_success,
    _set_json_responses,
)
from pytools._internal.install_codex_plugins_test_helpers import _empty_unused_plugins as _empty_unused_plugins
from pytools._internal.install_codex_plugins_test_helpers import plugin_env_fixture as plugin_env_fixture


def _cache() -> Path:
    return install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit"


def _saved_root() -> Path:
    return install_codex_plugins.CODEX_HOME / ".dotfiles-plugin-cache-saved"


@pytest.mark.parametrize(
    "plugin_state",
    [
        None,
        {},
        {"installed": None},
        {"installed": "x"},
        {"installed": [{"version": "1.2.2", "enabled": True}]},
        {"installed": [{"pluginId": "agent-toolkit@ak110-dotfiles", "version": 122, "enabled": True}]},
        {"installed": [{"pluginId": "agent-toolkit@ak110-dotfiles", "version": "1.2.2", "enabled": "true"}]},
        {"installed": [{"pluginId": "agent-toolkit@ak110-dotfiles", "version": "1.2.2", "enabled": None}]},
        {"installed": [{"pluginId": "agent-toolkit@ak110-dotfiles", "version": "1.2.2"}]},
    ],
)
def test_invalid_before_state_stops_before_plugin_add(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    plugin_state: dict[str, Any] | None,
) -> None:
    calls: list[list[str]] = []
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), plugin_state])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    outcome = install_codex_plugins.run()

    assert outcome.changed is False
    assert ["plugin", "add", "agent-toolkit@ak110-dotfiles"] not in calls


def test_plugin_add_failure_keeps_legacy_link(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    destination = _legacy_link(plugin_env)
    previous = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.2"
    previous.mkdir(parents=True)
    (previous / "marker").write_text("previous", encoding="utf-8")
    calls: list[list[str]] = []
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), {"installed": []}])

    def command(args: list[str]) -> bool:
        calls.append(args)
        if args[:2] == ["plugin", "add"]:
            shutil.rmtree(previous.parent)
        return False

    monkeypatch.setattr(install_codex_plugins, "_command", command)

    with caplog.at_level("WARNING"):
        outcome = install_codex_plugins.run()

    assert outcome.failure is None
    assert "plugin addに失敗" in caplog.text

    assert destination.is_symlink()
    assert (previous / "marker").read_text(encoding="utf-8") == "previous"
    assert ["plugin", "add", "agent-toolkit@ak110-dotfiles"] in calls


def test_cache_restore_failure_is_reported_and_recovered_by_next_run(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    previous = _cache() / "1.2.2"
    previous.mkdir(parents=True)
    (previous / "marker").write_text("previous", encoding="utf-8")
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2")])

    def command(args: list[str]) -> bool:
        if args[:2] == ["plugin", "add"]:
            shutil.rmtree(_cache())
            return False
        return True

    original_rename = Path.rename
    original_copytree = shutil.copytree

    def rename(self: Path, target: Path) -> Path:
        if Path(target).is_relative_to(_cache()):
            raise OSError("injected restore failure")
        return original_rename(self, target)

    def copytree(source: Any, destination: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(destination).is_relative_to(_cache()):
            raise OSError("injected restore failure")
        return original_copytree(source, destination, *args, **kwargs)

    monkeypatch.setattr(install_codex_plugins, "_command", command)
    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(install_codex_plugins.shutil, "copytree", copytree)

    with caplog.at_level("WARNING"):
        outcome = install_codex_plugins.run()

    assert outcome.changed is False
    assert "plugin addと旧cacheの復旧に失敗" in caplog.text
    assert "injected restore failure" in caplog.text
    assert "update-dotfiles logs" in caplog.text
    assert "表示された内容とパスをdotfilesの作者へ報告してください" in caplog.text
    assert not previous.exists()

    monkeypatch.setattr(Path, "rename", original_rename)
    monkeypatch.setattr(install_codex_plugins.shutil, "copytree", original_copytree)
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    install_codex_plugins.run()

    assert (previous / "marker").read_text(encoding="utf-8") == "previous"
    assert not _saved_root().exists()


class _Killed(BaseException):
    pass


def test_interrupted_update_is_recovered_by_next_run(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for version in ("1.2.1", "1.2.2"):
        (_cache() / version).mkdir(parents=True)
        (_cache() / version / "marker").write_text(version, encoding="utf-8")
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2")])

    def killed(args: list[str]) -> bool:
        if args[:2] == ["plugin", "add"]:
            shutil.rmtree(_cache())
            raise _Killed
        return True

    monkeypatch.setattr(install_codex_plugins, "_command", killed)
    with pytest.raises(_Killed):
        install_codex_plugins.run()
    assert not (_cache() / "1.2.1").exists()

    (_cache() / "1.2.2").mkdir(parents=True)
    (_cache() / "1.2.2/marker").write_text("recreated", encoding="utf-8")
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success([]))
    install_codex_plugins.run()

    assert (_cache() / "1.2.1/marker").read_text(encoding="utf-8") == "1.2.1"
    assert (_cache() / "1.2.2/marker").read_text(encoding="utf-8") == "recreated"
    assert not _saved_root().exists()


def _update_with_locked_version(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, calls: list[list[str]], *, copy_fails: bool
) -> None:
    for version in ("1.2.1", "1.2.2"):
        (_cache() / version).mkdir(parents=True)
        (_cache() / version / "marker").write_text(version, encoding="utf-8")
    locked = _cache() / "1.2.1"
    original_rename = Path.rename
    original_copytree = shutil.copytree

    def rename(self: Path, target: Path) -> Path:
        if self == locked:
            raise PermissionError("in use")
        return original_rename(self, target)

    def copytree(*args: Any, **kwargs: Any) -> Path:
        if copy_fails:
            raise OSError("injected copy failure")
        return original_copytree(*args, **kwargs)

    current: dict[str, Any] = {"version": "1.2.2", "enabled": True}

    def codex_json(args: list[str]) -> dict[str, Any]:
        return _local_marketplace(plugin_env) if args[1] == "marketplace" else _installed_state(**current)

    def command(args: list[str]) -> bool:
        calls.append(args)
        if args[:2] == ["plugin", "add"]:
            shutil.rmtree(_cache())
            (_cache() / "1.2.3/agent_toolkit").mkdir(parents=True)
            (_cache() / "1.2.3/agent_toolkit/hook.py").write_text("hook 1.2.3", encoding="utf-8")
            current.update(version="1.2.3")
        return True

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(install_codex_plugins.shutil, "copytree", copytree)
    monkeypatch.setattr(install_codex_plugins, "_codex_json", codex_json)
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    install_codex_plugins.run()


def test_version_that_cannot_be_moved_is_copied_and_restored(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _update_with_locked_version(plugin_env, monkeypatch, [], copy_fails=False)

    assert {path.name for path in _cache().iterdir()} == {"1.2.1", "1.2.2", "1.2.3"}
    assert (_cache() / "1.2.1/marker").read_text(encoding="utf-8") == "1.2.1"
    assert (_cache() / "1.2.2/marker").read_text(encoding="utf-8") == "1.2.2"
    assert not _saved_root().exists()


def test_snapshot_failure_returns_moved_versions(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    with pytest.raises(OSError, match="injected copy failure"):
        _update_with_locked_version(plugin_env, monkeypatch, calls, copy_fails=True)

    assert (_cache() / "1.2.1/marker").read_text(encoding="utf-8") == "1.2.1"
    assert (_cache() / "1.2.2/marker").read_text(encoding="utf-8") == "1.2.2"
    assert ["plugin", "add", "agent-toolkit@ak110-dotfiles"] not in calls
    assert not _saved_root().exists()


def test_cache_on_other_volume_is_copied_back(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for version in ("1.2.1", "1.2.2"):
        (_cache() / version).mkdir(parents=True)
        (_cache() / version / "marker").write_text(version, encoding="utf-8")
    original_rename = Path.rename

    def rename(self: Path, target: Path) -> Path:
        if self.is_relative_to(_saved_root()) != Path(target).is_relative_to(_saved_root()):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return original_rename(self, target)

    current: dict[str, Any] = {"version": "1.2.2", "enabled": True}

    def command(args: list[str]) -> bool:
        if args[:2] == ["plugin", "add"]:
            shutil.rmtree(_cache())
            (_cache() / "1.2.3/agent_toolkit").mkdir(parents=True)
            (_cache() / "1.2.3/agent_toolkit/hook.py").write_text("hook 1.2.3", encoding="utf-8")
            current.update(version="1.2.3")
        return True

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(
        install_codex_plugins,
        "_codex_json",
        lambda args: _local_marketplace(plugin_env) if args[1] == "marketplace" else _installed_state(**current),
    )
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    install_codex_plugins.run()

    assert {path.name for path in _cache().iterdir()} == {"1.2.1", "1.2.2", "1.2.3"}
    assert (_cache() / "1.2.1/marker").read_text(encoding="utf-8") == "1.2.1"
    assert (_cache() / "1.2.2/marker").read_text(encoding="utf-8") == "1.2.2"
    assert not _saved_root().exists()


def test_interrupted_rollback_keeps_saved_version_for_next_run(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    previous = _cache() / "1.2.1"
    previous.mkdir(parents=True)
    (previous / "marker").write_text("1.2.1", encoding="utf-8")
    original_rmtree = shutil.rmtree

    def rmtree(path: Any, ignore_errors: bool = False) -> None:
        if Path(path) == previous:
            (previous / "partial").unlink(missing_ok=True)
            raise PermissionError("in use")
        original_rmtree(path, ignore_errors=ignore_errors)

    def command(args: list[str]) -> bool:
        if args[:2] == ["plugin", "add"]:
            previous.mkdir()
            (previous / "partial").write_text("written by failed add", encoding="utf-8")
            return False
        return True

    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2")])
    monkeypatch.setattr(install_codex_plugins.shutil, "rmtree", rmtree)
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    with caplog.at_level("WARNING"):
        install_codex_plugins.run()
    assert "plugin addと旧cacheの復旧に失敗" in caplog.text
    assert not (previous / "marker").exists()

    monkeypatch.setattr(install_codex_plugins.shutil, "rmtree", original_rmtree)
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success([]))
    install_codex_plugins.run()

    assert (previous / "marker").read_text(encoding="utf-8") == "1.2.1"
    assert not (previous / "partial").exists()
    assert not _saved_root().exists()


def _update_with_partially_removed_copy(plugin_env: Path, monkeypatch: pytest.MonkeyPatch, *, add_succeeds: bool) -> Path:
    """Windowsでは使用中のファイルを含むディレクトリを移動も削除もできず、削除は使用中でないファイルだけを消して止まる。
    pyfltr: allow-comment(外部制約)
    """
    locked = _cache() / "1.2.1"
    (locked / "skills/coding").mkdir(parents=True)
    (locked / "skills/coding/SKILL.md").write_text("skill", encoding="utf-8")
    (locked / "marker").write_text("1.2.1", encoding="utf-8")
    (locked / "in-use.pyd").write_text("loaded", encoding="utf-8")
    (_cache() / "1.2.2").mkdir()
    (_cache() / "1.2.2/marker").write_text("1.2.2", encoding="utf-8")
    original_rename = Path.rename
    original_rmtree = shutil.rmtree

    def rename(self: Path, target: Path) -> Path:
        if self == locked:
            raise PermissionError("in use")
        return original_rename(self, target)

    def rmtree(path: Any, ignore_errors: bool = False) -> None:
        if Path(path) != locked:
            original_rmtree(path, ignore_errors=ignore_errors)
            return
        for item in sorted(locked.rglob("*"), reverse=True):
            if item.is_dir():
                item.rmdir()
            elif item.name != "in-use.pyd":
                item.unlink()
        raise PermissionError("in use")

    current: dict[str, Any] = {"version": "1.2.2", "enabled": True}

    def command(args: list[str]) -> bool:
        if args[:2] != ["plugin", "add"]:
            return True
        for path in list(_cache().iterdir()):
            if path.name != "1.2.3":
                with contextlib.suppress(OSError):
                    shutil.rmtree(path)

        (locked / "in-use.pyd").write_text("still loaded", encoding="utf-8")
        if add_succeeds:
            current.update(version="1.2.3")
        return add_succeeds

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(install_codex_plugins.shutil, "rmtree", rmtree)
    monkeypatch.setattr(
        install_codex_plugins,
        "_codex_json",
        lambda args: _local_marketplace(plugin_env) if args[1] == "marketplace" else _installed_state(**current),
    )
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    install_codex_plugins.run()
    return locked


def _assert_completed(locked: Path) -> None:
    assert (locked / "marker").read_text(encoding="utf-8") == "1.2.1"
    assert (locked / "skills/coding/SKILL.md").read_text(encoding="utf-8") == "skill"
    assert (locked / "in-use.pyd").read_text(encoding="utf-8") == "still loaded"
    assert (_cache() / "1.2.2/marker").read_text(encoding="utf-8") == "1.2.2"
    assert not _saved_root().exists()


@pytest.mark.parametrize("add_succeeds", [True, False])
def test_copied_version_partially_removed_by_cli_is_completed(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, add_succeeds: bool
) -> None:
    _assert_completed(_update_with_partially_removed_copy(plugin_env, monkeypatch, add_succeeds=add_succeeds))


def test_interrupted_completion_is_finished_by_next_run(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    original_copy2 = shutil.copy2

    def copy2(source: Any, destination: Any, *, follow_symlinks: bool = True) -> Any:
        if Path(source).name == "SKILL.md":
            raise OSError("injected copy failure")
        return original_copy2(source, destination, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(install_codex_plugins.shutil, "copy2", copy2)
    with caplog.at_level("WARNING"):
        locked = _update_with_partially_removed_copy(plugin_env, monkeypatch, add_succeeds=True)
    assert "旧cache復旧に失敗" in caplog.text
    assert not (locked / "skills/coding/SKILL.md").exists()

    monkeypatch.setattr(install_codex_plugins.shutil, "copy2", original_copy2)
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success([]))
    install_codex_plugins.run()

    _assert_completed(locked)


def test_disabled_plugin_still_recovers_saved_versions(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = _saved_root() / "ak110-dotfiles/agent-toolkit/1.2.1"
    saved.mkdir(parents=True)
    (saved / "marker").write_text("1.2.1", encoding="utf-8")
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2", enabled=False)])
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    install_codex_plugins.run()

    assert (_cache() / "1.2.1/marker").read_text(encoding="utf-8") == "1.2.1"
    assert not _saved_root().exists()
    assert ["plugin", "add", "agent-toolkit@ak110-dotfiles"] not in calls


def test_interrupted_restore_leftovers_are_cleaned_by_next_run(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = _saved_root() / "ak110-dotfiles/agent-toolkit"
    saved.mkdir(parents=True)
    (saved / "1.2.0~replace").touch()
    (saved / "1.2.1").mkdir()
    (saved / "1.2.1/marker").write_text("1.2.1", encoding="utf-8")
    for version in ("1.2.0", "1.2.1", "1.2.1~restoring"):
        (_cache() / version).mkdir(parents=True)
        (_cache() / version / "marker").write_text(version, encoding="utf-8")
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success([]))

    install_codex_plugins.run()

    assert {path.name for path in _cache().iterdir()} == {"1.2.0", "1.2.1", "1.2.3"}
    assert not _saved_root().exists()


def test_post_install_verification_failure_keeps_legacy_link(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    destination = _legacy_link(plugin_env)
    calls: list[list[str]] = []
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), {"installed": []}, None])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    with caplog.at_level("WARNING"):
        outcome = install_codex_plugins.run()

    assert outcome.failure is None
    assert "更新後の状態が期待値と一致しない" in caplog.text

    assert destination.is_symlink()
    assert ["plugin", "add", "agent-toolkit@ak110-dotfiles"] in calls


def test_legacy_removal_failure_does_not_restore_links(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination = _legacy_link(plugin_env)
    state = _installed_state()
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), state])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success([]))
    original_remove = install_codex_plugins._remove_legacy_links

    def remove_then_fail(root: Path) -> bool:
        original_remove(root)
        raise OSError("injected legacy removal failure")

    monkeypatch.setattr(install_codex_plugins, "_remove_legacy_links", remove_then_fail)

    with pytest.raises(OSError, match="injected legacy removal failure"):
        install_codex_plugins.run()

    assert not destination.exists()


def test_removes_broken_legacy_link_and_keeps_unrelated_entries(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = _broken_legacy_link(plugin_env)
    unrelated_source = plugin_env / "unrelated"
    unrelated_source.mkdir()
    unrelated = install_codex_plugins.CODEX_HOME / "skills/unrelated"
    unrelated.symlink_to(unrelated_source, target_is_directory=True)
    regular = install_codex_plugins.CODEX_HOME / "skills/regular"
    regular.mkdir(parents=True)
    state = _installed_state()
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), state])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success([]))

    outcome = install_codex_plugins.run()

    assert outcome.changed is True
    assert not expected.exists()
    assert unrelated.is_symlink()
    assert regular.is_dir()


def test_codex_home_environment_controls_legacy_cleanup(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = plugin_env.parent / "custom-codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    source = plugin_env / f"{_TOOLKIT_PREFIX}/skills/coding"
    source.mkdir(parents=True)
    destination = codex_home / "skills/coding"
    destination.parent.mkdir(parents=True)
    destination.symlink_to(source, target_is_directory=True)
    state = _installed_state()
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), state])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success([]))

    outcome = install_codex_plugins.run()

    assert outcome.changed is True
    assert not destination.exists()


def test_rejects_mismatched_marketplace_root(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        install_codex_plugins,
        "_codex_json",
        lambda _: {"marketplaces": [{"name": "ak110-dotfiles", "root": str(plugin_env / "other")}]},
    )

    outcome = install_codex_plugins.run()

    assert outcome.changed is False
    assert not outcome.notices


def test_marketplace_local_origin_is_distinct_from_cached_root(plugin_env: Path) -> None:
    data = {
        "marketplaces": [
            {
                "name": "ak110-dotfiles",
                "root": str(plugin_env / "cached"),
                "marketplaceSource": {"sourceType": "local", "source": str(plugin_env)},
            }
        ]
    }
    assert install_codex_plugins._marketplace_root(data, "ak110-dotfiles") == plugin_env.resolve()


def test_migrates_codex_git_copy_to_local_marketplace(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _git_marketplace_config()
    _set_json_responses(monkeypatch, [{"marketplaces": [{"name": "ak110-dotfiles", "root": str(cache)}]}, _installed_state()])
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))
    assert install_codex_plugins.run().changed
    assert calls[:2] == [
        ["plugin", "marketplace", "remove", "ak110-dotfiles"],
        ["plugin", "marketplace", "add", str(plugin_env)],
    ]


@pytest.mark.parametrize("remove_success", [True, False])
def test_marketplace_migration_failure_preserves_recoverable_source(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, remove_success: bool
) -> None:
    cache = _git_marketplace_config()
    calls: list[list[str]] = []
    responses = iter([True, False, True] if remove_success else [False])

    def command(argv: list[str]) -> bool:
        calls.append(argv)
        return next(responses)

    monkeypatch.setattr(install_codex_plugins, "_command", command)
    with pytest.raises(RuntimeError, match="復元済み" if remove_success else "変更できなかった"):
        install_codex_plugins._migrate_cached_marketplace(plugin_env, "ak110-dotfiles", cache)
    if remove_success:
        assert calls[-1] == [
            "plugin",
            "marketplace",
            "add",
            "https://github.com/ak110/dotfiles.git",
            "--ref",
            "master",
            "--sparse",
            ".agents",
            "--sparse",
            "agent-toolkit-codex",
        ]
    else:
        assert len(calls) == 1


def test_removes_installed_unused_plugin_and_returns_notice(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unused_state = {
        "installed": [
            {"pluginId": "compact-plus@compact-plus", "version": "1.3.2", "enabled": True},
            *cast("list[dict[str, object]]", _installed_state()["installed"]),
        ]
    }
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_UNUSED_PLUGINS", ("compact-plus@compact-plus",))
    monkeypatch.setattr(
        codex_processes,
        "codex_processes",
        lambda: (codex_processes.CodexProcess(4321, "codex app-server --managed-daemon", "managed-daemon"),),
    )
    _set_json_responses(monkeypatch, [unused_state, _local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    outcome = install_codex_plugins.run()

    assert outcome.changed is True
    assert ["plugin", "remove", "compact-plus@compact-plus"] in calls
    assert [notice.command for notice in outcome.notices] == ["/hooks", "codex-daemon-restart"]


def test_running_codex_session_defers_unused_plugin_removal(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unused_state = {
        "installed": [
            {"pluginId": "compact-plus@compact-plus", "version": "1.3.2", "enabled": True},
            *cast("list[dict[str, object]]", _installed_state()["installed"]),
        ]
    }
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_UNUSED_PLUGINS", ("compact-plus@compact-plus",))
    monkeypatch.setattr(
        codex_processes, "codex_processes", lambda: (codex_processes.CodexProcess(4321, "codex (pid 4321)", "session"),)
    )
    _set_json_responses(monkeypatch, [unused_state, _local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    outcome = install_codex_plugins.run()

    assert ["plugin", "remove", "compact-plus@compact-plus"] not in calls
    assert outcome.deferred is True
    assert [notice for notice in outcome.notices if "compact-plus@compact-plus" in notice.message and "延期" in notice.message]


def test_skips_uninstalled_unused_plugin(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_UNUSED_PLUGINS", ("compact-plus@compact-plus",))
    _set_json_responses(monkeypatch, [{"installed": []}, _local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    outcome = install_codex_plugins.run()

    assert outcome.changed is False
    assert [notice.command for notice in outcome.notices] == ["/hooks"]
    assert ["plugin", "remove", "compact-plus@compact-plus"] not in calls


def test_skips_unused_plugin_when_list_fails(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_UNUSED_PLUGINS", ("compact-plus@compact-plus",))
    _set_json_responses(monkeypatch, [None, _local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    outcome = install_codex_plugins.run()

    assert outcome.changed is False
    assert [notice.command for notice in outcome.notices] == ["/hooks"]
    assert ["plugin", "remove", "compact-plus@compact-plus"] not in calls


def test_continues_when_unused_plugin_remove_fails(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    unused_state = {
        "installed": [
            {"pluginId": "compact-plus@compact-plus", "version": "1.3.2", "enabled": True},
            *cast("list[dict[str, object]]", _installed_state()["installed"]),
        ]
    }
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_UNUSED_PLUGINS", ("compact-plus@compact-plus",))
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    _set_json_responses(monkeypatch, [unused_state, _local_marketplace(plugin_env), unused_state])

    def command(args: list[str]) -> bool:
        calls.append(args)
        return args != ["plugin", "remove", "compact-plus@compact-plus"]

    monkeypatch.setattr(install_codex_plugins, "_command", command)

    outcome = install_codex_plugins.run()

    assert outcome.changed is False
    assert [notice.command for notice in outcome.notices] == ["/hooks"]
    assert ["plugin", "remove", "compact-plus@compact-plus"] in calls
    assert "plugin除去に失敗したため続行" in caplog.text
    assert "原因の解消後にupdate-dotfilesを再実行" in caplog.text
    assert "codex plugin remove" not in caplog.text


def test_windows_junction_detection_and_removal_use_rmdir() -> None:
    class JunctionPath:
        def __init__(self) -> None:
            self.removed = False

        def is_symlink(self) -> bool:
            return False

        def is_junction(self) -> bool:
            return True

        def rmdir(self) -> None:
            self.removed = True

    junction = JunctionPath()
    path = cast("Path", junction)

    assert common.is_link_like(path) is True
    common.remove_link_like(path)
    assert junction.removed is True


__all__ = ["plugin_env_fixture"]
