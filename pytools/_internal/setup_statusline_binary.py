import os
import pathlib

from agent_toolkit._common import dotfiles_mode
lazy import httpx

from pytools._internal import common, post_apply_outcome, release_binary

BINARY = release_binary.Binary(
    crate="claude-statusline",
    label="バイナリ",
    assets={
        "linux": "claude-statusline-x86_64-unknown-linux-gnu",
        "win32": "claude-statusline-x86_64-pc-windows-msvc.exe",
    },
    without="バイナリを導入しないため、statusLineは空表示になる。",
)
_DOWNLOAD_URL_ENV = "DOTFILES_STATUSLINE_DOWNLOAD_URL"


def run(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    working_tree_value = os.environ.get("CHEZMOI_WORKING_TREE")
    working_tree = pathlib.Path(working_tree_value) if working_tree_value else common.find_dotfiles_root()
    url = os.environ.get(_DOWNLOAD_URL_ENV) or None
    if working_tree is None:
        if url is None:
            return post_apply_outcome.PostApplyOutcome(
                notices=(
                    post_apply_outcome.PostApplyNotice(
                        f"{BINARY.crate}: dotfilesの作業ツリーを特定できないため、バイナリを更新しなかった。",
                        command="update-dotfiles",
                    ),
                )
            )
        working_tree = pathlib.Path.cwd()
    return release_binary.install(working_tree, BINARY, client=client, url=url).outcome
