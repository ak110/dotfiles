import json
import os
import pathlib
import subprocess
import sys
import typing

import httpx
import pytest
from agent_toolkit._common import native_launch
from agent_toolkit._testing import git_repository

from pytools._internal import antigravity_plugin, codex_plugin_manifests, http_retry, release_binary
from pytools._internal import setup_atk_launcher as mod
from pytools._internal.codex_plugin_manifests_test_helpers import manifest_root_fixture as manifest_root_fixture

pytestmark = [
    pytest.mark.windows,
    pytest.mark.skipif(sys.platform not in {"linux", "win32"}, reason="ランチャー配布の対象OSではない"),
]

_MANIFEST = "rust/atk-launcher/Cargo.toml"
_CONTENT = b"MZfixture" if sys.platform == "win32" else b"\x7fELFfixture"
_ASSET = "atk-launcher-x86_64-pc-windows-msvc.exe" if sys.platform == "win32" else "atk-launcher-x86_64-unknown-linux-musl"
_NAME = "atk-launcher.exe" if sys.platform == "win32" else "atk-launcher"


@pytest.fixture
def launcher_tree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(release_binary.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(http_retry.time, "sleep", lambda _seconds: None)
    return git_repository.init_repository(
        tmp_path / "repo", files={_MANIFEST: '[package]\nname = "atk-launcher"\n'}, commit_message="initial"
    )


def test_installs_release_matching_crate_and_repairs_stale_destination(launcher_tree: pathlib.Path) -> None:
    git_tree = git_repository.git_output(launcher_tree, "rev-parse", "HEAD:rust/atk-launcher")
    requests: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, content=_CONTENT)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        assert mod.setup_atk_launcher(launcher_tree, client=client).changed
        installed = pathlib.Path.home() / ".local" / "bin" / _NAME
        assert installed.read_bytes() == _CONTENT
        assert sys.platform == "win32" or os.access(installed, os.X_OK)
        assert not mod.setup_atk_launcher(launcher_tree, client=client).changed
        installed.write_bytes(b"older launcher")
        assert mod.setup_atk_launcher(launcher_tree, client=client).changed
        assert installed.read_bytes() == _CONTENT
        atk = mod.atk_executable(launcher_tree)
        assert atk.is_file() is (sys.platform == "win32")
        if sys.platform == "win32":
            assert atk.read_bytes() == _CONTENT
            atk.write_bytes(b"older launcher")
            with atk.open("rb"):
                assert mod.setup_atk_launcher(launcher_tree, client=client).notices
            assert mod.setup_atk_launcher(launcher_tree, client=client).changed
            assert atk.read_bytes() == _CONTENT

    assert requests == [f"https://github.com/ak110/dotfiles/releases/download/atk-launcher-{git_tree}/{_ASSET}"] * 2


def test_marker_write_failure_stops_launcher_installation(launcher_tree: pathlib.Path) -> None:
    marker = mod.BINARY.marker_path
    marker.mkdir(parents=True)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=_CONTENT))) as client:
        outcome = mod.setup_atk_launcher(launcher_tree, client=client)
    assert mod.BINARY.install_path.read_bytes() == _CONTENT
    assert outcome.failure is not None and str(marker) in outcome.failure
    assert outcome.next_action and "退避" in outcome.next_action
    assert not mod.atk_executable(launcher_tree).exists()


