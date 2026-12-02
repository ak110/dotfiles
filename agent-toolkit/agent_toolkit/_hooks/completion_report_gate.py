"""作業完了報告で未回収の委譲結果と時刻の記述を警告する。  pyfltr: allow-comment

`send_to_user`の`kind: "completion"`で送る完了報告は、送信側のPreToolUseが同じ前提を確かめる。

委譲先での実行可否: ユーザーへ報告するメインだけを対象とし、サブエージェント・委譲先とAntigravityは判定しない。
"""

import re

from agent_toolkit._common.markdown_headings import without_literal_blocks
from agent_toolkit._common.send_to_user import is_completion
from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.host import is_antigravity_payload
from agent_toolkit._hooks.notice import formatter
from agent_toolkit._hooks.stop_session import append_stop_log, parse_stop_session
lazy from agent_toolkit._hooks import agents_server_session_advisor, clock_claims

_notice = formatter("completion_report_gate")

_RETAINED_SECTION = re.compile(r"^#{2,6}\s+(?:見送り|変更しなかったもの|変えずに残したもの|変更せず残したもの)\s*$")
_RETAINED_ITEM = re.compile(r"^\s*(?:[-*+] |\d+[.)] )(.+)$")
_RESOLVED_CHECK = re.compile(r"未確認(?:の状態|だった(?:点|事項))?(?:は|を)(?:すでに|既に)?解消(?:済み|した)")
_UNCHECKED = re.compile(
    r"未確認|要らなければ|可能性が高い|判断がつか(?:ない|ず)|確認(?:していない|せず)"
    r"|(?:現物を確認|実測|試験|検証|照合)すれば[^。！？\n]{0,60}(?:判定|判断|確認)できる"
)
_EXTERNAL = re.compile(r"(?:認可|権限|入力|環境|反映)(?:の不足|待ち|がな[いく])|続行できない理由[:：]")


def retained_item_notice(text: str) -> str:
    retained = False
    suspect = []
    for line in without_literal_blocks(text).splitlines():
        if line.startswith("#"):
            retained = bool(_RETAINED_SECTION.fullmatch(line))
        if retained and (match := _RETAINED_ITEM.fullmatch(line)):
            item = match[1]
            if _UNCHECKED.search(_RESOLVED_CHECK.sub("", item)) and not _EXTERNAL.search(item):
                suspect.append(item)
    if not suspect:
        return ""
    return _notice(
        f"完了報告の見送りに再確認が必要な候補が{len(suspect)}件ある（例: {suspect[0][:160]}）。",
        fix=(
            "依頼と認可の範囲で確認できる項目は現物を確かめ、確認結果に沿って処置してから報告してください。"
            "確認できない項目は足りない認可・入力・環境と再開条件を示し、確認した見送りと分けてください。"
        ),
        tag="warn",
        removable_cause=True,
        subject="\n".join(suspect),
    )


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
    body = "\n\n".join(part for part in (prerequisite, retained_item_notice(text), warning) if part)
    return ("notify", body) if body else ("approve", "")


def _log_check_error(session_id: str, check: str, error: Exception) -> None:
    append_stop_log(
        session_id, "check_error", {"check": f"completion_report_gate.{check}", "error": f"{type(error).__name__}: {error}"}
    )
