import contextlib
import json
import os
import shutil
import sys
import time
import types
from collections.abc import Callable
from pathlib import Path

import psutil
import pytest

from pytools._internal import claude_marketplace, claude_plugin_references, common, log_format, prune_claude_plugin_cache

from ._test_helpers import ResidentProcesses

_DAY = 86400
_REAL_SCAN = claude_plugin_references.scan


@pytest.fixture(autouse=True)
def _no_running_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_plugin_references, "scan", lambda: ())


@pytest.fixture(name="plugins_root")
def _plugins_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "plugins"
    (root / "cache").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    return root


def _write_installed(plugins_root: Path, install_paths: dict[str, list[Path]]) -> None:
    data = {
        "version": 2,
        "plugins": {
            key: [{"scope": "user", "installPath": str(path), "version": path.name} for path in paths]
            for key, paths in install_paths.items()
        },
    }
    (plugins_root / "installed_plugins.json").write_text(json.dumps(data), encoding="utf-8")


def _make_version(
    plugins_root: Path, marketplace: str, name: str, version: str, days_ago: float, *, manifest: bool = True
) -> Path:
    version_dir = plugins_root / "cache" / marketplace / name / version
    (version_dir / ".venv").mkdir(parents=True)
    installed_at = time.time() - days_ago * _DAY
    if manifest:
        manifest_path = version_dir / ".claude-plugin" / "plugin.json"
        manifest_path.parent.mkdir()
        manifest_path.write_text("{}", encoding="utf-8")
        os.utime(manifest_path, (installed_at, installed_at))
    else:
        os.utime(version_dir, (installed_at, installed_at))
    return version_dir


def _age_records(plugin_dir: Path) -> None:
    long_ago = time.time() - 8 * _DAY
    for record in plugin_dir.glob("*/.dotfiles-retired-holders.json"):
        os.utime(record, (long_ago, long_ago))


def _fill_recent_versions(plugins_root: Path, marketplace: str = "mkt") -> None:
    _make_version(plugins_root, marketplace, "tool", "10", 0.2)
    _make_version(plugins_root, marketplace, "tool", "11", 0.1)


def test_keeps_current_and_three_most_recent_installs(plugins_root: Path) -> None:
    current = _make_version(plugins_root, "mkt", "tool", "1.0.0", 6)
    old = _make_version(plugins_root, "mkt", "tool", "1.1.0", 5)
    recent = [_make_version(plugins_root, "mkt", "tool", str(index), 4 - index) for index in range(3)]
    _write_installed(plugins_root, {"tool@mkt": [current]})

    assert prune_claude_plugin_cache.run().changed is True

    assert not old.exists()
    assert all(path.is_dir() for path in [current, *recent])


@pytest.mark.skipif(sys.platform != "linux", reason="実行名をシンボリックリンクで与える常駐プロセスはLinuxで起動する")
def test_unread_copies_of_directory_marketplace_go_days_after_running_claude_exits(
    plugins_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_marketplace, "is_directory_type_registered", lambda: True)
    copies = [_make_version(plugins_root, "ak110-dotfiles", "tool", str(index), index) for index in range(3)]
    other = _make_version(plugins_root, "github", "tool", "1", 1)
    _write_installed(plugins_root, {"tool@ak110-dotfiles": [copies[0]], "tool@github": [other]})
    monkeypatch.setattr(claude_plugin_references, "scan", _REAL_SCAN)

    with ResidentProcesses(tmp_path, monkeypatch) as residents:
        running = residents.start("claude")
        assert not prune_claude_plugin_cache.run().changed
        assert all(copy.is_dir() for copy in copies)
        residents.stop(running)
        residents.start("claude")
        assert not prune_claude_plugin_cache.run().changed
        assert all(copy.is_dir() for copy in copies)
        _age_records(copies[0].parent)
        assert prune_claude_plugin_cache.run().changed
        assert not copies[0].parent.exists()
        assert not prune_claude_plugin_cache.run().changed

    assert other.is_dir()