@pytest.mark.parametrize("failure", ["missing", "dirty", "connect"])
@pytest.mark.parametrize("existing", [False, True])
def test_unavailable_release_never_runs_cargo(
    launcher_tree: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure: str, existing: bool
) -> None:
    destination = pathlib.Path.home() / ".local" / "bin" / _NAME
    if existing:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(_CONTENT)
        if sys.platform != "win32":
            destination.chmod(0o755)
    if failure == "dirty":
        (launcher_tree / _MANIFEST).write_text('[package]\nname = "changed"\n', encoding="utf-8")
    original = release_binary.common.run_subprocess
    requests: list[str] = []

    def run(command: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str] | None:
        assert command[0] == "git", command
        return original(command, **kwargs)

    def unavailable(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if failure == "connect":
            raise httpx.ConnectError("certificate verification failed", request=request)
        return httpx.Response(404)

    monkeypatch.setattr(release_binary.common, "run_subprocess", run)
    with httpx.Client(transport=httpx.MockTransport(unavailable)) as client:
        outcome = mod.setup_atk_launcher(launcher_tree, client=client)
    assert not outcome.changed and outcome.failure is None
    assert len(requests) == {"missing": 1, "dirty": 0, "connect": 4}[failure]
    assert destination.exists() is existing
    assert not mod.atk_executable(launcher_tree).exists()
    if existing:
        assert destination.read_bytes() == _CONTENT
    else:
        command = native_launch.launch_tool_command(launcher_tree, "atk")
        assert command[:2] == ["uv", "run"]
        assert command[-2:] == [str(launcher_tree / "scripts" / "launch.py"), "atk"]
    [notice] = outcome.notices
    assert ("既設のランチャーを維持" if existing else "既存のuv経路") in notice.message
    assert {
        "missing": "対象タグのCIと公開",
        "dirty": "Gitの状態とクレートの未公開変更",
        "connect": "certificate verification failed",
    }[failure] in notice.message


def _track(repo: pathlib.Path, upstream: str) -> None:
    git_repository.run_git(repo, "remote", "add", "origin", str(repo))
    git_repository.run_git(repo, "update-ref", f"refs/remotes/origin/{upstream}", "HEAD")
    git_repository.run_git(repo, "branch", "--set-upstream-to", f"origin/{upstream}")


@pytest.mark.parametrize("existing", [False, True])
def test_master_upstream_missing_release_fails_without_replacing(launcher_tree: pathlib.Path, existing: bool) -> None:
    _track(launcher_tree, "master")
    git_tree = git_repository.git_output(launcher_tree, "rev-parse", "HEAD:rust/atk-launcher")
    destination = pathlib.Path.home() / ".local" / "bin" / _NAME
    if existing:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"existing launcher")
    requests: list[str] = []

    def missing(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(missing)) as client:
        outcome = mod.setup_atk_launcher(launcher_tree, client=client)

    assert outcome.failure is not None and f"atk-launcher-{git_tree}" in outcome.failure
    assert not outcome.changed
    assert requests == [f"https://github.com/ak110/dotfiles/releases/download/atk-launcher-{git_tree}/{_ASSET}"]
    assert destination.exists() is existing
    if existing:
        assert destination.read_bytes() == b"existing launcher"


@pytest.mark.parametrize("upstream", ["develop", "upgrade-check"])
def test_missing_release_outside_master_upstream_keeps_notice(launcher_tree: pathlib.Path, upstream: str) -> None:
    _track(launcher_tree, upstream)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404))) as client:
        outcome = mod.setup_atk_launcher(launcher_tree, client=client)
    assert outcome.failure is None and not outcome.changed
    [notice] = outcome.notices
    assert "対象タグのCIと公開" in notice.message


@pytest.mark.parametrize("failure", [429, 500, httpx.ConnectError, httpx.ReadTimeout])
def test_transient_failure_is_retried_until_release_is_installed(
    launcher_tree: pathlib.Path, failure: int | type[httpx.TransportError]
) -> None:
    _track(launcher_tree, "master")
    requests: list[str] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if len(requests) < 3:
            if isinstance(failure, int):
                return httpx.Response(failure)
            raise failure("一時的な通信障害", request=request)
        return httpx.Response(200, content=_CONTENT)

    with httpx.Client(transport=httpx.MockTransport(flaky)) as client:
        assert mod.setup_atk_launcher(launcher_tree, client=client).changed
    assert len(requests) == 3
    assert (pathlib.Path.home() / ".local" / "bin" / _NAME).read_bytes() == _CONTENT


