"""Antigravity CLI（`agy`）を導入する。  pyfltr: allow-comment

未導入の場合は公式インストーラーを実行する。
導入済みの場合、LinuxではAntigravity CLI自身が実行中に自動で更新するため何もしない。
Windowsではagent-toolkitが起動するagyの自動更新を止めている（更新確認の窓がWindows Terminalを前面に出すため）ので、
代わりに`update`が`agy update`で更新する。
導入の失敗は`post_apply_outcome.PostApplyOutcome`の分類に従い、警告1行を出力してスキップと数える。
公式インストーラーは本体を`*.run.app`から取得するため、そのホストを遮断するネットワークでは導入できず、
例外で終えると`update-dotfiles`が毎回終了コード1になって他のステップの失敗が埋もれるためである。
"""

import logging
import os
import sys
from pathlib import Path

from agent_toolkit._common import dotfiles_mode
lazy import httpx

from pytools._internal import common, log_format, post_apply_outcome, setup_cli_common

logger = logging.getLogger(__name__)

_COMMAND_TIMEOUT = 300.0
_UPDATE_TIMEOUT = 300.0
_TAG = "agy"
_POSIX_INSTALLER_URL = "https://antigravity.google/cli/install.sh"
_WINDOWS_INSTALLER_URL = "https://antigravity.google/cli/install.ps1"


def _launcher_path() -> Path:
    """Antigravity CLIのランチャーの位置を返す。"""
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return base / "agy" / "bin" / "agy.exe"
    return Path.home() / ".local" / "bin" / "agy"


def is_usable() -> bool:
    return setup_cli_common.is_usable(_launcher_path(), tag=_TAG)


def update() -> post_apply_outcome.PostApplyOutcome:
    """Windowsで導入済みの時だけ、`agy update`で更新する。  pyfltr: allow-comment"""
    launcher = _launcher_path()
    if not dotfiles_mode.is_minimal() and sys.platform == "win32":
        if launcher.is_file():
            _update(launcher)
    return post_apply_outcome.PostApplyOutcome()


def _update(launcher: Path) -> None:
    result = common.run_subprocess([str(launcher), "update"], timeout=_UPDATE_TIMEOUT, tag=_TAG)
    if result is None or result.returncode != 0:
        logger.warning(
            log_format.format_status(_TAG, f"更新に失敗: {common.format_cli_error(result)}。`update-dotfiles`を再実行する")
        )
        return
    logger.info(log_format.format_status(_TAG, "`agy update`で更新を確認した。対応不要"))


def run(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    """未導入の時だけ、公式インストーラーで導入する。  pyfltr: allow-comment"""
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    launcher = _launcher_path()
    if launcher.is_file():
        logger.info(log_format.format_status(_TAG, "導入済みのため実行しない。対応不要"))
        return post_apply_outcome.PostApplyOutcome()
    result, reason = setup_cli_common.run_official_installer(
        client,
        posix_url=_POSIX_INSTALLER_URL,
        windows_url=_WINDOWS_INSTALLER_URL,
        tag=_TAG,
        timeout=_COMMAND_TIMEOUT,
    )
    if result is None or result.returncode != 0:
        detail = reason or common.format_cli_error(result)
        logger.warning(log_format.format_status(_TAG, f"導入に失敗: {detail}。`update-dotfiles`を再実行する"))
        return post_apply_outcome.PostApplyOutcome()
    verification = common.run_subprocess([str(launcher), "--version"], timeout=30, tag=_TAG)
    if verification is None or verification.returncode != 0:
        logger.warning(
            log_format.format_status(
                _TAG,
                f"導入後の確認に失敗: {common.format_cli_error(verification)}。`update-dotfiles`を再実行する",
            ),
        )
        return post_apply_outcome.PostApplyOutcome()
    setup_cli_common.prepend_path(launcher.parent)
    return post_apply_outcome.PostApplyOutcome(changed=True)
