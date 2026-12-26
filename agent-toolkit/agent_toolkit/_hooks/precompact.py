import json

from agent_toolkit._common.session_record_paths import find_claude_records
from agent_toolkit._hooks.host import is_codex_payload


def main(payload_text: str) -> int:
    try:
        payload = json.loads(payload_text)
    except ValueError:
        return 0
    if not isinstance(payload, dict) or payload.get("agent_id") is not None or is_codex_payload(payload):
        return 0
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return 0
    records = find_claude_records(session_id)
    if len(records) != 1 or not records[0].is_file():
        return 0
    print(
        "圧縮後はセッション記録から復元できるため、要約は次の復元案内を中心に短くしてください。"
        "要約にはSessionStartの復元通知に従う旨を残せ。"
        "未保存の判断・要求・承認・未回収の実行識別子がある場合は、その必要情報を省かず残せ。"
        "取り下げた手段と理由、検証の結果、次の一手と完了の条件は必ず要約に残せ。"
    )
    return 0
