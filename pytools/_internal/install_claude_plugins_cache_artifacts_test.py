"""plugin cache の版ディレクトリから開発用生成物を除く処理のテスト。

directory型marketplaceからの`claude plugin install`は主作業ツリーのgitignore対象（`.venv`など）ごと
版ディレクトリへ複製する。導入後処理`install_claude_plugins.run()`を通して、cacheの内側では生成物だけを除き、
配布物・cacheの外・symlink・参照中の生成物を残すことを確かめる。
"""

# pylint: disable=protected-access

import itertools
import json
import logging
import os
import pathlib
import shutil
import subprocess
import sys
import sysconfig
import typing
import venv

import pytest

from pytools._internal import claude_common as _claude_common
from pytools._internal import claude_marketplace as _claude_marketplace
from pytools._internal import claude_plugin_references as _claude_plugin_references
from pytools._internal import claude_plugin_settings
from pytools._internal import common as _common
from pytools._internal import install_claude_plugins as _install_claude_plugins

from ._test_helpers import ResidentProcesses, _FakeResult
from ._test_helpers import _isolate_plugin_cleanup as _isolate_plugin_cleanup  # pylint: disable=useless-import-alias

pytestmark = pytest.mark.usefixtures("own_process_tree")

_NAME = "agent-toolkit"
_LOCK = "scripts/launch.py.lock"
_REAL_SCAN = _claude_plugin_references.scan


def _cache_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "plugins" / "cache" / "ak110-dotfiles" / _NAME / "1.0.0"


def _write_plugin_copy(install_path: pathlib.Path, name: str = _NAME, *, missing: tuple[str, ...] = ()) -> None:
    """Claude Codeが主作業ツリーから複製した版ディレクトリを再現する（配布物と開発用生成物）。"""
    for relative in _install_claude_plugins._plugin_cache_required_files(name):
        if relative in missing:
            continue
        target = install_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    (install_path / "agent_toolkit").mkdir(exist_ok=True)
    (install_path / "agent_toolkit" / "hook.py").write_text("hook", encoding="utf-8")
    for artifact in _install_claude_plugins._PLUGIN_CACHE_DEVELOPMENT_ARTIFACTS:
        (install_path / artifact / "lib").mkdir(parents=True, exist_ok=True)
        (install_path / artifact / "lib" / "payload.bin").write_bytes(b"x" * 16)


def _register(tmp_path: pathlib.Path, name: str, install_path: pathlib.Path | None) -> None:
    plugins = (
        {}
        if install_path is None
        else {
            f"{name}@{_claude_common.MARKETPLACE_NAME}": [
                {"scope": "user", "version": "1.0.0", "installPath": str(install_path)}
            ]
        }
    )
    (tmp_path / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": plugins}), encoding="utf-8"
    )


@pytest.fixture(name="install_into")
def _install_into(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> typing.Callable[..., list[list[str]]]:
    """未導入のpluginを1件導入する後処理を準備し、導入先と複製処理を指定できる関数を返す。

    `claude plugin install`の代わりに、`installed_plugins.json`の登録と版ディレクトリの複製を作成する。
    """
    installed = tmp_path / "plugins" / "installed_plugins.json"
    installed.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_claude_common, "INSTALLED_PLUGINS_PATH", installed)
    monkeypatch.setattr(_install_claude_plugins, "_prerequisites_ok", lambda: True)
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(_claude_marketplace, "ensure_marketplace", lambda: True)
    monkeypatch.setattr(_claude_marketplace, "is_directory_type_registered", lambda: True)
    monkeypatch.setattr(_install_claude_plugins, "_read_installed_plugins_from_file", lambda: [])
    monkeypatch.setattr(claude_plugin_settings, "read_enabled_plugins", lambda: {})
    monkeypatch.setattr(_install_claude_plugins, "_auto_disable_plugins", lambda _raw, _enabled: (0, 0))
    monkeypatch.setattr(_install_claude_plugins, "compute_recommended_commands", lambda _raw, _enabled: [])
    monkeypatch.setattr(_install_claude_plugins, "_verify_target_plugins", lambda _targets, _failed, _disabled: None)

    def configure(
        install_path: pathlib.Path,
        writer: typing.Callable[[pathlib.Path], None] = _write_plugin_copy,
        *,
        name: str = _NAME,
        install_returncodes: typing.Iterator[int] | None = None,
    ) -> list[list[str]]:
        monkeypatch.setattr(_install_claude_plugins, "_read_target_info", lambda _root: ({name: "1.0.0"}, set()))
        calls: list[list[str]] = []
        returncodes = install_returncodes or itertools.repeat(0)

        def fake_run_claude(arguments: list[str], **_kwargs: object) -> _FakeResult:
            calls.append(arguments)
            returncode = next(returncodes)
            if returncode == 0:
                _register(tmp_path, name, install_path)
                writer(install_path)
            return _FakeResult(returncode=returncode)

        monkeypatch.setattr(_claude_common, "run_claude", fake_run_claude)
        return calls

    return configure


