"""claude-statuslineバイナリ（Rust製）のダウンロード・配置。

`chezmoi apply`後処理（`pytools.post_apply`）から呼ばれる。GitHub ReleaseのCI成果物を
`~/.local/bin/`配下へ配置し、statusLineをPython(uv run)起動から
Rustバイナリ直接起動へ置き換える。
"""

import contextlib
import dataclasses
import hashlib
import logging
import os
import pathlib
import subprocess
import sys
import tomllib

from agent_toolkit._common import dotfiles_mode
lazy import httpx

from pytools._internal import common, http_retry, log_format, post_apply_outcome, setup_mise

logger = logging.getLogger(__name__)

_REPO = "ak110/dotfiles"
# 配布物の名前は`.github/workflows/release-statusline.yaml`が公開する名前と一致させる。
# 一致はリポジトリ直下の`claude_statusline_invariant_test.py`が確かめる。
ASSET_NAME_POSIX = "claude-statusline-x86_64-unknown-linux-gnu"
ASSET_NAME_WINDOWS = "claude-statusline-x86_64-pc-windows-msvc.exe"
_ASSET_NAME = ASSET_NAME_WINDOWS if sys.platform == "win32" else ASSET_NAME_POSIX
_RELEASE_URL = f"https://github.com/{_REPO}/releases/download"
_INSTALL_DIR = pathlib.Path.home() / ".local" / "bin"
_INSTALL_PATH = _INSTALL_DIR / ("claude-statusline.exe" if sys.platform == "win32" else "claude-statusline")
_MARKER_PATH = _INSTALL_DIR / ".claude-statusline.release"
_HTTP_TIMEOUT = 30.0
_DOWNLOAD_URL_ENV = "DOTFILES_STATUSLINE_DOWNLOAD_URL"
_STATUSLINE_DIR = pathlib.Path("rust/claude-statusline")
_STATUSLINE_MANIFEST = _STATUSLINE_DIR / "Cargo.toml"
_BUILD_DIR = _STATUSLINE_DIR / "target" / "release"
_GIT_TIMEOUT = 30.0
_BUILD_TIMEOUT = 600.0
_NOT_UPDATED = post_apply_outcome.PostApplyNotice(
    "statusline: バイナリを更新できず、既存のバイナリを使っている（未導入ならstatusLineは空表示になる）。"
    "途中の`statusline:`の警告にある原因（ネットワーク、Visual StudioやWindows SDKの更新中のビルドなど）を解消した後、"
    "`update-dotfiles`を再実行する",
)