def test_keeps_versions_registered_under_the_opposite_name(plugins_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _make_version(plugins_root, "mkt", "first", "1", 30)
    second = _make_version(plugins_root, "mkt", "second", "1", 30)
    markers = [path / ".dotfiles-retired-holders.json" for path in (first, second)]
    for marker in markers:
        marker.write_text("{}", encoding="utf-8")
    _write_installed(plugins_root, {"first@mkt": [second], "second@mkt": [first]})
    locked = []
    cache_lock = claude_plugin_references.cache_lock

    def record_lock(path: Path):
        locked.append(path.resolve())
        return cache_lock(path)

    monkeypatch.setattr(claude_plugin_references, "cache_lock", record_lock)

    assert not prune_claude_plugin_cache.run().changed
    assert locked == [first.parent.resolve(), second.parent.resolve()]
    assert all(marker.is_file() for marker in markers)


def test_keeps_mismatched_version_when_its_own_plugin_has_a_current_version(plugins_root: Path) -> None:
    mismatched = _make_version(plugins_root, "mkt", "tool", "0", 30)
    removable = _make_version(plugins_root, "mkt", "tool", "1", 20)
    _make_version(plugins_root, "mkt", "tool", "2", 10)
    _make_version(plugins_root, "mkt", "tool", "3", 5)
    current = _make_version(plugins_root, "mkt", "tool", "4", 2)
    marker = mismatched / ".dotfiles-retired-holders.json"
    marker.write_text("{}", encoding="utf-8")
    _write_installed(plugins_root, {"other@mkt": [mismatched], "tool@mkt": [current]})

    assert prune_claude_plugin_cache.run().changed
    assert not removable.exists()
    assert marker.is_file()


def test_keeps_newest_non_current_version_without_successor(plugins_root: Path) -> None:
    current = _make_version(plugins_root, "mkt", "tool", "1.0.0", 30)
    newest = _make_version(plugins_root, "mkt", "tool", "2.0.0", 20)
    _write_installed(plugins_root, {"tool@mkt": [current]})

    assert prune_claude_plugin_cache.run().changed is False

    assert current.is_dir()
    assert newest.is_dir()


def test_ignores_plugins_missing_from_installed_list(plugins_root: Path) -> None:
    other_old = _make_version(plugins_root, "mkt", "other", "1.0.0", 30)
    _make_version(plugins_root, "mkt", "other", "2.0.0", 20)
    current = _make_version(plugins_root, "mkt", "tool", "1.0.0", 3)
    _write_installed(plugins_root, {"tool@mkt": [current]})

    assert prune_claude_plugin_cache.run().changed is False

    assert other_old.is_dir()


def test_does_not_follow_or_remove_symlinked_versions(plugins_root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / ".claude-plugin").mkdir(parents=True)
    manifest = outside / ".claude-plugin" / "plugin.json"
    manifest.write_text("{}", encoding="utf-8")
    long_ago = time.time() - 40 * _DAY
    os.utime(manifest, (long_ago, long_ago))
    link = plugins_root / "cache" / "mkt" / "tool" / "0.9.0"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)
    _make_version(plugins_root, "mkt", "tool", "1.0.0", 30)
    current = _make_version(plugins_root, "mkt", "tool", "2.0.0", 20)
    _write_installed(plugins_root, {"tool@mkt": [current]})

    prune_claude_plugin_cache.run()

    assert link.is_symlink()
    assert manifest.is_file()


def test_uses_directory_mtime_when_manifest_is_missing(plugins_root: Path) -> None:
    incomplete = _make_version(plugins_root, "mkt", "tool", "0.1.0", 40, manifest=False)
    current = _make_version(plugins_root, "mkt", "tool", "1.0.0", 30)
    _write_installed(plugins_root, {"tool@mkt": [current]})
    _fill_recent_versions(plugins_root)

    assert prune_claude_plugin_cache.run().changed is True

    assert not incomplete.exists()
    assert current.is_dir()


@pytest.mark.parametrize("content", [None, b"\xff", b"{broken", b'{"version": 2, "plugins": []}'])
def test_does_nothing_when_installed_list_is_unavailable(plugins_root: Path, content: bytes | None) -> None:
    old = _make_version(plugins_root, "mkt", "tool", "1.0.0", 30)
    _make_version(plugins_root, "mkt", "tool", "2.0.0", 20)
    if content is not None:
        (plugins_root / "installed_plugins.json").write_bytes(content)

    assert prune_claude_plugin_cache.run().changed is False

    assert old.is_dir()


def test_repeated_runs_keep_current_and_recently_superseded_versions(plugins_root: Path) -> None:
    recent = _make_version(plugins_root, "mkt", "tool", "1.0.0", 6)
    current = _make_version(plugins_root, "mkt", "tool", "1.1.0", 5)
    _write_installed(plugins_root, {"tool@mkt": [current]})

    for _ in range(2):
        prune_claude_plugin_cache.run()
        assert recent.is_dir()
        assert current.is_dir()


