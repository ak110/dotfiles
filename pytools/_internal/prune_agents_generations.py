"""受付先でない旧世代のagents_server管理サービスを、会話と担当を持たないものだけ終了させる。  pyfltr: allow-comment

旧世代が残ると、実行中の委譲先が旧接続の所有で失敗し、CPUとI/Oを使い続ける。
判定と終了は管理サービス自身が行い（保持する作業があれば終了しない）、本工程は要求と結果の表示だけを持つ。
"""

import logging
import os
from pathlib import Path

from agent_toolkit._agents_server import service_prune
from agent_toolkit._common import dotfiles_mode, runtime_environment, service_distribution, windows_security

from pytools._internal import log_format, post_apply_outcome

logger = logging.getLogger(__name__)

_TAG = "agents_server"


def run() -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal() or windows_security.is_elevated_above_user_processes():
        return post_apply_outcome.PostApplyOutcome()
    directory = service_distribution.normal_namespace(runtime_environment.CallerContext(os.environ, Path.cwd()))
    try:
        report = service_prune.prune(directory)
    except (OSError, ValueError) as error:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"受付先でない管理サービスの世代を片付けられない ({directory}): {error}",
            next_action=post_apply_outcome.CHECK_UPDATE_LOG,
        )
    summary = report.summary()
    if summary is not None:
        logger.info(log_format.format_status(_TAG, summary), extra=log_format.SHOW)
    return post_apply_outcome.PostApplyOutcome(changed=bool(report.stopped or report.forgotten))
