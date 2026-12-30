import datetime
import json
import os
import pathlib
import shutil

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import plugin_copy_sweep, plugin_root
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import plugin_environment, plugin_root_leases, state_paths
from agent_toolkit._testing.plugin_root_support import forget_own_use

pytestmark = pytest.mark.usefixtures("own_process_tree")


def _source(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "checkout" / "agent-toolkit"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin/plugin.json").write_text(
        json.dumps({"name": "agent-toolkit", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (root / "content.py").write_text("value = 1\n", encoding="utf-8")
    return root


def test_independent_checkout_retains_each_new_dirty_input_and_reuses_held_child(tmp_path):
    source = _source(tmp_path)
    assert plugin_root.resolve_stable_plugin_root(source) == source
    first = plugin_root.resolve_stable_plugin_root(source, independent=True)
    (source / "content.py").write_text("value = 2\n", encoding="utf-8")
    second = plugin_root.resolve_stable_plugin_root(source, independent=True)
    assert first != second != source
    assert (first / "content.py").read_text(encoding="utf-8") == "value = 1\n"
    assert (second / "content.py").read_text(encoding="utf-8") == "value = 2\n"
    assert plugin_root.resolve_stable_plugin_root(first, independent=True) == first
    shutil.rmtree(source)
    assert (second / "content.py").is_file()
    with plugin_root_leases.plugin_root_lock(first.parent):
        assert plugin_root_leases.plugin_root_in_use(first.parent)


@pytest.mark.parametrize("changed_during_copy", [False, True])
def test_new_copy_reads_destination_only_when_source_changed_during_copy(tmp_path, monkeypatch, changed_during_copy):
    source = _source(tmp_path)
    digested: list[pathlib.Path] = []
    original_digest = plugin_root.service_distribution.content_digest
    original_copytree = shutil.copytree

    def digest(root: pathlib.Path) -> str:
        digested.append(root.resolve())
        return original_digest(root)

    depth = 0

    def copytree(*args, **kwargs):
        nonlocal depth
        depth += 1
        try:
            result = original_copytree(*args, **kwargs)
        finally:
            depth -= 1
        if changed_during_copy and depth == 0:
            (source / "content.py").write_text("value = 2\n", encoding="utf-8")
        return result

    monkeypatch.setattr(plugin_root.service_distribution, "content_digest", digest)
    monkeypatch.setattr(plugin_root.shutil, "copytree", copytree)
    copy = plugin_root.resolve_stable_plugin_root(source, independent=True)

    marker = json.loads((copy.parent / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER).read_text(encoding="utf-8"))
    assert marker["digest"] == original_digest(copy)
    assert (copy.resolve() in digested) is changed_during_copy
    monkeypatch.setattr(plugin_root.shutil, "copytree", original_copytree)
    reused = plugin_root.resolve_stable_plugin_root(source, independent=True)
    assert (reused == copy) is not changed_during_copy


def test_copy_leaves_out_what_the_content_digest_ignores(tmp_path):
    source = _source(tmp_path)
    for name in (".pytest_cache", ".ruff_cache", "node_modules", "__pycache__"):
        (source / name).mkdir()
        (source / name / "cached").write_text("generated\n", encoding="utf-8")
    (source / "agent_toolkit" / ".ruff_cache").mkdir(parents=True)

    copy = plugin_root.resolve_stable_plugin_root(source, independent=True)

    assert sorted(path.name for path in copy.iterdir()) == [".claude-plugin", "agent_toolkit", "content.py"]
    assert not (copy / "agent_toolkit" / ".ruff_cache").exists()
    marker = json.loads((copy.parent / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER).read_text(encoding="utf-8"))
    assert marker["digest"] == plugin_root.service_distribution.content_digest(copy)


def test_independent_copy_failure_never_falls_back_to_source(tmp_path, monkeypatch):
    source = _source(tmp_path)

    def fail(*_args, **_kwargs):
        raise OSError("保持先へ保存できない")

    monkeypatch.setattr(plugin_root.shutil, "copytree", fail)
    with pytest.raises(OSError, match="保持先"):
        plugin_root.resolve_stable_plugin_root(source, independent=True)
    assert source.is_dir()


def test_released_root_is_reused_and_kept_until_expiry(tmp_path, monkeypatch):
    source = _source(tmp_path)
    monkeypatch.setattr(plugin_root_leases.psutil, "process_iter", lambda: [])
    first = plugin_root.resolve_stable_plugin_root(source, independent=True)
    forget_own_use(first)
    assert plugin_root.resolve_stable_plugin_root(source, independent=True) == first
    forget_own_use(first)
    assert (first / "content.py").is_file()
    now = datetime.datetime.now(datetime.UTC)
    assert not managed_temp.sweep_managed_temp(now=now + datetime.timedelta(hours=23), force=True).deleted
    assert first.parent in managed_temp.sweep_managed_temp(now=now + datetime.timedelta(hours=25), force=True).deleted
    plugin_root_leases.sweep_plugin_root_records()
    assert not list((state_paths.state_dir() / "plugin-root-leases").glob("*.json"))


def _age_tree(area: pathlib.Path, seconds_ago: float) -> None:
    stamp = datetime.datetime.now(datetime.UTC).timestamp() - seconds_ago
    for path in [*area.rglob("*"), area]:
        os.utime(path, (stamp, stamp), follow_symlinks=False)


@pytest.mark.parametrize("used", [True, False])
def test_cli_launch_from_copy_counts_as_last_use(tmp_path, monkeypatch, used):
    source = _source(tmp_path)
    monkeypatch.setattr(plugin_root_leases.psutil, "process_iter", lambda: [])
    copy = plugin_root.resolve_stable_plugin_root(source, independent=True)
    forget_own_use(copy)
    _age_tree(copy.parent, 2 * 24 * 60 * 60)
    if used:
        atk.mark_plugin_copy_use(copy)
    deleted = managed_temp.sweep_managed_temp(now=datetime.datetime.now(datetime.UTC), force=True).deleted
    assert (copy.parent in deleted) is not used
    assert copy.is_dir() is used


def test_a_new_copy_removes_the_expired_copies_nobody_uses(tmp_path, monkeypatch):
    source = _source(tmp_path)
    monkeypatch.setattr(plugin_root_leases.psutil, "process_iter", lambda: [])
    spawned = []
    monkeypatch.setattr(plugin_root.steward, "spawn", lambda module, **_options: spawned.append(module))
    hours = {"expired": 25, "recent": 23, "in-use": 25}
    copies: dict[str, pathlib.Path] = {}
    for name in hours:
        (source / "content.py").write_text(name, encoding="utf-8")
        copies[name] = plugin_root.resolve_stable_plugin_root(source, independent=True)
        if name != "in-use":
            forget_own_use(copies[name])
        assert not spawned, "期限を過ぎた複製がないのに削除を始めた"
    for name, copy in copies.items():
        _age_tree(copy.parent, hours[name] * 60 * 60)

    (source / "content.py").write_text("recent", encoding="utf-8")
    assert plugin_root.resolve_stable_plugin_root(source, independent=True) == copies["recent"]
    assert not spawned, "既にある複製を使っただけで削除を始めた"
    _age_tree(copies["recent"].parent, 23 * 60 * 60)

    (source / "content.py").write_text("new", encoding="utf-8")
    new = plugin_root.resolve_stable_plugin_root(source, independent=True)
    assert spawned == ["plugin_copy_sweep"]
    assert copies["expired"].is_dir(), "起動の中で削除を待った"
    assert plugin_copy_sweep.main() == 0
    assert not copies["expired"].parent.exists()
    assert all(root.is_dir() for root in (copies["recent"], copies["in-use"], new))


def test_cli_entry_marks_the_copy_it_runs_from(tmp_path, monkeypatch):
    source = _source(tmp_path)
    monkeypatch.setattr(plugin_root_leases.psutil, "process_iter", lambda: [])
    copy = plugin_root.resolve_stable_plugin_root(source, independent=True)
    marker = copy.parent / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER
    os.utime(marker, (0, 0))
    monkeypatch.setattr(atk, "__file__", str(copy / "agent_toolkit" / "atk.py"))
    monkeypatch.setattr(atk, "main", lambda: None)
    with pytest.raises(SystemExit):
        atk._run_cli()  # noqa: SLF001
    assert marker.stat().st_mtime > 0


def test_cli_launch_outside_copy_does_not_touch_anything(tmp_path):
    source = _source(tmp_path)
    before = sorted(path.stat().st_mtime_ns for path in source.parent.rglob("*"))
    atk.mark_plugin_copy_use(source)
    assert sorted(path.stat().st_mtime_ns for path in source.parent.rglob("*")) == before
    assert not (source.parent / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER).exists()


def test_checkout_resolution_does_not_write_capability_record(tmp_path):
    source = _source(tmp_path)
    for _ in range(3):
        assert plugin_root.resolve_stable_plugin_root(source) == source
    assert not list((state_paths.state_dir() / "plugin-root-leases").glob("*.json"))


def test_independent_versioned_source_reuses_the_held_copy(tmp_path):
    checkout = _source(tmp_path)
    source = checkout.rename(checkout.parent / "1.0.0")
    first = plugin_root.resolve_stable_plugin_root(source, independent=True)
    second = plugin_root.resolve_stable_plugin_root(source, independent=True)
    assert first == second and first != source
    with plugin_root_leases.plugin_root_lock(first.parent):
        assert plugin_root_leases.plugin_root_in_use(first.parent)


def test_independent_copy_leaves_the_launch_uv_cache_behind(tmp_path):
    source = _source(tmp_path).rename(tmp_path / "checkout" / "1.0.0")
    cache = source / plugin_environment.LAUNCH_UV_CACHE
    cache.mkdir()
    (cache / "entry").write_text("cached", encoding="utf-8")
    copied = plugin_root.resolve_stable_plugin_root(source, independent=True)
    assert copied != source and (copied / "content.py").is_file()
    assert not (copied / plugin_environment.LAUNCH_UV_CACHE).exists()


@pytest.mark.parametrize("entry", ["launcher", "service"])
def test_unregistered_service_start_protects_shared_root(tmp_path, monkeypatch, entry):
    root = plugin_root.resolve_stable_plugin_root(_source(tmp_path), independent=True)
    own = plugin_root_leases.psutil.Process()

    class StartingService:
        pid = 123

        def cmdline(self):
            if entry == "launcher":
                return [
                    "python",
                    str(root / "scripts/launch.py"),
                    "--agents-service",
                    "agent_toolkit/_agents_server/service.py",
                ]
            return ["python", str(root / "agent_toolkit/_agents_server/service.py")]

        def username(self):
            return own.username()

        def status(self):
            return plugin_root_leases.psutil.STATUS_RUNNING

        def create_time(self):
            return 1.0

    monkeypatch.setattr(plugin_root_leases, "_current_processes", lambda: [StartingService()])
    monkeypatch.setattr(plugin_root_leases.process_identity, "start_id", lambda _process: None)
    forget_own_use(root)
    future = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)
    managed_temp.sweep_managed_temp(now=future)
    assert root.is_dir()


def test_daily_sweep_reclaims_shared_root_despite_processes_of_unreadable_owner(tmp_path, monkeypatch):
    root = plugin_root.resolve_stable_plugin_root(_source(tmp_path), independent=True)
    forget_own_use(root)

    class SystemProcess:
        pid = 123

        def cmdline(self):
            raise plugin_root_leases.psutil.AccessDenied(self.pid)

        def username(self):
            raise plugin_root_leases.psutil.AccessDenied(self.pid)

        def status(self):
            return plugin_root_leases.psutil.STATUS_RUNNING

    monkeypatch.setattr(plugin_root_leases, "_current_processes", lambda: [SystemProcess()])
    future = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)
    managed_temp.sweep_managed_temp(now=future)
    assert not root.parent.exists()


def test_lease_keeps_expired_shared_root_until_its_process_releases_it(tmp_path):
    root = plugin_root.resolve_stable_plugin_root(_source(tmp_path), independent=True)
    future = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)
    managed_temp.sweep_managed_temp(now=future)
    assert root.is_dir()
    forget_own_use(root)
    managed_temp.sweep_managed_temp(now=future + datetime.timedelta(days=2))
    assert not root.parent.exists()


def test_service_start_reservation_keeps_shared_root_until_the_child_registers(tmp_path, monkeypatch):
    root = plugin_root.resolve_stable_plugin_root(_source(tmp_path), independent=True)
    forget_own_use(root)

    class ElevatedChild:
        pid = 123

        def cmdline(self):
            raise plugin_root_leases.psutil.AccessDenied(self.pid)

        def username(self):
            raise plugin_root_leases.psutil.AccessDenied(self.pid)

        def status(self):
            return plugin_root_leases.psutil.STATUS_RUNNING

    monkeypatch.setattr(plugin_root_leases, "_current_processes", lambda: [ElevatedChild()])
    (plugin_root_leases._directory() / f"{plugin_root_leases._key(root.parent)}.start").touch()
    future = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)
    managed_temp.sweep_managed_temp(now=future)
    assert root.is_dir()

    monkeypatch.setattr(plugin_root_leases, "START_RESERVATION_SECONDS", 0)
    managed_temp.sweep_managed_temp(now=future + datetime.timedelta(days=2))
    assert not root.parent.exists()
    assert not list((state_paths.state_dir() / "plugin-root-leases").glob("*.start"))
