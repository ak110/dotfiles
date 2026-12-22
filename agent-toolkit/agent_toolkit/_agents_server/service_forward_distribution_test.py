"""Antigravity向けの配布物からの接続で、管理サービスのコードに選ぶ配布物を確かめる。  pyfltr: allow-comment"""

import json
import os
import pathlib
import shutil

import pytest

from agent_toolkit._agents_server import service_forward, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import runtime_environment, service_distribution


class _Launched(Exception):
    def __init__(self, root: pathlib.Path) -> None:
        super().__init__(str(root))
        self.root = root


def _distribution(root: pathlib.Path, version: str) -> pathlib.Path:
    service = root / "agent_toolkit" / "_agents_server" / "service.py"
    service.parent.mkdir(parents=True)
    service.write_text("公開した内容", encoding="utf-8")
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "agent-toolkit", "version": version}), encoding="utf-8"
    )
    return root


@pytest.fixture(name="directory")
def _directory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    directory = tmp_path / "services" / "agents-server"
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    monkeypatch.setattr(service_forward.plugin_environment, "prepared_python", lambda *_args: None)

    def launch(_command: object, _attempts: object, *, cwd: pathlib.Path, **_options: object) -> None:
        raise _Launched(cwd)

    monkeypatch.setattr(service_forward, "_launch_service", launch)
    return directory


def _accepted(directory: pathlib.Path, root: pathlib.Path, version: str) -> GenerationRegistry:
    registry = GenerationRegistry(directory)
    generation, _ = service_forward.code_identity(root, directory)
    registry.reserve(generation, root, version)
    process = service_transport.process_identity(os.getpid())
    registry.write_ready({"generation": generation, "endpoint": "endpoint", "process": process})
    registry.publish(generation, endpoint="endpoint", process=process)
    return registry


@pytest.mark.parametrize("held", [False, True], ids=["generated", "retained-copy"])
def test_newer_antigravity_connection_starts_the_native_distribution(
    tmp_path: pathlib.Path, directory: pathlib.Path, held: bool
) -> None:
    """2026-12-22、変換した配布物が受付先になり、Claude Codeの担当がagents_serverを失った。  pyfltr: allow-comment"""
    _accepted(directory, _distribution(tmp_path / "cache" / "2.389.0.16574", "2.389.0.16574"), "2.389.0.16574")
    native = _distribution(tmp_path / "dotfiles" / "agent-toolkit", "2.390.0")
    connecting = shutil.copytree(native, native.with_name("agent-toolkit-agy"))
    if held:
        copy = tmp_path / "copy" / connecting.name
        shutil.copytree(connecting, copy)
        (copy.parent / ".agent-toolkit-plugin-root.json").write_text(
            json.dumps({"source": str(connecting), "root_name": copy.name}), encoding="utf-8"
        )
        connecting = copy
    with pytest.raises(_Launched) as launched:
        service_forward.ensure_service(runtime_environment.CallerContext({}, tmp_path), connecting)
    assert launched.value.root == native
    generation, _ = service_forward.code_identity(connecting, directory)
    assert GenerationRegistry(directory).generations()[generation]["root"] == str(native)


@pytest.mark.parametrize("accepted", [False, True], ids=["no-acceptance", "accepted"])
def test_antigravity_connection_does_not_replace_acceptance_with_unpublished_source(
    tmp_path: pathlib.Path, directory: pathlib.Path, accepted: bool
) -> None:
    native = _distribution(tmp_path / "dotfiles" / "agent-toolkit", "2.390.0")
    connecting = shutil.copytree(native, native.with_name("agent-toolkit-agy"))
    (native / "agent_toolkit" / "_agents_server" / "service.py").write_text("公開前の内容", encoding="utf-8")
    environment = {service_forward.DEFER_PUBLISH_ENV: "1", service_distribution.SCOPE_ENV: "verification"}
    caller = runtime_environment.CallerContext(environment, tmp_path)
    if not accepted:
        with pytest.raises(_Launched) as launched:
            service_forward.ensure_service(caller, connecting)
        assert launched.value.root == native
        return
    registry = _accepted(directory, _distribution(tmp_path / "cache" / "2.389.0", "2.389.0"), "2.389.0")
    current = registry.current()
    assert current is not None
    assert service_forward.ensure_service(caller, connecting)["generation"] == current["generation"]
    assert set(registry.generations()) == {current["generation"]}
