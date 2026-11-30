import json
import os
import stat
from pathlib import Path

import psutil

from agent_toolkit._agents_server.codex_resume_state import (
    PRECOMPACT_CONTINUE_PREFIX,
    handoff_record,
)
from agent_toolkit._common import delegated_session, process_identity, session_registry
from agent_toolkit._common.session_record_paths import find_claude_records
from agent_toolkit._hooks.host import is_codex_payload


def _codex_handoff_ready(payload: dict) -> bool:
    if payload.get("hook_event_name") != "PreCompact" or payload.get("trigger") != "auto":
        return False
    owner = delegated_session.owner_session_id(os.environ)
    path = delegated_session.handoff_path(os.environ)
    session_id, turn_id = payload.get("session_id"), payload.get("turn_id")
    if not owner or not isinstance(session_id, str) or not isinstance(turn_id, str) or not turn_id:
        return False
    if path is None:
        return False
    record = session_registry.resolve(session_id)
    info = record.resume_info
    if (
        record.state is not session_registry.Resolution.RUNNING
        or record.owner_root_session_id != owner
        or record.owner_process is None
        or not record.owner_process.exists()
        or record.resume_pending
        or info is None
        or info.engine != "codex"
        or info.turn_id != turn_id
        or delegated_session.prompt_handoff_path(info.launch_info.prompt) != path
        or not record.live_executors
    ):
        return False
    recorded = {item.pid: item for item in record.live_executors}
    if not any(
        ancestor.pid in recorded and process_identity.ProcessIdentity.of(ancestor.pid) == recorded[ancestor.pid]
        for ancestor in process_identity.parents(psutil.Process())
    ):
        return False
    handoff = Path(path)
    try:
        mode = handoff.stat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ValueError("引き継ぎ記録が通常ファイルではない")
    with handoff.open("rb") as file:
        if not file.read(1):
            raise ValueError("引き継ぎ記録が空")
    handoff_record(session_id)
    return True


def main(payload_text: str) -> int:
    payload = json.loads(payload_text)
    if not isinstance(payload, dict) or payload.get("agent_id") is not None:
        return 0
    if is_codex_payload(payload):
        try:
            ready = _codex_handoff_ready(payload)
        except (OSError, ValueError, psutil.Error) as error:
            reason = (
                str(error)
                if isinstance(error, ValueError) and not isinstance(error, UnicodeError)
                else "引き継ぎに必要な記録を読めない"
            )
            print(json.dumps({"systemMessage": PRECOMPACT_CONTINUE_PREFIX + reason}, ensure_ascii=False))
            return 0
        if ready:
            print(
                json.dumps(
                    {"systemMessage": "管理下のCodexの引き継ぎを確認した。通常どおり自動圧縮を続ける。"}, ensure_ascii=False
                )
            )
        return 0
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return 0
    # 原本の案内はClaude Codeの記録が1件に定まる会話に限るため、他の実行系の記録は探さない。
    records = find_claude_records(session_id)
    if len(records) != 1 or not records[0].is_file():
        return 0
    # PreCompactのstdoutはモデルへの要約指示であり、要約API呼出し自体を省く契約ではない。
    print(
        "圧縮後は原本記録から復元できるため、要約は次の復元案内を中心に短くしてください。"
        "要約にはSessionStartの復元通知に従う旨を残せ。"
        "未保存の判断・要求・承認・未回収の実行識別子がある場合は、その必要情報を省かず残せ。"
        "取り下げた手段と理由、検証の結果、次の一手と完了の条件は必ず要約に残せ。"
    )
    return 0