def test_removes_only_development_artifacts_inside_cache(
    tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]
) -> None:
    cache_dir = _cache_dir(tmp_path)
    calls = install_into(cache_dir)

    outcome = _install_claude_plugins.run()

    assert outcome.failure is None
    assert not outcome.deferred
    assert len(calls) == 1
    for artifact in _install_claude_plugins._PLUGIN_CACHE_DEVELOPMENT_ARTIFACTS:
        assert not (cache_dir / artifact).exists(), artifact
    assert (cache_dir / "agent_toolkit" / "hook.py").read_text(encoding="utf-8") == "hook"
    assert not _install_claude_plugins._missing_plugin_cache_files(_NAME, cache_dir)


def test_keeps_artifacts_outside_cache(tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]) -> None:
    outside = tmp_path / "elsewhere" / "1.0.0"
    calls = install_into(outside, lambda install_path: _write_plugin_copy(install_path, missing=(_LOCK,)))

    outcome = _install_claude_plugins.run()

    assert outcome.failure is None
    assert len(calls) == 1
    assert (outside / ".venv" / "lib" / "payload.bin").exists()


def test_keeps_symlinked_artifact(tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]) -> None:
    cache_dir = _cache_dir(tmp_path)
    shared = tmp_path / "shared-venv"
    shared.mkdir()
    (shared / "payload.bin").write_bytes(b"x")

    def write_with_symlink(install_path: pathlib.Path) -> None:
        _write_plugin_copy(install_path)
        shutil.rmtree(install_path / ".venv")
        (install_path / ".venv").symlink_to(shared, target_is_directory=True)

    install_into(cache_dir, write_with_symlink)

    _install_claude_plugins.run()

    assert (cache_dir / ".venv").is_symlink()
    assert (shared / "payload.bin").exists()
    assert not (cache_dir / ".mypy_cache").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="実行名をsymlinkで与える常駐プロセスはLinuxで起動する")
def test_defers_artifact_referenced_by_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]
) -> None:
    cache_dir = _cache_dir(tmp_path)

    with ResidentProcesses(tmp_path, monkeypatch) as residents:

        def copy_then_hold(install_path: pathlib.Path) -> None:
            _write_plugin_copy(install_path)
            residents.start("python3", cwd=cache_dir / ".venv" / "lib")
            monkeypatch.setattr(_claude_plugin_references, "scan", _REAL_SCAN)

        install_into(cache_dir, copy_then_hold)
        outcome = _install_claude_plugins.run()

        assert outcome.deferred
        assert (cache_dir / ".venv" / "lib" / "payload.bin").exists()
        assert not (cache_dir / ".mypy_cache").exists()


def test_removal_failure_is_reported_as_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]
) -> None:
    """削除に失敗した生成物があれば残りを処理し、後処理の失敗として件数を返す。"""
    cache_dir = _cache_dir(tmp_path)
    install_into(cache_dir)
    real_rmtree = shutil.rmtree

    def flaky_rmtree(path: str | pathlib.Path, **kwargs: typing.Any) -> None:
        del kwargs
        if pathlib.Path(path).name == ".venv":
            raise PermissionError("denied")
        real_rmtree(path)

    monkeypatch.setattr(_install_claude_plugins.shutil, "rmtree", flaky_rmtree)

    outcome = _install_claude_plugins.run()

    assert outcome.failure is not None
    assert "開発用生成物 1 件の削除に失敗" in outcome.failure
    assert (cache_dir / ".venv").exists()
    assert not (cache_dir / ".mypy_cache").exists()


def _successive(*writers: typing.Callable[[pathlib.Path], None]) -> typing.Callable[[pathlib.Path], None]:
    remaining = iter(writers)

    def write(install_path: pathlib.Path) -> None:
        next(remaining)(install_path)

    return write