def test_develop_installs_prerelease_matching_same_tree_and_reuses_it(launcher_tree: pathlib.Path) -> None:
    git_repository.run_git(launcher_tree, "switch", "-c", "develop")
    git_tree = git_repository.git_output(launcher_tree, "rev-parse", "HEAD:rust/atk-launcher")
    requests: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if f"/atk-launcher-develop-{git_tree}/" in request.url.path:
            return httpx.Response(200, content=_CONTENT)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        assert mod.setup_atk_launcher(launcher_tree, client=client).changed
        assert not mod.setup_atk_launcher(launcher_tree, client=client).changed
    assert requests == [
        f"https://github.com/ak110/dotfiles/releases/download/atk-launcher-{git_tree}/{_ASSET}",
        f"https://github.com/ak110/dotfiles/releases/download/atk-launcher-develop-{git_tree}/{_ASSET}",
    ]


def test_invalid_release_leaves_existing_binary(launcher_tree: pathlib.Path) -> None:
    destination = pathlib.Path.home() / ".local" / "bin" / _NAME
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"existing launcher")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text="<html>"))) as client:
        result = mod.setup_atk_launcher(launcher_tree, client=client)
    assert not result.changed
    assert result.failure is None
    assert destination.read_bytes() == b"existing launcher"


@pytest.mark.skipif(sys.platform != "win32", reason="Windowsの実ファイルの共有モードを検証する")
def test_in_use_windows_launcher_is_preserved_until_next_update(launcher_tree: pathlib.Path) -> None:
    destination = pathlib.Path.home() / ".local" / "bin" / _NAME
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"existing launcher")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=_CONTENT))
    with httpx.Client(transport=transport) as client:
        with destination.open("rb") as in_use:
            result = mod.setup_atk_launcher(launcher_tree, client=client)
            assert not result.changed
            assert result.notices
            assert in_use.read() == b"existing launcher"
            assert destination.read_bytes() == b"existing launcher"
        assert mod.setup_atk_launcher(launcher_tree, client=client).changed
    assert destination.read_bytes() == _CONTENT


@pytest.mark.usefixtures("own_process_tree")
def test_plugin_manifests_fall_back_until_launcher_is_replaced(
    manifest_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(release_binary.platform, "machine", lambda: "AMD64")
    crate = manifest_root / _MANIFEST
    crate.parent.mkdir(parents=True)
    crate.write_text('[package]\nname = "atk-launcher"\n', encoding="utf-8")
    for name in ("README.md", "LICENSE"):
        (manifest_root / "agent-toolkit" / name).touch()
    (manifest_root / codex_plugin_manifests.MCP_SOURCE).write_text(
        '{"mcpServers":{"agents_server":{"command":"uv"}}}', encoding="utf-8"
    )
    git_repository.commit_all(manifest_root, "initial")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=_CONTENT + b"old"))) as client:
        assert mod.setup_atk_launcher(manifest_root, client=client).changed
    launcher = mod.BINARY.install_path
    crate.with_name("main.rs").write_text("fn main() {}", encoding="utf-8")
    git_repository.commit_all(manifest_root, "new launcher")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=_CONTENT + b"new"))) as client:
        with monkeypatch.context() as locked:
            locked.setattr(release_binary.common, "atomic_write_bytes", lambda *args, **kwargs: False)
            assert not mod.setup_atk_launcher(manifest_root, client=client).changed
        assert launcher.read_bytes() == _CONTENT + b"old"
        for native in (False, True):
            if native:
                assert mod.setup_atk_launcher(manifest_root, client=client).changed
            assert codex_plugin_manifests.sync_install(manifest_root).changed
            local = codex_plugin_manifests.local_release(manifest_root)
            assert local is not None
            codex = local / codex_plugin_manifests.CODEX_PLUGIN_ROOT_TARGET
            agy = antigravity_plugin.outputs(local)
            for hooks, mcp in (
                (
                    (local / codex_plugin_manifests.HOOKS_SOURCE).read_bytes(),
                    (local / codex_plugin_manifests.MCP_SOURCE).read_bytes(),
                ),
                ((codex / "hooks/hooks.codex.json").read_bytes(), (codex / ".mcp.codex.json").read_bytes()),
                (agy[pathlib.Path("hooks.json")][0], agy[pathlib.Path("mcp_config.json")][0]),
            ):
                assert (b"atk-launcher" in hooks) is native
                assert json.loads(mcp)["mcpServers"]["agents_server"]["command"] == (str(launcher) if native else "uv")
