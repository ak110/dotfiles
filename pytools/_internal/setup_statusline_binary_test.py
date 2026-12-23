import collections.abc
import hashlib
import subprocess
import sys
import typing
from pathlib import Path

import httpx
import pytest

from pytools._internal import http_retry, post_apply_outcome
from pytools._internal import setup_statusline_binary as mod


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _without_working_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CHEZMOI_WORKING_TREE", raising=False)
    monkeypatch.delenv("DOTFILES_STATUSLINE_DOWNLOAD_URL", raising=False)
    monkeypatch.setattr(mod.common, "find_dotfiles_root", lambda: None)
    monkeypatch.setattr(http_retry.time, "sleep", lambda _seconds: None)


_VERSION = "1.2.3"
_RELEASE = (b"MZ" if sys.platform == "win32" else b"\x7fELF") + b"RELEASE"
_RELEASE_URL = f"https://github.com/ak110/dotfiles/releases/download/statusline-v{_VERSION}/{mod._ASSET_NAME}"  # noqa: SLF001


def _git(repo: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=True,
        encoding="utf-8",
        errors="replace",
    )


def _make_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _git(tmp_path, ["init", "--initial-branch=master", str(repo)])
    _git(repo, ["config", "user.email", "test@example.invalid"])
    _git(repo, ["config", "user.name", "test"])
    manifest = repo / "rust" / "claude-statusline" / "Cargo.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(f"[package]\nname = 'claude-statusline'\nversion = '{_VERSION}'\n", encoding="utf-8")
    _git(repo, ["add", "rust/claude-statusline/Cargo.toml"])
    _git(repo, ["commit", "-m", "initial"])
    _git(repo, ["switch", "-c", "develop"])
    _git(repo, ["update-ref", "refs/remotes/origin/master", "HEAD"])
    return repo


def _write_statusline_change(repo: Path) -> None:
    manifest = repo / "rust" / "claude-statusline" / "Cargo.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8") + "description = 'changed'\n", encoding="utf-8")


def _commit_statusline_change(repo: Path) -> None:
    _write_statusline_change(repo)
    _git(repo, ["add", "rust/claude-statusline/Cargo.toml"])
    _git(repo, ["commit", "-m", "change"])


def _stage_statusline_change(repo: Path) -> None:
    _write_statusline_change(repo)
    _git(repo, ["add", "rust/claude-statusline/Cargo.toml"])


def _prepare_install_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path, Path]:
    install_dir = tmp_path / "install"
    install_path = install_dir / ("claude-statusline.exe" if mod.sys.platform == "win32" else "claude-statusline")
    marker_path = install_dir / ".claude-statusline.release"
    monkeypatch.setattr(mod, "_INSTALL_DIR", install_dir)
    monkeypatch.setattr(mod, "_INSTALL_PATH", install_path)
    monkeypatch.setattr(mod, "_MARKER_PATH", marker_path)
    return install_dir, install_path, marker_path


