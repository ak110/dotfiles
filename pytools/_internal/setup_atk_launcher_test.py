import os
import pathlib
import subprocess
import sys
import typing

import httpx
import pytest
from agent_toolkit._testing import git_repository

from pytools._internal import setup_atk_launcher as mod

pytestmark = pytest.mark.skipif(sys.platform not in {"linux", "win32"}, reason="ランチャー配布の対象OSではない")

_MANIFEST = "rust/atk-launcher/Cargo.toml"
_CONTENT = b"MZfixture" if sys.platform == "win32" else b"\x7fELFfixture"
_ASSET = "atk-launcher-x86_64-pc-windows-msvc.exe" if sys.platform == "win32" else "atk-launcher-x86_64-unknown-linux-musl"
_NAME = "atk-launcher.exe" if sys.platform == "win32" else "atk-launcher"


@pytest.fixture
def launcher_tree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(mod.platform, "machine", lambda: "AMD64")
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

    assert requests == [f"https://github.com/ak110/dotfiles/releases/download/atk-launcher-{git_tree}/{_ASSET}"] * 2


@pytest.mark.parametrize("unpublished", ["404", "worktree"], ids=["unpublished-commit", "dirty-crate"])
def test_builds_current_source_when_no_matching_release(
    launcher_tree: pathlib.Path, monkeypatch: pytest.MonkeyPatch, unpublished: str
) -> None:
    if unpublished == "worktree":
        (launcher_tree / _MANIFEST).write_text('[package]\nname = "changed"\n', encoding="utf-8")
    monkeypatch.setattr(mod.setup_mise_binary, "find_mise_binary", lambda: pathlib.Path("mise"))
    original = mod.common.run_subprocess
    requests: list[str] = []
    builds: list[list[str]] = []

    def run(command: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str] | None:
        if command[0] == "git":
            return original(command, **kwargs)
        builds.append(command)
        target = "x86_64-pc-windows-msvc" if sys.platform == "win32" else "x86_64-unknown-linux-gnu"
        artifact = launcher_tree / "rust" / "atk-launcher" / "target" / target / "release" / _NAME
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(_CONTENT)
        assert kwargs["cwd"] == launcher_tree
        assert command == [
            "mise",
            "exec",
            "--",
            "cargo",
            "build",
            "--release",
            "--locked",
            "--manifest-path",
            _MANIFEST,
            "--target",
            target,
            "--target-dir",
            "rust/atk-launcher/target",
        ]
        return subprocess.CompletedProcess(command, 0)

    def missing(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(404)

    monkeypatch.setattr(mod.common, "run_subprocess", run)
    with httpx.Client(transport=httpx.MockTransport(missing)) as client:
        assert mod.setup_atk_launcher(launcher_tree, client=client).changed
    assert len(requests) == (1 if unpublished == "404" else 0)
    assert len(builds) == 1
    assert (pathlib.Path.home() / ".local" / "bin" / _NAME).read_bytes() == _CONTENT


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
            assert result.deferred
            assert in_use.read() == b"existing launcher"
            assert destination.read_bytes() == b"existing launcher"
        assert mod.setup_atk_launcher(launcher_tree, client=client).changed
    assert destination.read_bytes() == _CONTENT