def run(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    """claude-statuslineバイナリを配置する。

    `CHEZMOI_WORKING_TREE`が`develop`のGit作業ツリーを指し、
    `origin/master`との差分がある場合は、解決済みmiseからstatuslineをビルドする。
    それ以外の場合は、作業ツリーのバージョンに対応するGitHub Release（`statusline-v<version>`）から取得する。
    差分があってmiseがない場合は、作業ツリーのバージョンが未公開のため`origin/master`のバージョンを取得する。
    Gitの状態だけで開発ツリーと判定すると、ビルド手段を持たない環境でstatuslineの導入そのものが止まるためである。
    上流が`origin/master`の作業ツリーで対応するリリースがない場合は、リリース手順がマージ前の公開を保証するため、手順の破綻として失敗にする。
    上流がほかのbranchなら公開前のバージョンを指すことがあるため、通知だけにする。 pyfltr: allow-comment
    それ以外の判定・ビルド・取得・配置の失敗は警告を出力してスキップと数える。
    更新できなかった場合は、途中の警告に加えて終わりの案内にも出す（古いバイナリのまま終了0で終わるため）。
    """
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    try:
        development_tree = _find_development_tree()
        if development_tree is not None and (mise_bin := development_tree[1]) is not None:
            return post_apply_outcome.PostApplyOutcome(changed=_install_development_binary(development_tree[0], mise_bin))
    except (RuntimeError, OSError) as error:
        logger.warning(
            log_format.format_status(
                "statusline",
                f"作業ツリーからの導入に失敗（既存のバイナリを使う）: {error}。"
                "chezmoiの作業ツリーで`mise exec -- cargo build --release "
                "--locked --manifest-path rust/claude-statusline/Cargo.toml`を実行した後、"
                "`update-dotfiles`を再実行する",
            ),
        )
        return post_apply_outcome.PostApplyOutcome(notices=(_NOT_UPDATED,))
    if override := os.environ.get(_DOWNLOAD_URL_ENV):
        return _download_release(_Release(override, override, follows_master=False), client)
    try:
        release = _find_release(from_master=development_tree is not None)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
        logger.warning(
            log_format.format_status(
                "statusline",
                f"取得するリリースを特定できない（既存のバイナリを使う）: {error}。"
                "chezmoiの作業ツリーの`rust/claude-statusline/Cargo.toml`とGitの状態を確認し、`update-dotfiles`を再実行する",
            ),
        )
        return post_apply_outcome.PostApplyOutcome(notices=(_NOT_UPDATED,))
    return _download_release(release, client)


@dataclasses.dataclass(frozen=True)
class _Release:
    name: str
    url: str
    follows_master: bool


def _find_release(*, from_master: bool) -> _Release:
    working_tree_value = os.environ.get("CHEZMOI_WORKING_TREE")
    working_tree = pathlib.Path(working_tree_value) if working_tree_value else common.find_dotfiles_root()
    if working_tree is None:
        raise RuntimeError("dotfilesの作業ツリーを特定できない")
    if from_master:
        shown = _run_git(working_tree, ["show", f"origin/master:{_STATUSLINE_MANIFEST.as_posix()}"])
        if shown is None or shown.returncode != 0:
            raise RuntimeError(f"origin/masterのstatuslineのバージョン取得に失敗: {common.format_cli_error(shown)}")
        manifest = shown.stdout
        follows_master = False
    else:
        manifest = (working_tree / _STATUSLINE_MANIFEST).read_text(encoding="utf-8")
        upstream = _run_git(working_tree, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
        follows_master = upstream is not None and upstream.returncode == 0 and upstream.stdout.strip() == "origin/master"
    version = tomllib.loads(manifest)["package"]["version"]
    if not isinstance(version, str) or not version:
        raise ValueError(f"{_STATUSLINE_MANIFEST.as_posix()}のpackage.versionが文字列でない")
    tag = f"statusline-v{version}"
    return _Release(tag, f"{_RELEASE_URL}/{tag}/{_ASSET_NAME}", follows_master=follows_master)


def _find_development_tree() -> tuple[pathlib.Path, pathlib.Path | None] | None:
    # `find_dotfiles_root()`を使わず`CHEZMOI_WORKING_TREE`を読む。
    # 値が作業ツリーの位置に加えて「chezmoiから起動された」ことの判定を兼ね、
    # `dotfiles-post-apply`の単独実行ではローカルビルドを判定せずGitHub Releaseから取得するためである。
    working_tree_value = os.environ.get("CHEZMOI_WORKING_TREE")
    if not working_tree_value:
        return None
    working_tree = pathlib.Path(working_tree_value)

    repository = _run_git(working_tree, ["rev-parse", "--show-toplevel"])
    if repository is None or repository.returncode != 0:
        return None

    branch = _run_git(working_tree, ["branch", "--show-current"])
    if branch is None or branch.returncode != 0:
        raise RuntimeError(f"Gitの現在branch取得に失敗: {common.format_cli_error(branch)}")
    if (branch.stdout or "").strip() != "develop":
        return None

    origin_master = _run_git(working_tree, ["rev-parse", "--verify", "origin/master^{commit}"])
    if origin_master is None or origin_master.returncode != 0:
        raise RuntimeError(f"origin/masterの解決に失敗: {common.format_cli_error(origin_master)}")

    tracked_diff = _run_git(working_tree, ["diff", "--quiet", "origin/master", "--", str(_STATUSLINE_DIR)])
    if tracked_diff is None or tracked_diff.returncode not in (0, 1):
        raise RuntimeError(f"statusline差分の確認に失敗: {common.format_cli_error(tracked_diff)}")
    if tracked_diff.returncode == 0:
        untracked = _run_git(working_tree, ["ls-files", "--others", "--exclude-standard", "--", str(_STATUSLINE_DIR)])
        if untracked is None or untracked.returncode != 0:
            raise RuntimeError(f"statuslineの未追跡ファイル確認に失敗: {common.format_cli_error(untracked)}")
        if not (untracked.stdout or "").strip():
            return None

    mise_bin = setup_mise.find_mise_binary()
    if mise_bin is None:
        logger.info(
            log_format.format_status(
                "statusline",
                "作業ツリーからのビルドに必要なmiseが見つからないため、"
                "origin/masterのバージョンのGitHub Releaseを取得します（対応不要）。",
            ),
        )
    return working_tree, mise_bin


def _run_git(
    working_tree: pathlib.Path,
    args: list[str],
) -> subprocess.CompletedProcess[str] | None:
    return common.run_subprocess(
        ["git", *args],
        timeout=_GIT_TIMEOUT,
        cwd=working_tree,
        tag="statusline",
    )


def _install_development_binary(working_tree: pathlib.Path, mise_bin: pathlib.Path) -> bool:
    build = common.run_subprocess(
        [
            str(mise_bin),
            "exec",
            "--",
            "cargo",
            "build",
            "--release",
            "--locked",
            "--manifest-path",
            str(_STATUSLINE_MANIFEST),
        ],
        timeout=_BUILD_TIMEOUT,
        cwd=working_tree,
        tag="statusline",
    )
    if build is None or build.returncode != 0:
        raise RuntimeError(f"作業ツリーでのstatuslineのビルドに失敗: {common.format_cli_error(build)}")

    artifact = working_tree / _BUILD_DIR / ("claude-statusline.exe" if sys.platform == "win32" else "claude-statusline")
    content = artifact.read_bytes()
    _MARKER_PATH.unlink(missing_ok=True)
    mode = None if sys.platform == "win32" else 0o755
    if not common.atomic_write_bytes(_INSTALL_PATH, content, mode=mode, tag="statusline"):
        raise RuntimeError(f"作業ツリーでビルドしたstatuslineの配置に失敗: {_INSTALL_PATH}")
    logger.info(log_format.format_status("statusline", f"作業ツリーでビルドしたバイナリを導入しました: {_INSTALL_PATH}"))
    return True


def _download_release(release: _Release, client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    """GitHub Releaseからclaude-statuslineバイナリを配置する。

    直リンク（`releases/download/<タグ>/`）は`api.github.com`名前空間を経由しないため、
    未認証のREST APIレート制限の対象外となる。名指しのタグの内容は変わらないため、
    取得したタグと内容のハッシュを記録し、同じタグで内容が一致すれば取得しない。 pyfltr: allow-comment
    書き込みは`common.atomic_write_bytes()`（同一ディレクトリの一時ファイル経由の原子的置換）を使い、
    権限設定・書き込み途中で失敗しても既存の実行可能なバイナリを破損状態へ置換しない。

    Args:
        release: 取得するリリース。
        client: テスト注入用。省略時は`_HTTP_TIMEOUT`をタイムアウトとする`httpx.Client`を生成する。
    """
    with contextlib.suppress(OSError, UnicodeError):
        if _MARKER_PATH.read_text(encoding="utf-8") == _release_marker(release.name, _INSTALL_PATH.read_bytes()):
            logger.info(log_format.format_status("statusline", f"{release.name}を利用中 ({_INSTALL_PATH})"))
            return post_apply_outcome.PostApplyOutcome()
    with (
        contextlib.nullcontext(client) if client is not None else httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=True)
    ) as active_client:
        try:
            _INSTALL_DIR.mkdir(parents=True, exist_ok=True)
            response = http_retry.get(active_client, release.url, timeout=_HTTP_TIMEOUT)
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                return _download_failed(error)
            missing = f"対応するCI成果物が見つからない（{release.name}）。"
            if release.follows_master:
                return post_apply_outcome.PostApplyOutcome(
                    failure=f"statusline: {missing}masterの取り込み前に公開されているはずのリリースが無い。",
                    next_action="GitHub Releaseに対象タグの配布物があるか確認し、`update-dotfiles`を再実行する",
                )
            return post_apply_outcome.PostApplyOutcome(
                notices=(
                    post_apply_outcome.PostApplyNotice(
                        f"statusline: {missing}対象タグのCIと公開の状態を確認する。既存のバイナリを維持した。",
                        command="update-dotfiles",
                    ),
                )
            )
        except Exception as error:  # noqa: BLE001  # 取得失敗は警告に残し、次回の更新で再試行する
            return _download_failed(error)
        mode = None if sys.platform == "win32" else 0o755
        if not common.atomic_write_bytes(_INSTALL_PATH, response.content, mode=mode, tag="statusline"):
            logger.warning(
                log_format.format_status(
                    "statusline",
                    f"バイナリの配置に失敗: {_INSTALL_PATH}。"
                    "直前の行にある書き込みの失敗の原因を解消し、`update-dotfiles`を再実行する",
                ),
            )
            return post_apply_outcome.PostApplyOutcome(notices=(_NOT_UPDATED,))
        common.atomic_write_text(_MARKER_PATH, _release_marker(release.name, response.content), tag="statusline")
        logger.info(log_format.format_status("statusline", f"インストール完了: {_INSTALL_PATH}（{release.name}）"))
        return post_apply_outcome.PostApplyOutcome(changed=True)


def _download_failed(error: Exception) -> post_apply_outcome.PostApplyOutcome:
    logger.warning(
        log_format.format_status(
            "statusline",
            f"バイナリ取得に失敗（statusLineは空表示になる）: {error}。`update-dotfiles`を再実行する",
        ),
    )
    return post_apply_outcome.PostApplyOutcome(notices=(_NOT_UPDATED,))


def _release_marker(release: str, content: bytes) -> str:
    return f"{release} {hashlib.sha256(content).hexdigest()}\n"