class _GitAndMiseStub:
    def __init__(self, *, build_returncode: int = 0, write_artifact: bool = True) -> None:
        self.build_returncode = build_returncode
        self.write_artifact = write_artifact
        self.build_calls: list[dict[str, typing.Any]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mod.common, "run_subprocess", self.run)
        monkeypatch.setattr(mod.setup_mise, "find_mise_binary", lambda: Path("/fake/mise"))

    def run(self, command: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        if command[0] == "git":
            cwd = kwargs.get("cwd")
            assert isinstance(cwd, Path)
            return subprocess.run(
                command,
                cwd=cwd,
                capture_output=True,
                check=False,
                encoding="utf-8",
                errors="replace",
            )
        self.build_calls.append({"command": command, "kwargs": kwargs})
        cwd = kwargs.get("cwd")
        assert isinstance(cwd, Path)
        if self.write_artifact and self.build_returncode == 0:
            artifact = (
                cwd
                / "rust"
                / "claude-statusline"
                / "target"
                / "release"
                / ("claude-statusline.exe" if mod.sys.platform == "win32" else "claude-statusline")
            )
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_bytes(b"LOCAL")
        return subprocess.CompletedProcess(command, self.build_returncode, "", "build failed")


def _assert_local_build(stub: _GitAndMiseStub, repo: Path) -> None:
    assert len(stub.build_calls) == 1
    record = stub.build_calls[0]
    assert record["command"] == [
        "/fake/mise",
        "exec",
        "--",
        "cargo",
        "build",
        "--release",
        "--locked",
        "--manifest-path",
        "rust/claude-statusline/Cargo.toml",
    ]
    assert record["kwargs"]["cwd"] == repo


_TRACKED_CHANGE_PREPARERS: tuple[tuple[str, collections.abc.Callable[[Path], None]], ...] = (
    ("committed", _commit_statusline_change),
    ("staged", _stage_statusline_change),
    ("unstaged", _write_statusline_change),
)


def _assert_not_updated(outcome: post_apply_outcome.PostApplyOutcome) -> None:
    assert not outcome.changed
    assert outcome.failure is None
    assert len(outcome.notices) == 1
    notice = outcome.notices[0]
    assert notice.warning
    assert "バイナリを更新できず" in notice.message
    assert "`update-dotfiles`を再実行する" in notice.message


@pytest.mark.parametrize(
    ("_state", "prepare_change"),
    _TRACKED_CHANGE_PREPARERS,
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_develop_builds_for_all_tracked_change_states(
    _state: str,
    prepare_change: collections.abc.Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    del _state
    repo = _make_git_repo(tmp_path)
    prepare_change(repo)
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)
    install_path.parent.mkdir(parents=True)
    install_path.write_bytes(b"OLD")
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    stub = _GitAndMiseStub()
    stub.install(monkeypatch)

    assert mod.run().changed is True

    assert install_path.read_bytes() == b"LOCAL"
    _assert_local_build(stub, repo)


def test_develop_builds_for_nonignored_untracked_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    untracked = repo / "rust" / "claude-statusline" / "local-config.toml"
    untracked.write_text("local\n", encoding="utf-8")
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)
    stub = _GitAndMiseStub()
    stub.install(monkeypatch)
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))

    assert mod.run().changed is True

    assert install_path.read_bytes() == b"LOCAL"
    _assert_local_build(stub, repo)


def test_develop_without_statusline_diff_uses_release_download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, content=_RELEASE)

    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    monkeypatch.setattr(mod.setup_mise, "find_mise_binary", lambda: pytest.fail("miseを呼び出している"))

    with _client(handler) as client:
        assert mod.run(client=client).changed is True

    assert install_path.read_bytes() == _RELEASE
    assert requested_urls == [_RELEASE_URL]


def test_develop_without_mise_uses_release_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo = _make_git_repo(tmp_path)
    _write_statusline_change(repo)
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_RELEASE)

    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    monkeypatch.setattr(mod.setup_mise, "find_mise_binary", lambda: None)

    with _client(handler) as client:
        assert mod.run(client=client).changed is True

    assert install_path.read_bytes() == _RELEASE
    assert "miseが見つからないため、origin/masterのバージョンのGitHub Releaseを取得します" in caplog.text


def test_ignored_untracked_file_uses_release_download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    gitignore = repo / ".gitignore"
    gitignore.write_text("rust/claude-statusline/ignored.toml\n", encoding="utf-8")
    _git(repo, ["add", ".gitignore"])
    _git(repo, ["commit", "-m", "ignore"])
    (repo / "rust" / "claude-statusline" / "ignored.toml").write_text("ignored\n", encoding="utf-8")
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_RELEASE)

    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    monkeypatch.setattr(mod.setup_mise, "find_mise_binary", lambda: pytest.fail("miseを呼び出している"))

    with _client(handler) as client:
        assert mod.run(client=client).changed is True
    assert install_path.read_bytes() == _RELEASE


def test_non_develop_branch_uses_release_download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    _git(repo, ["switch", "master"])
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_RELEASE)

    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    monkeypatch.setattr(mod.setup_mise, "find_mise_binary", lambda: pytest.fail("miseを呼び出している"))

    with _client(handler) as client:
        assert mod.run(client=client).changed is True
    assert install_path.read_bytes() == _RELEASE


def test_non_git_working_tree_uses_release_download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    working_tree = tmp_path / "not-repository"
    manifest = working_tree / "rust" / "claude-statusline" / "Cargo.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(f"[package]\nversion = '{_VERSION}'\n", encoding="utf-8")
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_RELEASE)

    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(working_tree))
    monkeypatch.setattr(mod.setup_mise, "find_mise_binary", lambda: pytest.fail("miseを呼び出している"))

    with _client(handler) as client:
        assert mod.run(client=client).changed is True
    assert install_path.read_bytes() == _RELEASE


def test_missing_origin_master_skips_without_release_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """developでorigin/masterを解決できない場合はReleaseへ切り替えず失敗する。"""
    repo = _make_git_repo(tmp_path)
    _git(repo, ["update-ref", "-d", "refs/remotes/origin/master"])
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))

    with caplog.at_level("WARNING"):
        _assert_not_updated(mod.run())
    assert "origin/master" in caplog.text

    assert not install_path.exists()


