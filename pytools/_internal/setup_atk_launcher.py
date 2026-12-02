import contextlib
import hashlib
import logging
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys

lazy import httpx

from pytools._internal import common, log_format, post_apply_outcome, setup_mise_binary

logger = logging.getLogger(__name__)

_TAG = "atk-launcher"
_SOURCE = pathlib.Path("rust/atk-launcher")
_MANIFEST = _SOURCE / "Cargo.toml"
_ASSETS = {
    "linux": "atk-launcher-x86_64-unknown-linux-musl",
    "win32": "atk-launcher-x86_64-pc-windows-msvc.exe",
}
_RELEASE_URL = "https://github.com/ak110/dotfiles/releases/download"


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
        release = _release_tag(repo_root)
        with contextlib.suppress(OSError, UnicodeError):
            if (
                release is not None
                and current is not None
                and marker.read_text(encoding="utf-8") == _release_marker(release, current)
            ):
                return post_apply_outcome.PostApplyOutcome()

        content = _download(release, asset, client) if release is not None else None
        if content is None:
            release = None
            content = _build(repo_root, binary_name)
    except (RuntimeError, OSError, httpx.HTTPError) as error:
        logger.warning(log_format.format_status(_TAG, f"導入をスキップ: {error}。`update-dotfiles`を再実行する"))
        return post_apply_outcome.PostApplyOutcome()

    changed = current != content
    if changed and not common.atomic_write_bytes(destination, content, mode=mode, tag=_TAG):
        if sys.platform == "win32" and destination.is_file():
            return post_apply_outcome.PostApplyOutcome(
                deferred=True,
                notices=(
                    post_apply_outcome.PostApplyNotice(
                        message="atk-launcherを置換できなかったため既存のファイルを維持した。"
                        "起動中のアプリを終了するか書き込み権限を確認してから更新を再実行する。",
                        command="update-dotfiles",
                    ),
                ),
            )
        return post_apply_outcome.PostApplyOutcome(
            failure=f"atk-launcherを配置できなかった: {destination}",
            next_action=post_apply_outcome.CHECK_UPDATE_LOG,
        )

    if release is not None:
        common.atomic_write_text(marker, _release_marker(release, content), tag=_TAG)
    return post_apply_outcome.PostApplyOutcome(changed=changed)


def _release_tag(repo_root: pathlib.Path) -> str | None:
    status = _run(repo_root, ["git", "status", "--porcelain=v1", "--untracked-files=all", "--", _SOURCE.as_posix()], 30)
    if status is None or status.returncode != 0 or status.stdout.strip():
        return None
    tree = _run(repo_root, ["git", "rev-parse", f"HEAD:{_SOURCE.as_posix()}"], 30)
    if tree is None or tree.returncode != 0:
        return None
    oid = tree.stdout.strip()
    return f"atk-launcher-{oid}" if re.fullmatch(r"[a-f0-9]{40}", oid) else None


def _release_marker(release: str, content: bytes) -> str:
    return f"{release} {hashlib.sha256(content).hexdigest()}\n"


def _download(release: str, asset: str, client: httpx.Client | None) -> bytes | None:
    with (
        contextlib.nullcontext(client) if client is not None else httpx.Client(timeout=30.0, follow_redirects=True)
    ) as active_client:
        response = active_client.get(f"{_RELEASE_URL}/{release}/{asset}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        magic = b"MZ" if asset.endswith(".exe") else b"\x7fELF"
        if not response.content.startswith(magic):
            raise RuntimeError(f"GitHub Releaseに実行ファイルがない: {release}/{asset}")
        return response.content


def _build(repo_root: pathlib.Path, binary_name: str) -> bytes:
    mise = setup_mise_binary.find_mise_binary()
    if mise is not None:
        command = [str(mise), "exec", "--", "cargo"]
    elif (cargo := shutil.which("cargo")) is not None:
        command = [cargo]
    else:
        raise RuntimeError("公開版がなく、開発版のビルドに必要なcargoも見つからない")
    target = "x86_64-pc-windows-msvc" if sys.platform == "win32" else "x86_64-unknown-linux-gnu"
    build_dir = _SOURCE / "target"
    result = _run(
        repo_root,
        [
            *command,
            "build",
            "--release",
            "--locked",
            "--manifest-path",
            _MANIFEST.as_posix(),
            "--target",
            target,
            "--target-dir",
            build_dir.as_posix(),
        ],
        600,
    )
    if result is None or result.returncode != 0:
        raise RuntimeError(f"開発版のビルドに失敗: {common.format_cli_error(result)}")
    return (repo_root / build_dir / target / "release" / binary_name).read_bytes()


def _run(repo_root: pathlib.Path, command: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    return common.run_subprocess(command, timeout=timeout, cwd=repo_root, tag=_TAG)