def test_orders_versions_by_install_time_not_by_name(plugins_root: Path) -> None:
    older = _make_version(plugins_root, "official", "tool", "ffff000", 30)
    current = _make_version(plugins_root, "official", "tool", "0000aaa", 20)
    _write_installed(plugins_root, {"tool@official": [current]})
    _fill_recent_versions(plugins_root, "official")

    assert prune_claude_plugin_cache.run().changed is True

    assert not older.exists()
    assert current.is_dir()


@pytest.mark.skipif(sys.platform != "linux", reason="実行名をシンボリックリンクで与える常駐プロセスはLinuxで起動する")
@pytest.mark.parametrize("reference", ["cwd", "plugin-root-env"])
def test_keeps_old_version_while_a_process_refers_to_it(
    plugins_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reference: str
) -> None:
    monkeypatch.setattr(claude_plugin_references, "scan", _REAL_SCAN)
    old = _make_version(plugins_root, "mkt", "tool", "1.0.0", 30)
    current = _make_version(plugins_root, "mkt", "tool", "2.0.0", 20)
    _write_installed(plugins_root, {"tool@mkt": [current]})
    _fill_recent_versions(plugins_root)
    with ResidentProcesses(tmp_path, monkeypatch) as residents:
        if reference == "cwd":
            residents.start("python3", cwd=old / ".venv")
        else:
            residents.start("python3", env={"CLAUDE_PLUGIN_ROOT": str(old)})
        assert prune_claude_plugin_cache.run().changed is False
        assert old.is_dir()

    assert prune_claude_plugin_cache.run().changed is True
    assert not old.exists()
    assert current.is_dir()


@pytest.mark.skipif(sys.platform != "linux", reason="実行名をシンボリックリンクで与える常駐プロセスはLinuxで起動する")
def test_keeps_old_versions_while_claude_runs_despite_clock_correction(
    plugins_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_plugin_references, "scan", _REAL_SCAN)
    old = _make_version(plugins_root, "mkt", "tool", "1.0.0", 1 / 24)
    current = _make_version(plugins_root, "mkt", "tool", "2.0.0", 0)
    older = _make_version(plugins_root, "mkt", "tool", "0.9.0", 3)
    _write_installed(plugins_root, {"tool@mkt": [current]})
    _make_version(plugins_root, "mkt", "tool", "3", -0.1)
    _make_version(plugins_root, "mkt", "tool", "4", -0.2)
    with ResidentProcesses(tmp_path, monkeypatch) as residents:
        resident = residents.start("claude", cwd=tmp_path)
        started_at = psutil.Process(resident.pid).create_time()

        stale = psutil.Process(resident.pid)
        monkeypatch.setattr(stale, "_create_time", started_at - 10 * _DAY)
        monkeypatch.setattr(stale, "_ident", (resident.pid, started_at - 10 * _DAY))
        monkeypatch.setattr(stale, "_exe", str(older / ".venv" / "claude"))
        monkeypatch.setitem(vars(psutil)["_pmap"], resident.pid, stale)

        scanned = claude_plugin_references.scan()
        assert len(scanned) == 1
        assert all(str(older) not in value for value in scanned[0].values)
        assert prune_claude_plugin_cache.run().changed is False
        assert old.is_dir() and older.is_dir()

        def corrected_create_time(_self, **_kwargs):
            return started_at + 10 * _DAY

        monkeypatch.setattr(psutil.Process, "create_time", corrected_create_time)
        assert prune_claude_plugin_cache.run().changed is False
        assert old.is_dir() and older.is_dir()

        unrelated = residents.start("claude", cwd=tmp_path)
        residents.stop(resident)
        assert prune_claude_plugin_cache.run().changed is True
        assert not old.exists() and not older.exists()
        assert unrelated.poll() is None

    assert prune_claude_plugin_cache.run().changed is False
    assert not old.exists()
    assert not older.exists()
    assert current.is_dir()


