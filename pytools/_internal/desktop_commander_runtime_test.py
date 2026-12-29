import os
import pathlib
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pytools._internal import desktop_commander_runtime as runtime


@pytest.fixture(name="node")
def _node(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    base = tmp_path / "python"
    monkeypatch.setattr(runtime.sys, "base_prefix", str(base))
    (base / "Lib").mkdir(parents=True)
    (base / "Lib/os.py").touch()
    (base / "pythonw.exe").touch()
    node = tmp_path / "node.exe"
    node.touch()
    return node


def test_prepare_retains_running_version_until_exit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, node: pathlib.Path
) -> None:
    runtime.collect(None)
    start = Mock(return_value=(Mock(), True))
    monkeypatch.setattr(runtime.windows_job, "start_detached_process", start)
    gateway = tmp_path / "v1/node_modules/gateway/main.js"
    commander = tmp_path / "commander/node_modules/commander/main.js"
    for entry in (gateway, commander):
        entry.parent.mkdir(parents=True)
        entry.write_text("old", encoding="utf-8")
    monkeypatch.setattr(runtime, "_verify", lambda *_: None)
    first = runtime.prepare(node, gateway, commander)
    assert runtime.prepare(node, gateway, commander) == first
    assert all(path.is_file() for path in first)
    new = tmp_path / "v2/node_modules/gateway/main.js"
    new.parent.mkdir(parents=True)
    new.write_text("new", encoding="utf-8")
    second = runtime.prepare(node, new, commander)
    assert first[3] == second[3]
    processes = [SimpleNamespace(info={"exe": first[0].as_posix().upper()})]
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda _attrs: processes)
    runtime.collect(second[0])
    assert first[2].read_text(encoding="utf-8") == "old"
    assert second[2].read_text(encoding="utf-8") == "new"
    with monkeypatch.context() as guard:

        def reject(*_args: object) -> None:
            raise OSError("broken")

        guard.setattr(runtime, "_verify", reject)
        with pytest.raises(OSError, match="broken"):
            runtime.prepare(node, new, commander)
        with pytest.raises(OSError, match="broken"):
            runtime.prepare(node, new, new)
        assert all(path.is_file() for path in first)
    processes.clear()
    with monkeypatch.context() as guard:
        rename = pathlib.Path.rename

        def busy(path: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
            if path == first[0].parent:
                raise PermissionError("in use")
            return rename(path, target)

        guard.setattr(pathlib.Path, "rename", busy)
        runtime.collect(second[0])
        assert all(path.is_file() for path in first)
    runtime.collect(second[0])
    assert not first[0].parent.exists()
    assert not first[2].exists()
    assert all(path.is_file() for path in second)
    with pytest.raises(OSError):
        runtime.prepare(tmp_path / "missing.exe", new, commander)
    assert all(path.is_file() for path in second)
    runtime.collect(None)
    assert not second[0].parent.exists()
    assert not second[3].exists()
    assert list(runtime.runtime_root().rglob("main.js"))
    assert runtime.prepare(node, new, commander) == second
    subprocess.run(start.call_args.args[0], check=True, cwd=start.call_args.kwargs["cwd"])
    assert set(runtime.runtime_root().rglob("main.js")) == {second[2], second[3]}
    assert all(path.is_file() for path in second)


def test_collect_retains_running_legacy_and_retries_interrupted_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    root = runtime.runtime_root()
    legacy = root / ("a" * 20)
    launcher = legacy / "Lib/site-packages/pytools/desktop_commander_mcp/_launch.py"
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    (legacy / "0/node_modules").mkdir(parents=True)
    processes = [SimpleNamespace(info={"exe": str(legacy / "node.exe")})]
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda _attrs: processes)
    start = Mock(return_value=(Mock(), True))
    monkeypatch.setattr(runtime.windows_job, "start_detached_process", start)
    runtime.collect(None)
    assert launcher.exists()
    start.assert_not_called()
    processes.clear()
    runtime.collect(None)
    assert not legacy.exists()
    assert list(root.rglob("_launch.py"))
    start.reset_mock()
    runtime.collect(None)
    subprocess.run(start.call_args.args[0], check=True, cwd=start.call_args.kwargs["cwd"])
    assert not list(root.rglob("_launch.py"))