def test_build_failure_preserves_existing_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """ローカルビルド失敗時は既存バイナリを保持する。"""
    repo = _make_git_repo(tmp_path)
    _write_statusline_change(repo)
    _, install_path, marker_path = _prepare_install_paths(monkeypatch, tmp_path)
    install_path.parent.mkdir(parents=True)
    install_path.write_bytes(b"OLD")
    marker_path.write_text("statusline-v1.2.3 old\n", encoding="utf-8")
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    stub = _GitAndMiseStub(build_returncode=1)
    stub.install(monkeypatch)

    with caplog.at_level("WARNING"):
        _assert_not_updated(mod.run())
    assert "ビルド" in caplog.text

    assert install_path.read_bytes() == b"OLD"
    assert marker_path.read_text(encoding="utf-8") == "statusline-v1.2.3 old\n"


def test_missing_build_artifact_preserves_existing_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """ビルド成果物の読取失敗時は既存バイナリを保持する。"""
    repo = _make_git_repo(tmp_path)
    _write_statusline_change(repo)
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)
    install_path.parent.mkdir(parents=True)
    install_path.write_bytes(b"OLD")
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    stub = _GitAndMiseStub(write_artifact=False)
    stub.install(monkeypatch)

    with caplog.at_level("WARNING"):
        _assert_not_updated(mod.run())

    assert install_path.read_bytes() == b"OLD"


def test_atomic_replace_failure_preserves_existing_binary_and_invalidates_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo = _make_git_repo(tmp_path)
    _write_statusline_change(repo)
    _, install_path, marker_path = _prepare_install_paths(monkeypatch, tmp_path)
    install_path.parent.mkdir(parents=True)
    install_path.write_bytes(b"OLD")
    marker_path.write_text("statusline-v1.2.3 old\n", encoding="utf-8")
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    stub = _GitAndMiseStub()
    stub.install(monkeypatch)

    def fail_atomic_write(_path: Path, _content: bytes, **_kwargs: typing.Any) -> bool:
        return False

    monkeypatch.setattr(mod.common, "atomic_write_bytes", fail_atomic_write)

    with caplog.at_level("WARNING"):
        _assert_not_updated(mod.run())
    assert "配置" in caplog.text

    assert install_path.read_bytes() == b"OLD"
    assert not marker_path.exists()


def _track(repo: Path, upstream: str) -> None:
    _git(repo, ["remote", "add", "origin", str(repo)])
    _git(repo, ["update-ref", f"refs/remotes/origin/{upstream}", "HEAD"])
    _git(repo, ["branch", "--set-upstream-to", f"origin/{upstream}"])


def _master_tree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = _make_git_repo(tmp_path)
    _git(repo, ["switch", "master"])
    _track(repo, "master")
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    monkeypatch.setattr(mod.setup_mise, "find_mise_binary", lambda: pytest.fail("miseを呼び出している"))
    _, install_path, marker_path = _prepare_install_paths(monkeypatch, tmp_path)
    return repo, install_path, marker_path


def test_master_upstream_downloads_named_release_and_skips_same_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, install_path, marker_path = _master_tree(monkeypatch, tmp_path)
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, content=_RELEASE)

    with _client(handler) as client:
        assert mod.run(client=client).changed is True
        assert marker_path.read_text(encoding="utf-8").startswith(f"statusline-v{_VERSION} ")
        assert mod.run(client=client) == post_apply_outcome.PostApplyOutcome()
        install_path.write_bytes(b"BROKEN")
        assert mod.run(client=client).changed is True

    assert install_path.read_bytes() == _RELEASE
    assert requested_urls == [_RELEASE_URL, _RELEASE_URL]


def test_release_write_failure_keeps_binary_with_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _, install_path, _ = _master_tree(monkeypatch, tmp_path)
    install_path.parent.mkdir(parents=True)
    install_path.write_bytes(b"OLD")
    monkeypatch.setattr(mod.common, "atomic_write_bytes", lambda *_args, **_kwargs: False)

    with caplog.at_level("WARNING"), _client(lambda _request: httpx.Response(200, content=_RELEASE)) as client:
        _assert_not_updated(mod.run(client=client))
    assert "バイナリの配置に失敗" in caplog.text

    assert install_path.read_bytes() == b"OLD"


