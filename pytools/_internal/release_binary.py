import contextlib
import dataclasses
import hashlib
import logging
import os
import pathlib
import platform
import re
import subprocess
import sys

from agent_toolkit._common import atomic_file
lazy import httpx

from pytools._internal import common, http_retry, log_format, post_apply_outcome

logger = logging.getLogger(__name__)

_RELEASE_URL = "https://github.com/ak110/dotfiles/releases/download"
_GIT_TIMEOUT = 30.0


@dataclasses.dataclass(frozen=True)
class Binary:
    crate: str
    label: str
    # 配布物の名前は`scripts/rust_releases.py`が公開する名前と一致させる。 pyfltr: allow-comment(連動先)
    assets: dict[str, str]
    without: str

    @property
    def source(self) -> pathlib.Path:
        return pathlib.Path("rust") / self.crate

    @property
    def install_path(self) -> pathlib.Path:
        return _install_dir() / (f"{self.crate}.exe" if sys.platform == "win32" else self.crate)

    @property
    def marker_path(self) -> pathlib.Path:
        return _install_dir() / f".{self.crate}.release"


@dataclasses.dataclass(frozen=True)
class Installed:
    outcome: post_apply_outcome.PostApplyOutcome
    verified_content: bytes | None = None


def _install_dir() -> pathlib.Path:
    return pathlib.Path.home() / ".local" / "bin"


def install(
    repo_root: pathlib.Path, binary: Binary, *, client: httpx.Client | None = None, url: str | None = None
) -> Installed:
    asset = binary.assets.get(sys.platform)
    if asset is None or platform.machine().lower() not in {"amd64", "x86_64"}:
        return Installed(post_apply_outcome.PostApplyOutcome())
    destination = binary.install_path
    mode = None if sys.platform == "win32" else 0o755
    current = None
    with contextlib.suppress(OSError):
        if mode is None or os.access(destination, os.X_OK):
            current = destination.read_bytes()
    try:
        releases, follows_master = ((url,), False) if url is not None else _release_tags(repo_root, binary)
        if not releases:
            return _not_installed(
                binary,
                "Gitから配布タグを特定できない。Gitの状態とクレートの未公開変更を確認する。",
                existing=current is not None,
            )
        saved = ""
        with contextlib.suppress(OSError, UnicodeError):
            saved = binary.marker_path.read_text(encoding="utf-8")
        for release in releases:
            if current is not None and is_installed(saved, release, current):
                return Installed(post_apply_outcome.PostApplyOutcome(), current)
        for release in releases:
            content = _download(url or f"{_RELEASE_URL}/{release}/{asset}", client)
            if content is not None:
                break
        else:
            missing = f"対応するCI成果物が見つからない（{', '.join(releases)}）。"
            if follows_master:
                return Installed(
                    post_apply_outcome.PostApplyOutcome(
                        failure=f"{binary.crate}: {missing}masterの取り込み前に公開されているはずのリリースが無い。",
                        next_action="GitHub Releaseに対象タグの配布物があるか確認し、`update-dotfiles`を再実行する",
                    )
                )
            return _not_installed(binary, f"{missing}対象タグのCIと公開の状態を確認する。", existing=current is not None)
    except (RuntimeError, OSError, httpx.HTTPError) as error:
        return _not_installed(
            binary, f"CI成果物を取得できない: {error}。配布先と接続を確認する。", existing=current is not None
        )

    changed = current != content
    if changed and not common.atomic_write_bytes(destination, content, mode=mode, tag=binary.crate):
        return Installed(not_replaced(destination))
    try:
        atomic_file.atomic_write(binary.marker_path, marker(release, content).replace("\n", os.linesep))
    except OSError as error:
        logger.error("リリース情報の保存失敗: %s", error, extra=log_format.LOG_ONLY)
        action = (
            "保存先にあるディレクトリの内容を確認し、別の場所へ退避する"
            if binary.marker_path.is_dir()
            else "保存先と親ディレクトリの書き込み権限と、ファイルを使用中のアプリを確認する"
        )
        return Installed(
            post_apply_outcome.PostApplyOutcome(
                changed=changed,
                failure=f"{binary.crate}のリリース情報を保存できなかった: {binary.marker_path}",
                next_action=action,
            )
        )
    logger.info(log_format.format_status(binary.crate, f"{release}を導入しました: {destination}"))
    return Installed(post_apply_outcome.PostApplyOutcome(changed=changed), content)


