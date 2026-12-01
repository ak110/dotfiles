"""作業完了報告で未回収の委譲結果と時刻の記述を警告する。  pyfltr: allow-comment

`send_to_user`の`kind: "completion"`で送る完了報告は、送信側のPreToolUseが同じ前提を確かめる。

委譲先での実行可否: ユーザーへ報告するメインだけを対象とし、サブエージェント・委譲先とAntigravityは判定しない。
"""

from agent_toolkit._common.send_to_user import is_completion
from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.host import is_antigravity_payload
from agent_toolkit._hooks.notice import formatter
from agent_toolkit._hooks.stop_session import append_stop_log, parse_stop_session
lazy from agent_toolkit._hooks import agents_server_session_advisor, clock_claims

_notice = formatter("completion_report_gate")


def completion_prerequisite(payload: dict, session_id: str) -> str | None:
    if not session_id:
        return _notice(
            "完了報告の会話を特定できない。", fix="この会話の送達ツールを読み直す。", tag="warn", removable_cause=False
        )
    try:
        pending = agents_server_session_advisor.outstanding_before_completion(session_id, resolve_hook_agent_id(payload))
    except Exception as error:  # noqa: BLE001 -- 状態照会の障害で送達や終了を止めない
        _log_check_error(session_id, "delegation", error)
        return _notice(
            "委譲結果の回収状況を確認できない。",
            fix="未確認の結果があれば、その旨を報告に含めてください。",
            tag="warn",
            removable_cause=False,
        )
    if pending:
        return _notice(
            f"委譲先の未回収の結果または応答待ちがある。\n{pending}",
            fix="未回収の結果を`atk agents wait`で受け取り、応答待ちの担当へ指示を返してください。",
            tag="warn",
            removable_cause=True,
        )
    return None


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

    prerequisite = completion_prerequisite(payload, session_id)
    warning = None
    try:
        warning = "\n\n".join(
            part for part in (clock_claims.warning([text], payload), clock_claims.notation_warning([text])) if part
        )
    except Exception as error:  # noqa: BLE001 -- 時刻の照会が故障しても委譲状態の判定を返す
        _log_check_error(session_id, "clock", error)
    body = "\n\n".join(part for part in (prerequisite, warning) if part)
    return ("notify", body) if body else ("approve", "")


def _log_check_error(session_id: str, check: str, error: Exception) -> None:
    append_stop_log(
        session_id, "check_error", {"check": f"completion_report_gate.{check}", "error": f"{type(error).__name__}: {error}"}
    )