def test_master_upstream_missing_release_fails_without_replacing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _, install_path, _ = _master_tree(monkeypatch, tmp_path)
    install_path.parent.mkdir(parents=True)
    install_path.write_bytes(b"OLD")
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(404)

    with _client(handler) as client:
        outcome = mod.run(client=client)

    assert outcome.failure is not None and f"statusline-v{_VERSION}" in outcome.failure
    assert not outcome.changed
    assert requested_urls == [_RELEASE_URL]
    assert install_path.read_bytes() == b"OLD"


@pytest.mark.parametrize("upstream", ["develop", "upgrade-check"])
def test_missing_release_outside_master_upstream_keeps_binary_with_notice(
    upstream: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _make_git_repo(tmp_path)
    _git(repo, ["switch", "-c", upstream] if upstream != "develop" else ["switch", "develop"])
    _track(repo, upstream)
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    _, install_path, _ = _prepare_install_paths(monkeypatch, tmp_path)
    install_path.parent.mkdir(parents=True)
    install_path.write_bytes(b"OLD")

    with _client(lambda _request: httpx.Response(404)) as client:
        outcome = mod.run(client=client)

    assert outcome.failure is None and not outcome.changed
    [notice] = outcome.notices
    assert notice.message == (
        f"statusline: 対応するCI成果物が見つからない（statusline-v{_VERSION}）。"
        "対象タグのCIと公開の状態を確認する。既存のバイナリを維持した。"
    )
    assert install_path.read_bytes() == b"OLD"


@pytest.mark.parametrize("failure", [429, 500, 503, httpx.ConnectError, httpx.ReadTimeout])
def test_transient_failure_is_retried_until_release_is_installed(
    failure: int | type[httpx.TransportError], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, install_path, _ = _master_tree(monkeypatch, tmp_path)
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if len(requested_urls) < 4:
            if isinstance(failure, int):
                return httpx.Response(failure)
            raise failure("一時的な通信障害", request=request)
        return httpx.Response(200, content=_RELEASE)

    with _client(handler) as client:
        assert mod.run(client=client).changed is True
    assert requested_urls == [_RELEASE_URL] * 4
    assert install_path.read_bytes() == _RELEASE


def test_persistent_transient_failure_warns_and_keeps_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _, install_path, _ = _master_tree(monkeypatch, tmp_path)
    install_path.parent.mkdir(parents=True)
    install_path.write_bytes(b"OLD")
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        raise httpx.ConnectError("boom", request=request)

    with caplog.at_level("WARNING"), _client(handler) as client:
        _assert_not_updated(mod.run(client=client))
    assert len(requested_urls) == 4
    assert "バイナリ取得に失敗" in caplog.text
    assert install_path.read_bytes() == b"OLD"


def test_develop_without_mise_downloads_origin_master_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    manifest = repo / "rust" / "claude-statusline" / "Cargo.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(_VERSION, "9.9.9"), encoding="utf-8")
    _prepare_install_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(repo))
    monkeypatch.setattr(mod.setup_mise, "find_mise_binary", lambda: None)
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, content=_RELEASE)

    with _client(handler) as client:
        assert mod.run(client=client).changed is True
    assert requested_urls == [_RELEASE_URL]


def test_unknown_working_tree_warns_without_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _prepare_install_paths(monkeypatch, tmp_path)

    def handler(_request: httpx.Request) -> httpx.Response:
        pytest.fail("取得するリリースを特定できないまま取得している")

    with caplog.at_level("WARNING"), _client(handler) as client:
        _assert_not_updated(mod.run(client=client))
    assert "取得するリリースを特定できない" in caplog.text


def test_override_url_is_used_when_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _prepare_install_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("DOTFILES_STATUSLINE_DOWNLOAD_URL", "http://127.0.0.1:9/override")
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, content=_RELEASE)

    with _client(handler) as client:
        assert mod.run(client=client).changed is True
    assert requested_urls == ["http://127.0.0.1:9/override"]


def test_page_returned_instead_of_binary_is_not_installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """プロキシが成功の応答で返す案内のページを配置せず、過去に配置した時は取り直す。  pyfltr: allow-comment"""
    page = b"<html>proxy</html>"
    _, install_path, marker_path = _master_tree(monkeypatch, tmp_path)
    install_path.parent.mkdir(parents=True)
    install_path.write_bytes(page)
    marker_path.write_text(f"statusline-v{_VERSION} {hashlib.sha256(page).hexdigest()}\n", encoding="utf-8")
    with _client(lambda _request: httpx.Response(200, content=_RELEASE)) as client:
        assert mod.run(client=client).changed
    marker_path.unlink()
    with _client(lambda _request: httpx.Response(200, content=page)) as client:
        _assert_not_updated(mod.run(client=client))
    assert install_path.read_bytes() == _RELEASE
