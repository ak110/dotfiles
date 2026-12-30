import os
from collections.abc import Mapping

from agent_toolkit._common import agents_db, context_policy, context_usage_record, delegated_session
from agent_toolkit._common.session_state import update_state
from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._atk.loop_state import orchestrator_identity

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
    environ = os.environ if environ is None else environ
    delegated = delegated_session.is_delegated(environ)
    orchestrator = agent_id is None and delegated and _is_orchestrator(session_id, payload, environ)
    due = context_policy.orchestrator_boundary_due if orchestrator else context_policy.boundary_due
    if tokens is None or not due(tokens, engine):
        return None
    handoff = not orchestrator and (delegated or agent_id is not None)
    final = handoff and tokens > context_policy.ROTATION_CEILING_TOKENS

    claimed = False
    key = _STATE_KEY if agent_id is None else f"{_STATE_KEY}:{agent_id}"

    def claim(state: dict) -> dict | None:
        nonlocal claimed
        previous = state.get(key)
        marker = usage.compacted_at
        last_end = 0
        final_notified = False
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
            compacted = marker > last_end
            final_notified = previous.get("final") is True and not compacted
            claimed = compacted or (final and not final_notified)
        else:
            claimed = True
        if not claimed and last_end == usage.checked_to:
            return None
        return {**state, key: {"session_id": session_id, "checked_to": usage.checked_to, "final": final or final_notified}}

    if not update_state(session_id, claim) or not claimed:
        return None
    if orchestrator:
        limit = context_policy.CODEX_LONG_CONTEXT_TOKENS
        price = f"Codexは1応答の入力が{limit:,}トークンを超えると単価が2倍になります。" if engine == "codex" else ""
        return (
            f"現在のセッションは約{tokens:,}トークンです。{price}作業の区切りで引き継ぎをファイルに書き、"
            "`atk wi process-loop handoff --file <ファイル>`で交代を求めてターンを終えてください。"
        )
    scope = (
        "残る作業の応答数の見込みによらず、このセッションでは続けず、"
        if final
        else f"残る作業に{context_policy.HANDOFF_MIN_RESPONSES}応答を超えてかかる見込みなら、このセッションで終えられる場合も、"
    )
    if agent_id is not None:
        # 組み込みの子も自分で圧縮を予約できないため、委譲先と同じく後任へ渡す。 pyfltr: allow-comment(外部制約)
        return (
            f"現在のセッションは約{tokens:,}トークンです。進行中の操作を終えた区切りで、"
            f"{scope}書き込みと自分が起動した処理を終えてから、"
            "完了した工程、確定した判断、残る工程を返却に書き、"
            "未完の単位を`続行できない区分: context_handoff`で返してターンを終えてください。"
            "委譲元が後任を起動します。"
        )
    if delegated:
        # 軽量起動の委譲先はスキルを読まないため、処置の要点を通知に含める。 pyfltr: allow-comment(判断の理由)
        return (
            f"現在のセッションは約{tokens:,}トークンです。進行中の操作を終えた区切りで、"
            f"{scope}{'書き込みと自分が起動した処理を終えてから、' if final else ''}"
            "再開情報を引き継ぎ記録先（無ければ返却）へ書き、"
            "未完の単位を`続行できない区分: context_handoff`で返してターンを終えてください"
            "（agent-toolkit:delegate/references/subagent.md「返却と終了」）。"
        )
    return (
        f"現在のセッションは約{tokens:,}トークンです。進行中の操作を終えた区切りで、"
        "agent-toolkit:atk-mode/SKILL.md「セッションの容量と作業の区切り」に従い、"
        "`compact_conversation`で圧縮を予約してください。対話で自動再開するなら`resume: true`を指定し、"
        "受理後はターンを終えてください。"
    )


def _is_orchestrator(session_id: str, payload: dict, environ: Mapping[str, str]) -> bool:
    cwd = payload.get("cwd")
    return (
        isinstance(cwd, str)
        and bool(cwd)
        and orchestrator_identity.is_orchestrator_cwd(cwd)
        and orchestrator_identity.is_orchestrator(session_id, environ.get(agents_db.AGENT_ENV))
    )
