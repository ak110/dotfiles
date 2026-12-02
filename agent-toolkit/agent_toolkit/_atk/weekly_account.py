import subprocess

from agent_toolkit._atk import outcome
from agent_toolkit._common.diagnostic_redaction import redact_secrets


def subscription_connection():
    from agent_toolkit._atk import claude_connection  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return next(
        item for item in claude_connection.candidates("delegate").connections if item.kind in {"subscription", "inherit"}
    )


def confirm_current_account() -> bool:
    from agent_toolkit._atk import usage_refresh  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    try:
        connection = subscription_connection()
        if not usage_refresh.claude_account_matches(connection, None):
            usage_refresh.refresh_claude(connection, None)
        return True
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError) as error:
        warn_reset_unavailable(error)
        return False


def warn_reset_unavailable(error: Exception) -> None:
    reason = redact_secrets(str(error)) or "Claudeのサブスクリプション接続が無い"
    outcome.report_warning(
        f"Claudeの週間上限を確認できないため、週次の自動起動を見送った: {reason}",
        next_action="`atk config usage --refresh`でClaudeの週間利用枠を取得してください",
    )
