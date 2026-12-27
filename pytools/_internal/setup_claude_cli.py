import logging
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from agent_toolkit._common import dotfiles_mode
lazy import httpx

from pytools._internal import common, log_format, post_apply_outcome, setup_cli_common

logger = logging.getLogger(__name__)

_PACKAGE = "@anthropic-ai/claude-code"
_HTTP_TIMEOUT = 30.0
_COMMAND_TIMEOUT = 300.0


def run(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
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


@dataclass(frozen=True)
class Problem:
    reason: str
    next_action: str
    postponed: bool = False


def _install(client: httpx.Client | None) -> post_apply_outcome.PostApplyOutcome:
    problem = install_latest(client)
    if problem is None:
        return post_apply_outcome.PostApplyOutcome(changed=True)
    logger.warning(
        log_format.format_status("claude", f"{problem.reason}。{problem.next_action}"),
        extra=log_format.SHOW if problem.postponed else None,
    )
    return post_apply_outcome.PostApplyOutcome()


def install_latest(client: httpx.Client | None = None) -> Problem | None:
    launcher = _launcher_path()
    if running := setup_cli_common.find_windows_cli_processes("claude", native=(launcher,)):
        return Problem(
            f"導入を次回へ延期: {setup_cli_common.describe_processes(running, 'Claude Code')}",
            "Claude Codeを終了して`update-dotfiles`を再実行する",
            postponed=True,
        )
    if launcher.is_file():
        result = common.run_subprocess([str(launcher), "update"], timeout=_COMMAND_TIMEOUT, tag="claude")
    else:
        result = _install_native(client)
    if result is None or result.returncode != 0:
        return Problem(
            f"導入または更新に失敗: {common.format_cli_error(result)}", "原因を解消して`update-dotfiles`を再実行する"
        )
    verification = common.run_subprocess([str(launcher), "--version"], timeout=30, tag="claude")
    if verification is None or verification.returncode != 0:
        return Problem(
            f"公式のClaude Codeを実行できることを確認できない: {common.format_cli_error(verification)}",
            "原因を解消して`update-dotfiles`を再実行する",
        )
    setup_cli_common.prepend_path(launcher.parent)
    setup_cli_common.warn_about_npm_launchers("claude", _PACKAGE, launcher, launcher.parent.parent)
    return None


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
