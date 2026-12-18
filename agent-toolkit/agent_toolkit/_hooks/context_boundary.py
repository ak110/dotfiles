import os
import pathlib
from collections.abc import Mapping

from agent_toolkit._common import context_policy, context_usage_record, delegated_session
from agent_toolkit._common.session_state import update_state
from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._atk.loop import runner

_STATE_KEY = "context_boundary_notified"


def boundary_notice(session_id: str, payload: dict, environ: Mapping[str, str] | None = None) -> str | None:
    path = payload.get("transcript_path")
    path = path if isinstance(path, str) and path else None
    if is_antigravity_payload(payload):
        return None
    engine = "codex" if is_codex_payload(payload) else "claude"
    agent_id = payload.get("agent_id")
    agent_id = agent_id if isinstance(agent_id, str) and agent_id else None
    turn_id = payload.get("turn_id")
    if agent_id is None and (path is None or (engine == "codex" and (not isinstance(turn_id, str) or not turn_id))):
        return None
    usage = context_usage_record.context_usage(
        session_id,
        engine,
        path,
        codex_turn_id=turn_id if engine == "codex" and isinstance(turn_id, str) and turn_id else None,
        agent_id=agent_id,
    )
    tokens = usage.tokens
    delegated = delegated_session.is_delegated(os.environ if environ is None else environ)
    orchestrator = agent_id is None and delegated and _is_orchestrator(payload)
    # pyfltr: allow-comment -- 対話のメインは圧縮の操作がユーザーに及ぶため、Codexでも従来の境界のまま。
    priced = engine if agent_id is not None or delegated else None
    due = context_policy.orchestrator_boundary_due if orchestrator else context_policy.boundary_due
    if not due(tokens, priced):
        return None

    claimed = False
    key = _STATE_KEY if agent_id is None else f"{_STATE_KEY}:{agent_id}"

    def claim(state: dict) -> dict | None:
        nonlocal claimed
        previous = state.get(key)
        marker = usage.compacted_at
        last_end = 0
        if isinstance(previous, dict) and previous.get("session_id") == session_id and type(previous.get("checked_to")) is int:
            last_end = previous["checked_to"]
            if last_end > usage.checked_to:
                return None
            if not marker and last_end < usage.tail_start:
                found = context_usage_record.compaction_in_gap(
                    usage.record, session_id, engine, last_end, usage.tail_start, agent_id=agent_id
                )
                if found is None:
                    return None
                marker = found
            claimed = marker > last_end
        else:
            claimed = True
        if not claimed and last_end == usage.checked_to:
            return None
        return {**state, key: {"session_id": session_id, "checked_to": usage.checked_to}}

    if not update_state(session_id, claim) or not claimed:
        return None
    # pyfltr: allow-comment -- Codexの委譲先は「終えられる」と判断して続け、単価が上がる大きさまで伸ばしていた。
    codex = priced == "codex"
    limit = context_policy.CODEX_LONG_CONTEXT_TOKENS
    price = f"Codexは1応答の入力が{limit:,}トークンを超えると単価が2倍になります。" if codex else ""
    unless = "返却を書くだけで終わる場合を除き" if codex else "残る作業をこの会話で終えられなければ"
    if agent_id is not None:
        # pyfltr: allow-comment -- 組み込みの子も自分で圧縮を予約できないため、委譲先と同じく後任へ渡す。
        return (
            f"現在の会話は約{tokens:,}トークンです。{price}進行中の操作を終えた区切りで、"
            f"{unless}、書き込みと自分が起動した処理を終えてから、"
            "完了した工程、確定した判断、残る工程を返却に書き、"
            "未完の単位を`続行できない区分: context_handoff`で返してターンを終えてください。"
            "委譲元が後任を起動します。"
        )
    if delegated:
        if orchestrator:
            return (
                f"現在の会話は約{tokens:,}トークンです。{price}作業の区切りで引き継ぎをファイルに書き、"
                "`atk wi process-loop handoff --file <ファイル>`で交代を求めてturnを終えてください。"
            )
        # pyfltr: allow-comment -- 軽量起動の委譲先はスキルを読まないため、処置の要点を通知に含める。
        return (
            f"現在の会話は約{tokens:,}トークンです。{price}進行中の操作を終えた区切りで、"
            f"{unless}、再開情報を引き継ぎ記録先（無ければ返却）へ書き、"
            "未完の単位を`続行できない区分: context_handoff`で返してターンを終えてください"
            "（agent-toolkit:atk-mode/SKILL.md「会話の容量と作業の区切り」）。"
        )
    return (
        f"現在の会話は約{tokens:,}トークンです。進行中の操作を終えた区切りで、"
        "agent-toolkit:atk-mode/SKILL.md「会話の容量と作業の区切り」に従って処置してください。"
    )


def _is_orchestrator(payload: dict) -> bool:
    """process-loopのオーケストレーターか。  pyfltr: allow-comment

    スーパーバイザーはオーケストレーターを自分の記録の中の作業ディレクトリで起動する。
    """
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return False
    try:
        return pathlib.Path(cwd).resolve() == runner.orchestrator_cwd().resolve()
    except OSError:
        return False
