from __future__ import annotations

import logging
from typing import Any

from pytools._internal import claude_common, common, log_format, post_apply_outcome

logger = logging.getLogger(__name__)

_CODEX_NAME = "codex"
_CODEX_COMMAND = "codex"
_CODEX_ARGS = ["mcp-server"]
_LEGACY_TIMEOUT = 7_200_000
_ALLOWED_FIELDS = frozenset({"type", "command", "args", "timeout", "env"})
_CLAUDE_CONFIG_PATH = claude_common.CLAUDE_CONFIG_PATH


def _load_user_codex() -> dict[str, Any] | None:
    try:
        _, data = common.read_settings(_CLAUDE_CONFIG_PATH)
    except (OSError, ValueError) as error:
        logger.info(
            log_format.format_status("legacy-codex-mcp", f"設定を読めないため旧登録の有無を確かめられない: {error}"),
            extra=log_format.SHOW,
        )
        return None
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return None
    value = servers.get(_CODEX_NAME)
    return value if isinstance(value, dict) else None


def is_legacy_definition(value: object) -> bool:
    """受理するフィールドの集合は移行元の実生成物を基準とする。
    旧installerが使う`claude mcp add`は`-e`を指定しない場合も`env`を空dictとして書き込むため、値を持たない`env`だけを
    受理し、値を持つ`env`はユーザーが加えた設定として保持する。 pyfltr: allow-comment(外部制約)
    """
    if not isinstance(value, dict) or not set(value).issubset(_ALLOWED_FIELDS):
        return False
    if value.get("type") not in (None, "stdio"):
        return False
    if value.get("command") != _CODEX_COMMAND or value.get("args") != _CODEX_ARGS:
        return False
    env = value.get("env")
    if env is not None and env != {}:
        return False
    timeout = value.get("timeout")
    return timeout is None or timeout == _LEGACY_TIMEOUT


def run() -> post_apply_outcome.PostApplyOutcome:
    if claude_common.resolve_claude() is None:
        logger.info(
            log_format.format_status("legacy-codex-mcp", "claude CLI 未検出のためスキップ。未導入のため対応不要"),
        )
        return post_apply_outcome.PostApplyOutcome()
    current = _load_user_codex()
    if not is_legacy_definition(current):
        if current is not None:
            logger.warning(
                "User scopeのcodex MCP定義は旧installerの完全一致ではないため保持します。"
                " 必要なら `claude mcp remove --scope user codex` を手動実行してください。",
            )
        return post_apply_outcome.PostApplyOutcome()
    result = claude_common.run_claude(["mcp", "remove", "--scope", "user", _CODEX_NAME])
    if result is None or result.returncode != 0:
        detail = common.format_cli_error(result)
        return post_apply_outcome.PostApplyOutcome(
            failure=f"旧User scope登録の削除に失敗: {detail}",
            next_action="`claude mcp remove --scope user codex`を実行する。",
        )
    logger.info(log_format.format_status("legacy-codex-mcp", "旧User scope登録を削除しました"))
    return post_apply_outcome.PostApplyOutcome(changed=True)
