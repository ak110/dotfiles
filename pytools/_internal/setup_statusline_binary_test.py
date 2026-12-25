import pathlib
import sys

import httpx
import pytest
from agent_toolkit._testing import git_repository

from pytools._internal import release_binary
from pytools._internal import setup_statusline_binary as mod

pytestmark = [
    pytest.mark.windows,
    pytest.mark.skipif(sys.platform not in {"linux", "win32"}, reason="statusLine配布の対象OSではない"),
]

_CONTENT = (b"MZ" if sys.platform == "win32" else b"\x7fELF") + b"RELEASE"


@pytest.fixture(name="tree")
def _tree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(release_binary.platform, "machine", lambda: "AMD64")
    monkeypatch.delenv("DOTFILES_STATUSLINE_DOWNLOAD_URL", raising=False)
    repo = git_repository.init_repository(
        tmp_path / "repo",
        files={"rust/claude-statusline/Cargo.toml": '[package]\nname = "claude-statusline"\n'},
        commit_message="initial",
    )
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    return repo


def _client(requests: list[str], *published: str) -> httpx.Client:
    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, content=_CONTENT) if str(request.url).endswith(published) else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(serve))


def test_develop_replaces_the_binary_without_building(tree: pathlib.Path) -> None:
    git_repository.run_git(tree, "switch", "-c", "develop")
    oid = git_repository.git_output(tree, "rev-parse", "HEAD:rust/claude-statusline")
    installed = mod.BINARY.install_path
    installed.parent.mkdir(parents=True, exist_ok=True)
    installed.write_bytes(b"previous")
    asset = mod.BINARY.assets[sys.platform]
    base = "https://github.com/ak110/dotfiles/releases/download"
    requests: list[str] = []
    develop = f"{base}/claude-statusline-develop-{oid}/{asset}"

    with _client(requests, develop) as client:
        assert mod.run(client).changed
        assert not mod.run(client).changed

    assert installed.read_bytes() == _CONTENT
    assert requests == [f"{base}/claude-statusline-{oid}/{asset}", develop]


def test_missing_release_fails_only_on_the_master_upstream(tree: pathlib.Path) -> None:
    with _client([], "none") as client:
        outcome = mod.run(client)
        assert outcome.failure is None and "対応するCI成果物が見つからない" in outcome.notices[0].message
        assert "statusLineは空表示になる" in outcome.notices[0].message
        git_repository.run_git(tree, "remote", "add", "origin", str(tree))
        git_repository.run_git(tree, "update-ref", "refs/remotes/origin/master", "HEAD")
        git_repository.run_git(tree, "branch", "--set-upstream-to", "origin/master")
        failure = mod.run(client).failure
    assert failure is not None and "claude-statusline" in failure


def test_override_url_is_used_without_a_working_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release_binary.platform, "machine", lambda: "AMD64")
    monkeypatch.delenv("CHEZMOI_WORKING_TREE", raising=False)
    monkeypatch.setattr(mod.common, "find_dotfiles_root", lambda: None)
    monkeypatch.setenv("DOTFILES_STATUSLINE_DOWNLOAD_URL", "http://127.0.0.1:9/override")
    requests: list[str] = []
    with _client(requests, "/override") as client:
        assert mod.run(client).changed
        monkeypatch.delenv("DOTFILES_STATUSLINE_DOWNLOAD_URL")
        assert "作業ツリーを特定できない" in mod.run(client).notices[0].message
    assert requests == ["http://127.0.0.1:9/override"]
