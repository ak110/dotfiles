from __future__ import annotations

import contextlib
import datetime
import json
import pathlib
import shlex
import socket
import sqlite3
from typing import NamedTuple

from agent_toolkit._common import agents_db_storage

CORRECTION_GUIDANCE = (
    "是正（不足・誤り・疑いの指摘）なら、直す前に`agent-basics:bugfix`で原因を調べ、再発防止まで決めてから返事を書く"
    "（`agent-toolkit:atk-mode`「発話を受けた最初の応答」）。"
)
ROLE = "user-reply"
SAME_HANDLER_WINDOW_SECONDS = 3600
"""前の返事の担当が同じホストにいて終わってから60分以内なら、同じ会話へ返信を送る上限秒数。 pyfltr: allow-comment(判断の理由)"""


class PreviousSession(NamedTuple):
    host: str
    session: str
    agent_id: str | None = None
    resumable: bool = False


def _parse_iso(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)


def _is_user_reply_agent(row_json: object, resume_json: object) -> bool:
    if isinstance(row_json, str) and row_json:
        try:
            row = json.loads(row_json)
        except ValueError:
            row = {}
        if isinstance(row, dict):
            label = row.get("label")
            if isinstance(label, str) and label.startswith(f"{ROLE}-"):
                return True
    if isinstance(resume_json, str) and resume_json:
        try:
            resume = json.loads(resume_json)
        except ValueError:
            resume = {}
        fields = resume.get("fields") if isinstance(resume, dict) else None
        task_role = fields.get("task_role") if isinstance(fields, dict) else None
        if isinstance(task_role, dict) and task_role.get("value") == f"{ROLE}.subagent.md":
            return True
    return False


def _lookup_local_reply_agent(
    session: str, *, state_root: pathlib.Path | None = None, now: datetime.datetime | None = None
) -> tuple[str | None, bool]:
    db_path = agents_db_storage.database_path(state_root)
    if not db_path.is_file():
        return None, False
    current_time = now if now is not None else datetime.datetime.now(datetime.UTC)
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)) as conn:
            found = conn.execute(
                "SELECT id, state, row, resume, updated_at FROM agents WHERE id = ? OR conv_id = ? ORDER BY updated_at DESC LIMIT 1",
                (session, session),
            ).fetchone()
            if found is None:
                conv = conn.execute(
                    "SELECT agent_id FROM conversations WHERE conv_id = ? LIMIT 1",
                    (session,),
                ).fetchone()
                if conv is not None:
                    found = conn.execute(
                        "SELECT id, state, row, resume, updated_at FROM agents WHERE id = ? LIMIT 1",
                        (conv[0],),
                    ).fetchone()
            if found is None:
                return None, False
            agent_id, state, row_json, resume_json, updated_at = found
            if not isinstance(agent_id, str) or not _is_user_reply_agent(row_json, resume_json):
                return None, False
            if state not in {"idle", "completed"}:
                return agent_id, False
            try:
                row = json.loads(row_json) if isinstance(row_json, str) and row_json else {}
            except ValueError:
                row = {}
            if isinstance(row, dict) and row.get("status") not in {None, "completed"}:
                return agent_id, False
            result_row = conn.execute(
                "SELECT created_at FROM messages WHERE agent_id = ? AND kind = 'result' ORDER BY id DESC LIMIT 1",
                (agent_id,),
            ).fetchone()
            ended_at = _parse_iso(result_row[0] if result_row is not None else None) or _parse_iso(updated_at)
            if ended_at is None:
                return agent_id, False
            elapsed = (current_time - ended_at).total_seconds()
            return agent_id, 0 <= elapsed <= SAME_HANDLER_WINDOW_SECONDS
    except sqlite3.Error, OSError:
        return None, False


def resolve_previous(
    host: str | None,
    session: str | None,
    *,
    current_host: str | None = None,
    state_root: pathlib.Path | None = None,
    now: datetime.datetime | None = None,
) -> PreviousSession | None:
    if not host or not session:
        return None
    local_host = current_host or socket.gethostname()
    if host != local_host:
        return PreviousSession(host, session, agent_id=None, resumable=False)
    agent_id, resumable = _lookup_local_reply_agent(session, state_root=state_root, now=now)
    return PreviousSession(host, session, agent_id=agent_id, resumable=resumable)


