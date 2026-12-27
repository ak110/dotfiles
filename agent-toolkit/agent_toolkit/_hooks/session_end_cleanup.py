"""SessionEndフック: 期限切れの共有状態JSONを回収する。

セッション終了イベントは、同じ`session_id`が後から再び使われる場合にも発火する。
`--continue`・`--resume`・`/resume`で戻ると同じ`session_id`で会話が続くため、
このイベントを契機に状態を削除すると再開後の記録が失われる。
そのため通常は削除せず、更新から一定期間が経過した他セッションの状態だけを回収する。
命名の種別と前回設定名も通常状態と同じ寿命で保持する。
自セッション自身の状態は、記録がないまま期間が経過した場合も回収対象から除く。
期限による回収は1日1回に限り、会話のプロセスから切り離して動かす（`_agents_server/expiry_sweep.py`）。
SessionEndは委譲先のターンごとにも発火し、回収1回が登録簿や記録の全件を読むためである。

例外は終了理由が`clear`の場合とする。この理由は会話が破棄されたことを示し、
この終了の後に同じ会話へ戻ることはないため、状態を保持する意味がない。
`session_id`が再利用された場合には、残った記録が誤った判定材料になる。

SessionStartが作成するセッションのmanaged-tempも、同じ理由でSessionEndでは削除しない。
`agents_server`経由のセッションはターンごとにSessionEndが発火し、後続のターンと委譲先が同じ領域の成果物を読む。
記録と領域自体は日次の掃引へ委ね（終了を確かめた会話の領域は最終更新から1日、それ以外は7日）、消費終了を確認できた再生成環境だけを先に回収する。
未回収の結果・後続担当・生存する所有者がある領域は保持し、中断時も次の日次掃引で再判定する。

本処理は`agent-toolkit/hooks/hooks.json`で非同期（`"async": true`）に登録する。
監査記録は`docs/development/audit-records-hooks-lifecycle.md`の「agent-toolkit/hooks/hooks.json：SessionEndの非同期化：2026年9月24日」にある。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import functools
import json
import os

lazy from agent_toolkit._agents_server import expiry_sweep
lazy from agent_toolkit._atk.agents_exit_session import sweep_function_hook_files
lazy from agent_toolkit._atk.managed_temp import creation, resources, sweep
lazy from agent_toolkit._common import registry_index
lazy from agent_toolkit._common.session_state import delete_state

_DISCARDED_REASON = "clear"


def main(payload_text: str) -> int:
    try:
        payload = json.loads(payload_text or "{}")
    except json.JSONDecodeError, ValueError:
        return 0
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "SessionEnd":
        return 0
    from agent_toolkit._atk import run_skill_batch_hook  # noqa: PLC0415

    run_skill_batch_hook.hook_request(payload, host="codex" if os.environ.get("CODEX_THREAD_ID") else "claude")
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        session_id = None
    discarded = payload.get("reason") == _DISCARDED_REASON
    with contextlib.suppress(OSError):
        expiry_sweep.launch(session_id)
    if discarded:
        with contextlib.suppress(OSError):
            sweep_function_hook_files(keep_session_id=session_id, clear=True)
    with contextlib.suppress(OSError, ValueError):
        area = creation.find_session_temp(session_id) if session_id is not None else None

        if area is not None and not sweep.has_live_owner(area) and session_id not in registry_index.pending_conversations():
            cleaned = resources.cleanup_regenerable(area, references=functools.cache(resources.process_references))
            resources.log_retained(cleaned["retained"])
    if not discarded or session_id is None:
        return 0
    delete_state(session_id)
    return 0
