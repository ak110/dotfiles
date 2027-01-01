from __future__ import annotations

import logging
import os
import sqlite3

from agent_toolkit._common import agents_db
lazy from agent_toolkit._agents_server import conversation_inputs, launch_requests_inputs, unread_sends

_LOG = logging.getLogger("agent-toolkit.hooks.runner-followups")
_WAIT_SECONDS = 5.0


def take(conversation_id: str) -> list[str]:
    """実行中のターンへ入力を足せないAntigravityの担当へ、預かった追送を、次にモデルを呼ぶ前に渡す。
    DBが混む間は待たずに、次の呼び出しで渡す。 pyfltr: allow-comment(判断の理由)
    """
    agent_id, run_id = os.environ.get(agents_db.AGENT_ENV), os.environ.get(agents_db.RUN_ENV, "")
    if not agent_id or not run_id.startswith(agents_db.STEERED_RUN):
        return []
    try:
        with agents_db.connect(create=False, wait_seconds=_WAIT_SECONDS) as connection:
            if all(row["taken_by"] is not None for row in agents_db.open_requests(connection, agent_id)):
                return []
            given = agents_db.steered(connection, agent_id, run_id)
            if not all(conversation_inputs.recorded("agy", conversation_id, row["id"]) for row in given):
                # 渡す前に止まった追送はターンの終わりに渡し直すため、後の追送に先を越させない。
                # pyfltr: allow-comment(判断の理由)
                return []
            found = agents_db.steer(connection, agent_id, run_id, conversation_id)
            return [launch_requests_inputs.wrap_delivery_body(unread_sends.marked(row)) for row in found]
    except (OSError, sqlite3.Error) as error:
        _LOG.warning("followups_not_taken agent=%s error=%s", agent_id, error)
        return []