def previous_param(previous: PreviousSession, *, current_host: str | None = None) -> str:
    local_host = current_host or socket.gethostname()
    target = previous.agent_id or previous.session
    if previous.host == local_host:
        cmd = f"atk agents logs {target}"
    else:
        cmd = f"{previous.host}へ接続して `atk agents logs {target}`"
    return f"host={previous.host}, session={previous.session}, 記録を読むコマンド={cmd}"


def classification(shown: set[str]) -> str:
    if ROLE in shown:
        return ""
    shown.add(ROLE)
    return (
        "起動案内のある各発話について、すぐ答えられる質問と補足・認可・好みの回答にはそのまま応えてください。"
        "調査が要る発話（是正と、原因・仕組み・案の比較などの問い・提案）だけ、調査も返事も専用の担当に任せてください。"
    )


def _launch(utterance: str, name: str, *, claim: str = "", previous: PreviousSession | None = None) -> str:
    """読む案内では、受け手が手順を開かずにほかの仕事の合間に答えたため、起動のコマンドを渡す。
    pyfltr: allow-comment(判断の理由)
    """
    label = f"{ROLE}-{name.removesuffix('.md')}"
    recovery = f"回答待ちか起動を断られた時は`atk wi return-to-inbox {name}`で戻してください。" if claim else ""
    prev_arg = f" --param 前の担当={shlex.quote(previous_param(previous))}" if previous is not None else ""
    start_cmd = (
        f"`atk agents start --role {ROLE} --param 発話='{utterance}' --label {label}"
        f" --claude-quota-override 'ユーザーが返事を待っている'{prev_arg}`"
    )
    if previous is not None and previous.resumable and previous.agent_id:
        contract = json.dumps({"": f"追加の依頼: {name}の最新の返信に返事をする"}, ensure_ascii=False)
        prompt_text = f"UWI {name}に新しい返信が届いた。atk wi show {name} --pullで読み、返事を続ける。"
        resume_cmd = (
            f"`atk agents send-message {previous.agent_id}"
            f" --contract-changes {shlex.quote(contract)}"
            f" --prompt {shlex.quote(prompt_text)}`"
        )
        return (
            "調査を任せる時は、"
            f"`atk agents list`で`{label}`が動作中なら、起動せず`atk agents send-message`で追加の投稿を伝えてください。"
            f"動作中でなければ、{claim}前の返事の担当（{previous.agent_id}）が60分以内に終わったため、"
            f"新しい担当を起こさず{resume_cmd}で同じ会話へ返信を送ってください。"
            f"再開を断られた時は、次のコマンドで新しい担当を起こしてください: {start_cmd}。{recovery}"
        )
    return (
        "調査を任せる時は、"
        f"`atk agents list`で`{label}`が動作中なら、起動せず`atk agents send-message`で追加の投稿を伝えてください。"
        f"動作中でなければ、{claim}次のコマンドで起こしてください: {start_cmd}。{recovery}"
    )


def launch_for_uwi(filename: str, *, shown: set[str] | None = None, previous: PreviousSession | None = None) -> str:
    if shown is None:
        shown = set()
    guidance = classification(shown)
    if "UWI" not in shown:
        shown.add("UWI")
        guidance += (
            "各UWIの着手後に最新の投稿と添付を読み、聞き直しへの回答待ちなら起動せず戻してください。"
            "「発話の理解」だけを投稿して止まった担当の仕事は引き継ぎます。"
            "`source: glatasks`の質問型で要求の全文が添付済みなら、起動せずレーンへ渡してください。"
            "報告への訂正は通常の返事として扱い、関連する作業へ反映してください。"
        )
    claim = f"`atk wi start-processing {filename}`に成功した時だけ、`atk wi show {filename}`を読み、まだ担当が必要なら"
    return guidance + _launch(f"UWI {filename}", filename, claim=claim, previous=previous)


def launch_for_wi(filename: str | None = None) -> str:
    return _launch(f"WI {filename or '<ファイル名>'}", filename or "<ファイル名から.mdを除いた名前>")
