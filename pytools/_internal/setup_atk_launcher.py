import contextlib
import dataclasses
import os
import pathlib
import platform
import re
import subprocess
import sys

lazy import httpx

from pytools._internal import common, post_apply_outcome, release_binary

_TAG = "atk-launcher"
_SOURCE = pathlib.Path("rust/atk-launcher")
_MANIFEST = _SOURCE / "Cargo.toml"
_ASSETS = {
    "linux": "atk-launcher-x86_64-unknown-linux-musl",
    "win32": "atk-launcher-x86_64-pc-windows-msvc.exe",
}
_RELEASE_URL = "https://github.com/ak110/dotfiles/releases/download"


def atk_executable(repo_root: pathlib.Path) -> pathlib.Path:
    return repo_root / "bin" / "atk.exe"


def setup_atk_launcher(repo_root: pathlib.Path, *, client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    asset = _ASSETS.get(sys.platform)
    if asset is None or platform.machine().lower() not in {"amd64", "x86_64"} or not (repo_root / _MANIFEST).is_file():
        return post_apply_outcome.PostApplyOutcome()

    install_dir = pathlib.Path.home() / ".local" / "bin"
    binary_name = "atk-launcher.exe" if sys.platform == "win32" else "atk-launcher"
    destination = install_dir / binary_name
    marker = install_dir / ".atk-launcher.release"
    mode = None if sys.platform == "win32" else 0o755
    current = None
    with contextlib.suppress(OSError):
        if mode is None or os.access(destination, os.X_OK):
            current = destination.read_bytes()
    try:
        releases, follows_master = _release_tags(repo_root)
        if not releases:
            return _not_installed(
                "Gitからランチャーの配布タグを特定できない。Gitの状態とクレートの未公開変更を確認する。",
                existing=current is not None,
            )
        saved = ""
        with contextlib.suppress(OSError, UnicodeError):
            saved = marker.read_text(encoding="utf-8")
        for release in releases:
            if current is not None and release_binary.is_installed(saved, release, current):
                return _place_atk(repo_root, current, changed=False)

        for release in releases:
            content = _download(release, asset, client)
            if content is not None:
                break
        else:
            missing = f"対応するCI成果物が見つからない（{', '.join(releases)}）。"
            if follows_master:
                return post_apply_outcome.PostApplyOutcome(
                    failure=f"atk-launcher: {missing}masterの取り込み前に公開されているはずのリリースが無い。",
                    next_action="GitHub Releaseに対象タグの配布物があるか確認し、`update-dotfiles`を再実行する",
                )
            return _not_installed(f"{missing}対象タグのCIと公開の状態を確認する。", existing=current is not None)
    except (RuntimeError, OSError, httpx.HTTPError) as error:
        return _not_installed(f"CI成果物を取得できない: {error}。配布先と接続を確認する。", existing=current is not None)

    changed = current != content
    if changed and not common.atomic_write_bytes(destination, content, mode=mode, tag=_TAG):
        return _not_replaced(destination)

    common.atomic_write_text(marker, release_binary.marker(release, content), tag=_TAG)
    return _place_atk(repo_root, content, changed=changed)


def _place_atk(repo_root: pathlib.Path, content: bytes, *, changed: bool) -> post_apply_outcome.PostApplyOutcome:
    """`atk`の名前での起動を知らない古いランチャーを`atk.exe`にしないため、今のソースのリリースと確かめた内容だけを渡す。
    pyfltr: allow-comment(判断の理由)
    """
    if sys.platform != "win32":
        return post_apply_outcome.PostApplyOutcome(changed=changed)
    destination = atk_executable(repo_root)
    with contextlib.suppress(OSError):
        if destination.read_bytes() == content:
            return post_apply_outcome.PostApplyOutcome(changed=changed)
    if common.atomic_write_bytes(destination, content, tag=_TAG):
        return post_apply_outcome.PostApplyOutcome(changed=True)
    return dataclasses.replace(_not_replaced(destination), changed=changed)


def _not_replaced(destination: pathlib.Path) -> post_apply_outcome.PostApplyOutcome:
    if sys.platform == "win32" and destination.is_file():
        return post_apply_outcome.PostApplyOutcome(
            deferred=True,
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


def _not_installed(reason: str, *, existing: bool) -> post_apply_outcome.PostApplyOutcome:
    alternative = "既設のランチャーを維持した。" if existing else "ランチャーを導入せず、既存のuv経路を使う。"
    return post_apply_outcome.PostApplyOutcome(
        notices=(post_apply_outcome.PostApplyNotice(f"atk-launcher: {reason}{alternative}", command="update-dotfiles"),)
    )


def _release_tags(repo_root: pathlib.Path) -> tuple[tuple[str, ...], bool]:
    status = _run(repo_root, ["git", "status", "--porcelain=v1", "--untracked-files=all", "--", _SOURCE.as_posix()], 30)
    if status is None or status.returncode != 0 or status.stdout.strip():
        return (), False
    tree = _run(repo_root, ["git", "rev-parse", f"HEAD:{_SOURCE.as_posix()}"], 30)
    if tree is None or tree.returncode != 0 or not re.fullmatch(r"[a-f0-9]{40}", oid := tree.stdout.strip()):
        return (), False
    stable = f"atk-launcher-{oid}"
    upstream = _run(repo_root, ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"], 30)
    if upstream is not None and upstream.returncode == 0:
        if upstream.stdout.strip() == "origin/master":
            return (stable,), True
        develop = upstream.stdout.strip() == "origin/develop"
    else:
        branch = _run(repo_root, ["git", "symbolic-ref", "--quiet", "--short", "HEAD"], 30)
        develop = branch is not None and branch.returncode == 0 and branch.stdout.strip() == "develop"
    return ((stable, f"atk-launcher-develop-{oid}") if develop else (stable,)), False


def _download(release: str, asset: str, client: httpx.Client | None) -> bytes | None:
    with (
        contextlib.nullcontext(client) if client is not None else httpx.Client(timeout=30.0, follow_redirects=True)
    ) as active_client:
        try:
            return release_binary.download(active_client, f"{_RELEASE_URL}/{release}/{asset}")
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                return None
            raise


def _run(repo_root: pathlib.Path, command: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    return common.run_subprocess(command, timeout=timeout, cwd=repo_root, tag=_TAG)
