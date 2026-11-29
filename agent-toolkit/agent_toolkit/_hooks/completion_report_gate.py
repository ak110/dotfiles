"""通常のテキストで書いた作業完了報告の固定文と、完了前の委譲結果の回収を検査する。  pyfltr: allow-comment

`send_to_user`の`kind: "completion"`で送る完了報告は、送信側のPreToolUseが同じ前提を確かめる。

委譲先での実行可否: ユーザーへ報告するメインだけを対象とし、サブエージェント・委譲先とAntigravityは判定しない。
"""

from agent_toolkit._common.send_to_user import COMPLETION_ENDING, is_completion
from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.host import is_antigravity_payload
from agent_toolkit._hooks.notice import block_formatter
from agent_toolkit._hooks.stop_session import append_stop_log, parse_stop_session
lazy from agent_toolkit._hooks import agents_server_session_advisor, clock_claims

_block_notice = block_formatter("completion_report_gate")


def completion_prerequisite(payload: dict, session_id: str) -> str | None:
    if not session_id:
        return _block_notice("完了報告の会話を特定できない。", fix="この会話の送達ツールを読み直す。")
    if pending := agents_server_session_advisor.outstanding_before_completion(session_id, resolve_hook_agent_id(payload)):
        return _block_notice(
            "委譲先の未回収の結果または応答待ちがあるため、完了報告を止めた。",
            fix="未回収の結果を`atk agents wait`で受け取り、応答待ちの担当へ指示を返してください。",
            details=pending,
        )
    return None


def _check_ending(text: str) -> str:
    if text.rstrip().endswith(COMPLETION_ENDING):
        return ""
    return _block_notice(
        "作業完了報告の末尾に固定文がないため、終了を止めた。",
        fix=f"最後の回答の末尾に「{COMPLETION_ENDING}」を加え、完了報告の全文を通常のテキストで書き直してください。",
    )


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    if is_antigravity_payload(payload) or not is_main_agent_context(payload):
        return "approve", ""
    text = payload.get("last_assistant_message")
    if not isinstance(text, str) or not is_completion(text, None):
        return "approve", ""

    ending = _check_ending(text)
    prerequisite = warning = None
    try:
        prerequisite = completion_prerequisite(payload, session_id)
    except Exception as error:  # noqa: BLE001 -- 委譲状態の照会が故障しても本文の判定を返す
        _log_check_error(session_id, "delegation", error)
    try:
        warning = clock_claims.warning([text], payload)
    except Exception as error:  # noqa: BLE001 -- 時刻の照会が故障しても遮断理由を返す
        _log_check_error(session_id, "clock", error)
    if ending or prerequisite:
        return "block", "\n\n".join(part for part in (ending, prerequisite, warning) if part)
    return ("notify", warning) if warning else ("approve", "")


def _log_check_error(session_id: str, check: str, error: Exception) -> None:
    append_stop_log(
        session_id, "check_error", {"check": f"completion_report_gate.{check}", "error": f"{type(error).__name__}: {error}"}
    )
