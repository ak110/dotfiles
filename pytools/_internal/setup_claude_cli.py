"""Claude Code公式ネイティブバイナリを導入または更新する。"""

import logging
import subprocess
import sys
from pathlib import Path

from agent_toolkit._common import dotfiles_mode
lazy import httpx

from pytools._internal import common, log_format, post_apply_outcome, setup_cli_common

logger = logging.getLogger(__name__)

_PACKAGE = "@anthropic-ai/claude-code"
_HTTP_TIMEOUT = 30.0
_COMMAND_TIMEOUT = 300.0


def run(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    """未導入か実行できない時だけ、公式のClaude Codeを導入する。導入済みの更新は`update`が行う。  pyfltr: allow-comment"""
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    if is_usable():
        setup_cli_common.prepend_path(_launcher_path().parent)
        return post_apply_outcome.PostApplyOutcome()
    return _install(client)


def _launcher_path() -> Path:
    return Path.home() / ".local" / "bin" / ("claude.exe" if sys.platform == "win32" else "claude")


def is_installed() -> bool:
    return _launcher_path().is_file()


def is_usable() -> bool:
    return setup_cli_common.is_usable(_launcher_path(), tag="claude")


def update(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    return _install(client)


def _install(client: httpx.Client | None) -> post_apply_outcome.PostApplyOutcome:
    """公式のClaude Codeを導入または更新し、確認後にnpmで導入したCLIを案内する。

    取得・導入・更新と確認の失敗は警告を出力してスキップと数える。
    """
    launcher = _launcher_path()
    if running := setup_cli_common.find_windows_cli_processes("claude", native=(launcher,)):
        logger.warning(
            log_format.format_status(
                "claude",
                f"導入を次回へ延期: {setup_cli_common.describe_processes(running, 'Claude Code')}。"
                "Claude Codeを終了して`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return post_apply_outcome.PostApplyOutcome()
    if launcher.is_file():
        result = common.run_subprocess([str(launcher), "update"], timeout=_COMMAND_TIMEOUT, tag="claude")
    else:
        result = _install_native(client)
    if result is None or result.returncode != 0:
        logger.warning(
            log_format.format_status(
                "claude",
                f"導入または更新に失敗: {common.format_cli_error(result)}。`update-dotfiles`を再実行する",
            ),
        )
        return post_apply_outcome.PostApplyOutcome()
    verification = common.run_subprocess([str(launcher), "--version"], timeout=30, tag="claude")
    if verification is None or verification.returncode != 0:
        logger.warning(
            log_format.format_status(
                "claude",
                f"公式のClaude Codeを実行できることを確認できない: {common.format_cli_error(verification)}。"
                "`update-dotfiles`を再実行する",
            ),
        )
        return post_apply_outcome.PostApplyOutcome()
    setup_cli_common.prepend_path(launcher.parent)
    setup_cli_common.warn_about_npm_launchers("claude", _PACKAGE, launcher, launcher.parent.parent)
    return post_apply_outcome.PostApplyOutcome(changed=True)


def _install_native(client: httpx.Client | None) -> subprocess.CompletedProcess[str] | None:
    result, reason = setup_cli_common.run_official_installer(
        client,
        posix_url="https://claude.ai/install.sh",
        windows_url="https://claude.ai/install.ps1",
        tag="claude",
        timeout=_COMMAND_TIMEOUT,
        http_timeout=_HTTP_TIMEOUT,
    )
    if reason:
        logger.warning(log_format.format_status("claude", f"{reason}。`update-dotfiles`を再実行する"))
        return None
    return result