@pytest.mark.skipif(sys.platform != "linux", reason="常駐Claudeのプロセス観測はLinuxで行う")
def test_reactivated_version_gets_new_holders(plugins_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_plugin_references, "scan", _REAL_SCAN)
    old = _make_version(plugins_root, "mkt", "tool", "1", 30)
    current = _make_version(plugins_root, "mkt", "tool", "2", 20)
    _write_installed(plugins_root, {"tool@mkt": [current]})
    _fill_recent_versions(plugins_root)
    with ResidentProcesses(tmp_path, monkeypatch) as residents:
        previous = residents.start("claude", cwd=tmp_path)
        assert not prune_claude_plugin_cache.run().changed
        replacement = residents.start("claude", cwd=tmp_path)
        _write_installed(plugins_root, {"tool@mkt": [old]})
        assert not prune_claude_plugin_cache.run().changed
        _write_installed(plugins_root, {"tool@mkt": [current]})
        assert not prune_claude_plugin_cache.run().changed
        residents.stop(previous)
        assert not prune_claude_plugin_cache.run().changed
        assert old.is_dir()
        residents.stop(replacement)
        residents.start("claude", cwd=tmp_path)
        assert prune_claude_plugin_cache.run().changed
        assert not old.exists()


@pytest.mark.parametrize("damaged", [{"pid": None}, {"create_time": float("nan")}, {"start_id": "broken"}])
def test_damaged_holder_keeps_old_version(plugins_root: Path, damaged: dict) -> None:
    old = _make_version(plugins_root, "mkt", "tool", "1", 30)
    current = _make_version(plugins_root, "mkt", "tool", "2", 20)
    _write_installed(plugins_root, {"tool@mkt": [current]})
    _fill_recent_versions(plugins_root)
    holder = {"pid": 2147483647, "create_time": 1.0, "start_id": "linux:00000000-0000-0000-0000-000000000001:1"}
    (old / ".dotfiles-retired-holders.json").write_text(
        json.dumps({"version": 1, "processes": [{**holder, **damaged}]}), encoding="utf-8"
    )
    assert not prune_claude_plugin_cache.run().changed
    assert old.is_dir()


