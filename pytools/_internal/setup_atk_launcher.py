import contextlib
import dataclasses
import pathlib
import sys

lazy import httpx

from pytools._internal import common, post_apply_outcome, release_binary

BINARY = release_binary.Binary(
    crate="atk-launcher",
    label="ランチャー",
    assets={
        "linux": "atk-launcher-x86_64-unknown-linux-musl",
        "win32": "atk-launcher-x86_64-pc-windows-msvc.exe",
    },
    without="ランチャーを導入せず、既存のuv経路を使う。",
)


def atk_executable(repo_root: pathlib.Path) -> pathlib.Path:
    return repo_root / "bin" / "atk.exe"


def setup_atk_launcher(repo_root: pathlib.Path, *, client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    if not (repo_root / BINARY.source / "Cargo.toml").is_file():
        return post_apply_outcome.PostApplyOutcome()
    installed = release_binary.install(repo_root, BINARY, client=client)
    if installed.verified_content is None:
        return installed.outcome
    return _place_atk(repo_root, installed.verified_content, changed=installed.outcome.changed)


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
    if common.atomic_write_bytes(destination, content, tag=BINARY.crate):
        return post_apply_outcome.PostApplyOutcome(changed=True)
    return dataclasses.replace(release_binary.not_replaced(destination), changed=changed)