def test_python_update_reuses_packages_and_manifest_update_replaces_one(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, node: pathlib.Path
) -> None:
    source = tmp_path / "desktop_commander_mcp"
    source.mkdir()
    launch = source / "_launch.py"
    monkeypatch.setattr(runtime._launch, "__file__", str(launch))
    launch.write_text("version = 1", encoding="utf-8")
    gateway = _npm_install(tmp_path / "gateway", "gateway")
    commander = _npm_install(tmp_path / "commander", "commander")
    monkeypatch.setattr(runtime, "_verify", lambda *_: None)
    first = runtime.prepare(node, gateway, commander)
    launch.write_text("version = 2", encoding="utf-8")
    with monkeypatch.context() as guard:
        guard.setattr(runtime.common, "copy_tree", Mock(side_effect=AssertionError("npm copied")))
        second = runtime.prepare(node, gateway, commander)
    script = "Lib/site-packages/pytools/desktop_commander_mcp/_launch.py"
    assert (first[0].parent / script).read_text(encoding="utf-8") == "version = 1"
    assert (second[0].parent / script).read_text(encoding="utf-8") == "version = 2"
    assert second[2:] == first[2:]
    manifest = gateway.parent / "package.json"
    manifest.write_text('{"type":"module","version":"2"}', encoding="utf-8")
    third = runtime.prepare(node, gateway, commander)
    assert third[0] != second[0]
    assert third[2] != second[2]
    assert third[3] == second[3]
    shutil.rmtree(tmp_path / "gateway")
    shutil.rmtree(tmp_path / "commander")
    processes = [SimpleNamespace(info={"exe": str(first[1])})]
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda _attrs: processes)
    monkeypatch.setattr(runtime.windows_job, "start_detached_process", Mock(return_value=(Mock(), True)))
    runtime.collect(third[0])
    assert not second[0].exists()
    assert all(path.is_file() for path in first)
    assert (third[2].parent / "package.json").read_text(encoding="utf-8") == '{"type":"module","version":"2"}'
    processes.clear()
    runtime.collect(third[0])
    assert not first[2].exists()
    assert all(path.is_file() for path in third)


def test_verify_rejects_non_executable_python(tmp_path: pathlib.Path) -> None:
    (tmp_path / "pythonw.exe").touch()
    with pytest.raises(OSError):
        runtime._verify(tmp_path, ())


def _npm_install(root: pathlib.Path, package: str) -> pathlib.Path:
    modules = root / "node_modules"
    isolated = modules / f".mise/{package}@1/node_modules"
    for name, source in (
        (package, '#!/usr/bin/env node\nimport "dependency";\nthrow new Error("started");\n'),
        ("dependency", "export {};\n"),
    ):
        (isolated / name).mkdir(parents=True)
        (isolated / name / "package.json").write_text('{"type": "module", "main": "index.js"}', encoding="utf-8")
        (isolated / name / "index.js").write_text(source, encoding="utf-8")
    link = modules / package
    if os.name == "nt":
        command = ["cmd", "/d", "/c", "mklink", "/J", str(link), str(isolated / package)]
        subprocess.run(command, check=True, capture_output=True)
    else:
        link.symlink_to(isolated / package, target_is_directory=True)
    return link / "index.js"


def test_prepare_requires_resolvable_dependencies(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, node: pathlib.Path
) -> None:
    command = ["node", "-p", "process.execPath"]
    installed = pathlib.Path(subprocess.run(command, check=True, capture_output=True, encoding="utf-8").stdout.strip())
    execute = runtime._run
    node_calls: list[pathlib.Path] = []

    def run(directory: pathlib.Path, executable: str, *arguments: str) -> None:
        if executable == node.name:
            node_calls.append(directory / executable)
            execute(installed.parent, installed.name, *arguments)

    monkeypatch.setattr(runtime, "_run", run)
    gateway = _npm_install(tmp_path / "gateway", "gateway")
    commander = _npm_install(tmp_path / "commander", "commander")

    launch = runtime.prepare(node, gateway, commander)

    assert node_calls and all(called == node for called in node_calls)
    assert all(".mcp-stage-" not in str(called) for called in node_calls)
    assert runtime.prepare(node, gateway, commander) == launch
    shutil.rmtree(launch[3].parent.parent / "dependency")
    with pytest.raises(OSError, match="ERR_MODULE_NOT_FOUND"):
        runtime.prepare(node, gateway, commander)
    broken = _npm_install(tmp_path / "broken", "commander")
    shutil.rmtree(broken.resolve().parent.parent / "dependency")
    with pytest.raises(OSError, match="ERR_MODULE_NOT_FOUND"):
        runtime.prepare(node, gateway, broken)
    shutil.copytree(commander.resolve().parent.parent / "dependency", broken.resolve().parent.parent / "dependency")
    repaired = runtime.prepare(node, gateway, broken)
    assert all(path.is_file() for path in repaired)