def test_invalidation_cannot_be_overtaken_by_older_snapshot(plugins_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = _make_version(plugins_root, "mkt", "tool", "1", 30)
    current = _make_version(plugins_root, "mkt", "tool", "2", 20)
    _write_installed(plugins_root, {"tool@mkt": [current]})
    _fill_recent_versions(plugins_root)
    previous, replacement = 2147483001, 2147483002
    alive = {previous}
    actor = {"name": "sweep"}
    owner = None
    depth = 0
    deferred: list[Callable[[], None]] = []

    class Blocked(Exception):
        pass

    @contextlib.contextmanager
    def ordered_lock(_directory, **_kwargs):
        nonlocal owner, depth
        if owner not in {None, actor["name"]}:
            raise Blocked
        owner = actor["name"]
        depth += 1
        try:
            yield
        finally:
            depth -= 1
            if depth == 0:
                owner = None
                while deferred:
                    deferred.pop(0)()

    original_process = psutil.Process
    original_start_id = claude_plugin_references.process_identity.start_id

    def process(pid=None, **kwargs):
        if pid not in {previous, replacement}:
            return original_process(pid, **kwargs)
        if pid not in alive:
            raise psutil.NoSuchProcess(pid)
        return types.SimpleNamespace(pid=pid, create_time=lambda: 1.0, status=lambda: psutil.STATUS_RUNNING)

    def start_id(observed, **_kwargs):
        if observed.pid in {previous, replacement}:
            return f"linux:00000000-0000-0000-0000-000000000001:{observed.pid}"
        return original_start_id(observed)

    original_linux_stat = claude_plugin_references.process_identity._linux_stat  # noqa: SLF001

    def linux_stat(pid):
        if pid not in {previous, replacement}:
            return original_linux_stat(pid)
        if pid not in alive:
            raise psutil.NoSuchProcess(pid)
        return b"S", pid

    def scan(**_kwargs):
        return tuple(claude_plugin_references.ReferencingProcess(pid, "Claude", True, (), True) for pid in sorted(alive))

    def activate():
        original_actor = actor["name"]
        actor["name"] = "activate"
        try:
            claude_plugin_references.mark_current(old)
            _write_installed(plugins_root, {"tool@mkt": [old]})
            alive.add(replacement)
        finally:
            actor["name"] = original_actor

    original_write = claude_plugin_references.atomic_file.atomic_write
    attempted = False

    def pause_before_first_write(path, content, **kwargs):
        nonlocal attempted
        if not attempted:
            attempted = True
            try:
                activate()
            except Blocked:
                deferred.append(activate)
        original_write(path, content, **kwargs)

    monkeypatch.setattr(claude_plugin_references, "cache_lock", ordered_lock)
    monkeypatch.setattr(claude_plugin_references, "scan", scan)
    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(claude_plugin_references.process_identity, "start_id", start_id)
    monkeypatch.setattr(claude_plugin_references.process_identity, "_linux_stat", linux_stat)
    monkeypatch.setattr(
        claude_plugin_references.process_identity, "_boot_id", lambda _root: "00000000-0000-0000-0000-000000000001"
    )
    monkeypatch.setattr(claude_plugin_references.atomic_file, "atomic_write", pause_before_first_write)
    assert not prune_claude_plugin_cache.run().changed
    _write_installed(plugins_root, {"tool@mkt": [current]})
    alive.remove(previous)
    assert not prune_claude_plugin_cache.run().changed
    assert old.is_dir()


def test_kept_versions_have_one_screen_summary_and_detailed_saved_reasons(
    plugins_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    old = [_make_version(plugins_root, "mkt", "tool", str(index), 30 - index) for index in range(3)]
    current = _make_version(plugins_root, "mkt", "tool", "current", 20)
    _write_installed(plugins_root, {"tool@mkt": [current]})
    _fill_recent_versions(plugins_root)
    reasons = [f"保持候補 pid {index}が稼働中" for index in range(100, 105)]
    monkeypatch.setattr(claude_plugin_references, "holding_reasons", lambda *_args, **_kwargs: reasons)
    with caplog.at_level("INFO"):
        result = prune_claude_plugin_cache.run()
    screen = [record.getMessage() for record in caplog.records if not log_format.is_log_only(record)]
    details = [record.getMessage() for record in caplog.records if log_format.is_log_only(record)]
    assert not result.changed
    assert all(path.is_dir() for path in [*old, current])
    assert len(screen) == 1 and "3 件" in screen[0]
    assert not any("pid" in message for message in screen)
    assert len(details) == 3
    assert all(all(reason in message for reason in reasons) for message in details)


def _register(path: Path, scope: str, project: Path | str | None = None) -> dict:
    entry = {"scope": scope, "installPath": str(path), "version": path.name}
    return entry if project is None else entry | {"projectPath": str(project)}


def _write_entries(plugins_root: Path, plugins: dict[str, list[dict]]) -> Path:
    path = plugins_root / "installed_plugins.json"
    path.write_text(json.dumps({"version": 2, "plugins": plugins}, indent=2), encoding="utf-8")
    return path


def _registered(plugins_root: Path) -> dict[str, list[dict]]:
    return json.loads((plugins_root / "installed_plugins.json").read_text(encoding="utf-8"))["plugins"]


def test_removes_vanished_projects_and_the_versions_only_they_used(plugins_root: Path, tmp_path: Path) -> None:
    vanished_version = _make_version(plugins_root, "ak110-dotfiles", "tool", "1", 30)
    live_version = _make_version(plugins_root, "ak110-dotfiles", "tool", "2", 20)
    current = _make_version(plugins_root, "ak110-dotfiles", "tool", "3", 10)
    _fill_recent_versions(plugins_root, "ak110-dotfiles")
    live, gone = tmp_path / "live", tmp_path / "removed" / "lane"
    live.mkdir()
    kept = [_register(current, "user"), _register(live_version, "project", live)]
    others = [_register(current, "project", gone)]
    _write_entries(
        plugins_root,
        {
            "tool@ak110-dotfiles": [
                *kept,
                _register(vanished_version, "project", gone),
                _register(vanished_version, "local", gone),
            ],
            "tool@other": others,
        },
    )

    result = prune_claude_plugin_cache.run()

    assert result.changed and result.failure is None
    assert _registered(plugins_root) == {"tool@ak110-dotfiles": kept, "tool@other": others}
    assert not vanished_version.exists()
    assert live_version.is_dir() and current.is_dir()


@pytest.mark.parametrize("error", [PermissionError("denied"), OSError("device not ready")])
def test_keeps_registration_when_project_cannot_be_examined(
    plugins_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    current = _make_version(plugins_root, "ak110-dotfiles", "tool", "1", 1)
    project = tmp_path / "unreadable"
    entries = {"tool@ak110-dotfiles": [_register(current, "project", project)]}
    _write_entries(plugins_root, entries)
    original = Path.stat

    def refuse(self: Path, **kwargs) -> os.stat_result:
        if self == project:
            raise error
        return original(self, **kwargs)

    monkeypatch.setattr(Path, "stat", refuse)
    assert not prune_claude_plugin_cache.run().changed
    assert _registered(plugins_root) == entries


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="ドライブ名はWindowsだけにある")
def test_keeps_registration_on_a_disconnected_drive(plugins_root: Path) -> None:
    drive = next(f"{letter}:\\" for letter in "QRSTUVWXYZ" if not Path(f"{letter}:\\").exists())
    current = _make_version(plugins_root, "ak110-dotfiles", "tool", "1", 1)
    entries = {"tool@ak110-dotfiles": [_register(current, "project", drive + "work")]}
    _write_entries(plugins_root, entries)
    assert not prune_claude_plugin_cache.run().changed
    assert _registered(plugins_root) == entries


def test_registration_added_by_claude_while_saving_survives(
    plugins_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = _make_version(plugins_root, "ak110-dotfiles", "tool", "1", 1)
    gone, added = tmp_path / "gone", tmp_path / "added"
    added.mkdir()
    user, new = _register(current, "user"), _register(current, "project", added)
    vanished = _register(current, "project", gone)
    _write_entries(plugins_root, {"tool@ak110-dotfiles": [user, vanished]})
    original = common.write_settings_hybrid
    raced = False

    def race(*args, **kwargs) -> bool:
        nonlocal raced
        if not raced:
            raced = True
            _write_entries(plugins_root, {"tool@ak110-dotfiles": [user, vanished, new]})
        return original(*args, **kwargs)

    monkeypatch.setattr(common, "write_settings_hybrid", race)
    assert prune_claude_plugin_cache.run().changed
    assert _registered(plugins_root) == {"tool@ak110-dotfiles": [user, new]}


def _retired(plugins_root: Path) -> Path:
    old = _make_version(plugins_root, "mkt", "tool", "1", 30)
    _write_installed(plugins_root, {"tool@mkt": [_make_version(plugins_root, "mkt", "tool", "2", 20)]})
    _fill_recent_versions(plugins_root)
    return old


def test_file_added_during_removal_leaves_no_partial_version(plugins_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = _retired(plugins_root)
    original = shutil.rmtree
    refused: list[OSError] = []

    def write_while_removing(path: Path, ignore_errors: bool = False) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(shutil, "rmtree", original)
            assert not prune_claude_plugin_cache.run().changed
        assert path.is_dir()
        try:
            (old / ".orphaned_at").write_text("1", encoding="utf-8")
        except OSError as error:
            refused.append(error)
        original(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(shutil, "rmtree", write_while_removing)
    result = prune_claude_plugin_cache.run()

    assert result.changed and result.failure is None and len(refused) == 1
    assert not old.exists()
    assert {path.name for path in plugins_root.iterdir()} == {"cache", "installed_plugins.json"}


def test_removal_failure_after_detaching_is_finished_by_the_next_run(
    plugins_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _retired(plugins_root)

    def refuse(path: Path, *_args, **_kwargs) -> None:
        raise OSError(39, "Directory not empty", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", refuse)
        assert prune_claude_plugin_cache.run().failure is None
    assert not old.exists()
    assert len(list((plugins_root / "dotfiles-removing").iterdir())) == 1

    assert prune_claude_plugin_cache.run().failure is None
    assert not (plugins_root / "dotfiles-removing").exists()


def test_version_in_use_is_left_for_the_next_run(plugins_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = _retired(plugins_root)
    original = Path.rename

    def refuse(self: Path, target: Path) -> Path:
        if self == old:
            raise PermissionError("in use")
        return original(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", refuse)
        result = prune_claude_plugin_cache.run()
    assert not result.changed and result.failure is None
    assert (old / ".claude-plugin" / "plugin.json").is_file()

    assert prune_claude_plugin_cache.run().changed
    assert not old.exists()


def test_unresolvable_plugin_keeps_cache_and_continues(plugins_root, monkeypatch, caplog):
    blocked = _make_version(plugins_root, "mkt", "blocked", "1", 6)
    current = _make_version(plugins_root, "mkt", "tool", "4", 0)
    old = _make_version(plugins_root, "mkt", "tool", "1", 6)
    _fill_recent_versions(plugins_root)
    _write_installed(plugins_root, {"blocked@mkt": [blocked], "tool@mkt": [current]})
    resolve = Path.resolve

    def deny_plugin(path, *args, **kwargs):
        if path == blocked.parent:
            raise PermissionError("plugin denied")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", deny_plugin)
    assert prune_claude_plugin_cache.run().changed
    assert "plugin denied" in caplog.text
    assert blocked.is_dir()
    assert not old.exists()