def not_replaced(destination: pathlib.Path) -> post_apply_outcome.PostApplyOutcome:
    if sys.platform == "win32" and destination.is_file():
        return post_apply_outcome.PostApplyOutcome(
            notices=(
                post_apply_outcome.PostApplyNotice(
                    message=f"{destination.name}を置換できなかったため既存のファイルを維持した。"
                    "起動中のアプリを終了するか書き込み権限を確認してから更新を再実行する。",
                    command="update-dotfiles",
                ),
            ),
        )
    return post_apply_outcome.PostApplyOutcome(
        failure=f"{destination.name}を配置できなかった: {destination}",
        next_action=post_apply_outcome.CHECK_UPDATE_LOG,
    )


def _not_installed(binary: Binary, reason: str, *, existing: bool) -> Installed:
    alternative = f"既設の{binary.label}を維持した。" if existing else binary.without
    return Installed(
        post_apply_outcome.PostApplyOutcome(
            notices=(post_apply_outcome.PostApplyNotice(f"{binary.crate}: {reason}{alternative}", command="update-dotfiles"),)
        )
    )


def verified_path(repo_root: pathlib.Path, binary: Binary, *, commit: str | None = None) -> pathlib.Path | None:
    path = binary.install_path
    if not os.access(path, os.X_OK):
        return None
    try:
        saved = binary.marker_path.read_text(encoding="utf-8")
        current = path.read_bytes()
    except OSError, UnicodeError:
        return None
    releases, _ = _release_tags(repo_root, binary, commit=commit)
    return path if any(is_installed(saved, release, current) for release in releases) else None


def _release_tags(repo_root: pathlib.Path, binary: Binary, *, commit: str | None = None) -> tuple[tuple[str, ...], bool]:
    source = binary.source.as_posix()
    if commit is None:
        status = _git(repo_root, binary, "status", "--porcelain=v1", "--untracked-files=all", "--", source)
        if status is None or status.returncode != 0 or status.stdout.strip():
            return (), False
        commit = "HEAD"
    tree = _git(repo_root, binary, "rev-parse", f"{commit}:{source}")
    if tree is None or tree.returncode != 0 or not re.fullmatch(r"[a-f0-9]{40}", oid := tree.stdout.strip()):
        return (), False
    stable = f"{binary.crate}-{oid}"
    upstream = _git(repo_root, binary, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    if upstream is not None and upstream.returncode == 0:
        if upstream.stdout.strip() == "origin/master":
            return (stable,), True
        develop = upstream.stdout.strip() == "origin/develop"
    else:
        branch = _git(repo_root, binary, "symbolic-ref", "--quiet", "--short", "HEAD")
        develop = branch is not None and branch.returncode == 0 and branch.stdout.strip() == "develop"
    return ((stable, f"{binary.crate}-develop-{oid}") if develop else (stable,)), False


def _git(repo_root: pathlib.Path, binary: Binary, *args: str) -> subprocess.CompletedProcess[str] | None:
    return common.run_subprocess(["git", *args], timeout=_GIT_TIMEOUT, cwd=repo_root, tag=binary.crate)


def _download(url: str, client: httpx.Client | None) -> bytes | None:
    """直リンク（`releases/download/<タグ>/`）は`api.github.com`を経由しないため、未認証のREST APIのレート制限を受けない。
    pyfltr: allow-comment(外部制約)
    """
    with (
        contextlib.nullcontext(client) if client is not None else httpx.Client(timeout=30.0, follow_redirects=True)
    ) as active_client:
        try:
            return download(active_client, url)
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                return None
            raise


def marker(release: str, content: bytes) -> str:
    return f"{release} {hashlib.sha256(content).hexdigest()}\n"


def is_installed(record: str, release: str, content: bytes) -> bool:
    return record == marker(release, content) and _is_executable(content)


def download(client: httpx.Client, url: str) -> bytes:
    content = http_retry.get(client, url).content
    if not _is_executable(content):
        raise RuntimeError(f"取得した内容が実行ファイルではない: {url}")
    return content


def _is_executable(content: bytes) -> bool:
    return content.startswith(b"MZ" if sys.platform == "win32" else b"\x7fELF")