def _complete_after_removal(install_path: pathlib.Path) -> None:
    assert not install_path.exists()
    _write_plugin_copy(install_path)


def _incomplete(*missing: str) -> typing.Callable[[pathlib.Path], None]:
    return lambda install_path: _write_plugin_copy(install_path, missing=missing)


def test_skill_only_plugin_does_not_require_python_files(
    tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]
) -> None:
    name = "agent-basics"
    cache_dir = _cache_dir(tmp_path).parents[1] / name / "1.0.0"

    def write_skills_only(install_path: pathlib.Path) -> None:
        (install_path / ".claude-plugin").mkdir(parents=True)
        (install_path / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")

    calls = install_into(cache_dir, write_skills_only, name=name)

    outcome = _install_claude_plugins.run()

    assert outcome.failure is None
    assert len(calls) == 1


def test_missing_required_file_is_repaired_by_reinstall(
    tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]
) -> None:
    cache_dir = _cache_dir(tmp_path)
    calls = install_into(cache_dir, _successive(_incomplete(_LOCK), _complete_after_removal))

    outcome = _install_claude_plugins.run()

    assert outcome.failure is None
    assert not outcome.deferred
    assert outcome.changed
    assert len(calls) == 2
    assert (cache_dir / _LOCK).is_file()


@pytest.mark.parametrize("second_returncode", [0, 1])
def test_unrepaired_cache_is_skipped_with_reason(
    tmp_path: pathlib.Path,
    install_into: typing.Callable[..., list[list[str]]],
    caplog: pytest.LogCaptureFixture,
    second_returncode: int,
) -> None:
    cache_dir = _cache_dir(tmp_path)
    calls = install_into(cache_dir, _incomplete("scripts/launch.py"), install_returncodes=iter([0, second_returncode, 0]))

    with caplog.at_level(logging.WARNING):
        outcome = _install_claude_plugins.run()

    assert not outcome.changed
    assert len(calls) == 2
    assert ("修復インストールに失敗" if second_returncode else "scripts/launch.py") in caplog.text


def test_repair_defers_if_install_path_moves_to_another_plugin(
    tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]
) -> None:
    cache_dir = _cache_dir(tmp_path)
    other = cache_dir.parents[1] / "agent-basics" / cache_dir.name

    def move_registration(install_path: pathlib.Path) -> None:
        del install_path
        other.mkdir(parents=True)
        _register(tmp_path, _NAME, other)

    install_into(cache_dir, _successive(_incomplete(_LOCK), move_registration))

    outcome = _install_claude_plugins.run()

    assert outcome.deferred
    assert other.is_dir()


def test_unresolvable_install_path_skips_check(
    tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]], caplog: pytest.LogCaptureFixture
) -> None:
    def unregister(install_path: pathlib.Path) -> None:
        _write_plugin_copy(install_path, missing=(_LOCK,))
        _register(tmp_path, _NAME, None)

    calls = install_into(_cache_dir(tmp_path), unregister)

    with caplog.at_level(logging.WARNING):
        outcome = _install_claude_plugins.run()

    assert outcome.failure is None
    assert len(calls) == 1
    assert "installed_plugins.json" in caplog.text


def test_cache_of_another_plugin_is_not_modified(
    tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]
) -> None:
    other = _cache_dir(tmp_path).parents[1] / "agent-basics" / "1.0.0"
    holders = other / ".dotfiles-retired-holders.json"

    def copy(install_path: pathlib.Path) -> None:
        _write_plugin_copy(install_path, missing=(_LOCK,))
        holders.write_text("{}", encoding="utf-8")

    calls = install_into(other, copy)

    outcome = _install_claude_plugins.run()

    assert outcome.failure is None
    assert len(calls) == 1
    assert holders.is_file()
    assert (other / ".venv" / "lib" / "payload.bin").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="実行名をsymlinkで与える常駐プロセスはLinuxで起動する")
