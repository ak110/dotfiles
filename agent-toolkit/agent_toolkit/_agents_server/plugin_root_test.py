import datetime
import json
import os
import pathlib
import shutil
import sys
import types
import typing

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import plugin_root, service_forward
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import plugin_environment, plugin_root_leases, state_paths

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
    plugin_root.release_stable_plugin_root(first)
    assert plugin_root.resolve_stable_plugin_root(source, independent=True) == first
    plugin_root.release_stable_plugin_root(first)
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
    plugin_root.release_stable_plugin_root(copy)
    _age_tree(copy.parent, 2 * 24 * 60 * 60)
    if used:
        atk.mark_plugin_copy_use(copy)
    deleted = managed_temp.sweep_managed_temp(now=datetime.datetime.now(datetime.UTC), force=True).deleted
    assert (copy.parent in deleted) is not used
    assert copy.is_dir() is used


def test_cli_entry_marks_the_copy_it_runs_from(tmp_path, monkeypatch):
    source = _source(tmp_path)
    monkeypatch.setattr(plugin_root_leases.psutil, "process_iter", lambda: [])
    copy = plugin_root.resolve_stable_plugin_root(source, independent=True)
    marker = copy.parent / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER
    os.utime(marker, (0, 0))
    monkeypatch.setattr(atk, "__file__", str(copy / "agent_toolkit" / "atk.py"))
    monkeypatch.setattr(atk, "main", lambda: None)
    with pytest.raises(SystemExit):
        atk._run_cli()  # noqa: SLF001  # pylint: disable=protected-access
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


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_independent_bootstrap_passes_held_cli_and_python_to_worker(tmp_path, monkeypatch, platform):
    source = _source(tmp_path)
    (source / "scripts").mkdir()
    (source / "scripts/atk").write_text("entry", encoding="utf-8")
    held = plugin_root.resolve_stable_plugin_root(source, independent=True)
    captured: dict[str, typing.Any] = {}

    class Replaced(Exception):
        pass

    def replace(executable, arguments, environment, **_kwargs):
        captured.update(executable=executable, arguments=arguments, environment=environment)
        raise Replaced()

    def wait(arguments, **kwargs):
        captured.update(arguments=arguments, environment=kwargs["env"])
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(plugin_root, "resolve_stable_plugin_root", lambda **_kwargs: held)
    monkeypatch.setattr(
        plugin_root.plugin_environment,
        "prepared_python",
        lambda *_args, **_kwargs: pathlib.Path(sys.executable),
    )
    monkeypatch.setattr(plugin_root, "os", types.SimpleNamespace(name=platform, environ=os.environ, execvpe=replace))
    monkeypatch.setattr(plugin_root.subprocess, "run", wait)
    if platform == "posix":
        with pytest.raises(Replaced):
            plugin_root.main(["--wi-submit-worker", "a" * 64])
    else:
        assert plugin_root.main(["--wi-submit-worker", "a" * 64]) == 0
    assert captured["environment"]["PATH"].split(os.pathsep)[0] == str(held / "scripts")
    assert captured["environment"]["PYTHONPATH"] == str(held)
    assert captured["arguments"][0] == sys.executable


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


@pytest.mark.parametrize("reclaim", ["release", "sweep"])
@pytest.mark.parametrize("entry", ["launcher", "service"])
def test_unregistered_service_start_protects_shared_root(tmp_path, monkeypatch, reclaim, entry):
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
    if reclaim == "release":
        plugin_root.release_stable_plugin_root(root)
    else:
        plugin_root_leases.release_plugin_root_use(root.parent)
        future = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)
        managed_temp.sweep_managed_temp(now=future)
    assert root.is_dir()


def test_daily_sweep_reclaims_shared_root_despite_processes_of_unreadable_owner(tmp_path, monkeypatch):
    root = plugin_root.resolve_stable_plugin_root(_source(tmp_path), independent=True)
    plugin_root_leases.release_plugin_root_use(root.parent)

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
    plugin_root_leases.release_plugin_root_use(root.parent)
    managed_temp.sweep_managed_temp(now=future + datetime.timedelta(days=2))
    assert not root.parent.exists()


def test_service_start_reservation_keeps_shared_root_until_the_child_registers(tmp_path, monkeypatch):
    root = plugin_root.resolve_stable_plugin_root(_source(tmp_path), independent=True)
    plugin_root_leases.release_plugin_root_use(root.parent)

    class ElevatedChild:
        pid = 123

        def cmdline(self):
            raise plugin_root_leases.psutil.AccessDenied(self.pid)

        def username(self):
            raise plugin_root_leases.psutil.AccessDenied(self.pid)

        def status(self):
            return plugin_root_leases.psutil.STATUS_RUNNING

    monkeypatch.setattr(plugin_root_leases, "_current_processes", lambda: [ElevatedChild()])
    with (tmp_path / "stderr.log").open("ab") as stderr:
        child = service_forward._launch_service(  # pylint: disable=protected-access
            [sys.executable, "-c", "pass"], [{}], stderr=stderr, cwd=root, env=dict(os.environ)
        )
    child.wait()
    future = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)
    managed_temp.sweep_managed_temp(now=future)
    assert root.is_dir()

    monkeypatch.setattr(plugin_root_leases, "START_RESERVATION_SECONDS", 0)
    managed_temp.sweep_managed_temp(now=future + datetime.timedelta(days=2))
    assert not root.parent.exists()
    assert not list((state_paths.state_dir() / "plugin-root-leases").glob("*.start"))