@pytest.mark.parametrize("holder", ["mcp-cwd", "claude-session"])
def test_referenced_incomplete_cache_defers_repair(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    install_into: typing.Callable[..., list[list[str]]],
    caplog: pytest.LogCaptureFixture,
    holder: str,
) -> None:
    cache_dir = _cache_dir(tmp_path)

    with ResidentProcesses(tmp_path, monkeypatch) as residents:

        def copy_then_hold(install_path: pathlib.Path) -> None:
            _write_plugin_copy(install_path, missing=(_LOCK,))
            residents.start(
                "python3" if holder == "mcp-cwd" else "claude",
                cwd=install_path / "agent_toolkit" if holder == "mcp-cwd" else tmp_path,
            )
            monkeypatch.setattr(_claude_plugin_references, "scan", _REAL_SCAN)

        calls = install_into(cache_dir, copy_then_hold)
        with caplog.at_level(logging.WARNING):
            outcome = _install_claude_plugins.run()

    assert outcome.deferred
    assert len(calls) == 1
    assert (cache_dir / "agent_toolkit" / "hook.py").read_text(encoding="utf-8") == "hook"
    assert _LOCK in caplog.text
    assert str(cache_dir.relative_to(tmp_path)) in caplog.text
    assert "更新担当はセッションの終了を待ち" in caplog.text


def _stale_source_environment(dotfiles_root: pathlib.Path) -> pathlib.Path:
    environment = dotfiles_root / "agent-toolkit" / ".venv"
    (environment / "bin").mkdir(parents=True)
    (environment / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (environment / "bin" / "python").write_bytes(b"x" * 16)
    return environment


def test_removes_stale_source_environment_before_install(
    tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]]
) -> None:
    source_environment = _stale_source_environment(tmp_path)
    present_at_install: list[bool] = []

    def copy(install_path: pathlib.Path) -> None:
        present_at_install.append(source_environment.exists())
        _write_plugin_copy(install_path)

    install_into(_cache_dir(tmp_path), copy)

    outcome = _install_claude_plugins.run()

    assert outcome.failure is None
    assert present_at_install == [False]
    assert (tmp_path / "agent-toolkit").is_dir()


def test_keeps_referenced_stale_source_environment(
    tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    source_environment = _stale_source_environment(tmp_path)
    holder = _claude_plugin_references.ReferencingProcess(
        4242, "python (pid 4242)", False, (str(source_environment / "bin" / "python"),), True
    )
    monkeypatch.setattr(_claude_plugin_references, "scan", lambda: (holder,))
    install_into(_cache_dir(tmp_path))

    outcome = _install_claude_plugins.run()

    assert outcome.failure is None
    assert (source_environment / "pyvenv.cfg").is_file()
    assert (_cache_dir(tmp_path) / "agent_toolkit" / "hook.py").is_file()


@pytest.mark.windows
def test_keeps_stale_source_environment_while_activated_python_runs(
    tmp_path: pathlib.Path, install_into: typing.Callable[..., list[list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """有効化した仮想環境から名前で起動したPythonが動く間は削除を延期し、そのPythonは環境の依存を読み続けられる。

    Linuxの仮想環境のPythonは本体へのsymlinkであり、OSが示す実行ファイルは本体、command lineの先頭は`python`になる。
    2026-11-19、この参照を検出できずに削除し、そのプロセスの次のimportが失敗した。
    Windowsの仮想環境の`python.exe`は本体を子として起動する別の実行ファイルであり、同じ条件で参照を検出できることも確かめる。
    """
    environment = tmp_path / "agent-toolkit" / ".venv"
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(environment)
    site_packages = sysconfig.get_path("purelib", scheme="venv", vars={"base": str(environment), "platbase": str(environment)})
    (pathlib.Path(site_packages) / "stale_dependency.py").write_text("VALUE = 'loaded'\n", encoding="utf-8")
    scripts = environment / ("Scripts" if os.name == "nt" else "bin")
    activated = {**os.environ, "VIRTUAL_ENV": str(environment), "PATH": os.pathsep.join([str(scripts), os.environ["PATH"]])}
    code = (
        "import sys; print(sys.prefix, flush=True); sys.stdin.readline(); "
        "import stale_dependency; print(stale_dependency.VALUE)"
    )
    install_into(_cache_dir(tmp_path))
    monkeypatch.setattr(_claude_plugin_references, "scan", _REAL_SCAN)

    with _common.process_scope(
        ["python", "-c", code],
        executable=scripts / ("python.exe" if os.name == "nt" else "python"),
        cwd=environment.parent,
        env=activated,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as process:
        assert process.stdout is not None
        assert pathlib.Path(process.stdout.readline().strip()).resolve() == environment.resolve()
        outcome = _install_claude_plugins.run()
        stdout, stderr = process.communicate("\n", timeout=30)

    assert outcome.failure is None
    assert (environment / "pyvenv.cfg").is_file()
    assert (process.returncode, stdout.strip()) == (0, "loaded"), stderr
