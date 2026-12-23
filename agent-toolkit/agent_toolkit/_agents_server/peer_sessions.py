"""同じ会話が起動した担当の観測を、動かす側によらず同じ形で返す。  pyfltr: allow-comment

候補の回復と週の上限は、自分のプロセスが持たない担当の結果からも判定する。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import pathlib
import sqlite3
from collections.abc import Iterable
from typing import Any

from agent_toolkit._agents_server import service_state, state
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, SessionResumeState, SessionState
from agent_toolkit._common import agents_db, usage_settings

_CODEC = service_state._StateCodec()
_WEEKLY_LIMITS = frozenset({"seven_day", "seven_day_opus", "seven_day_sonnet"})


@dataclasses.dataclass(frozen=True)
class Peer:
    session_id: str
    cwd: str
    launch_kind: LaunchKind
    model_type: str | None
    engine: str
    model: str | None
    effort: str | None
    candidate: ModelCandidate | None
    responded_at: str | None
    """失敗せずにモデルが応答した時刻。応答を観測していなければNone。  pyfltr: allow-comment"""
    weekly_limit_reset: float | None
    """週の上限で止まっている時の、解除の時刻（epoch秒）。  pyfltr: allow-comment"""


def decode_resume(agent: sqlite3.Row) -> SessionResumeState | None:
    if agent["resume"] is None:
        return None
    resume = _CODEC.decode(json.loads(agent["resume"]))
    assert isinstance(resume, SessionResumeState)
    return resume


def weekly_limit_reset(session: SessionState) -> float | None:
    resume_at = session.usage_limit_resume_at
    if session.status != "failed" and (
        session.status != "running" or resume_at is None or resume_at <= asyncio.get_running_loop().time()
    ):
        return None
    error = (session.pending_result or {}).get("error") if resume_at is not None else session.error
    if not isinstance(error, dict):
        return None
    if session.engine == "claude":
        limit = session.usage_limit
        weekly = (
            error.get("apiErrorStatus") == 429
            and limit is not None
            and limit.is_wait_target
            and limit.limit_type in _WEEKLY_LIMITS
        )
        return limit.resets_at if weekly and limit is not None else None
    if session.engine != "codex" or error.get("codexErrorInfo") != "usageLimitExceeded":
        return None
    usage = error.get("usageLimit")
    resets = usage.get("resetsAt") if isinstance(usage, dict) and usage.get("type") == "seven_day" else None
    if isinstance(resets, str):
        with contextlib.suppress(ValueError, OverflowError, OSError):
            return usage_settings.deadline(resets)
    return None


def of_sessions(sessions: Iterable[SessionState]) -> list[Peer]:
    return [
        _peer(session, session.session_id, weekly_limit_reset(session), failing=session.api_error is not None)
        for session in sessions
    ]


def _peer(session: SessionState | SessionResumeState, session_id: str, reset: float | None, *, failing: bool) -> Peer:
    failed = failing or session.error is not None or not session.model_output_observed
    return Peer(
        session_id,
        session.cwd,
        session.launch_kind,
        session.model_type,
        session.engine,
        session.model,
        session.effort,
        state.selected_candidate(session),
        None if failed else session.last_model_response_at,
        reset,
    )


def of_agents(launcher: str | None, state_root: pathlib.Path | None = None, *, excluded: str | None = None) -> list[Peer]:
    """`launcher`の会話が起動したrunnerの担当を、起動した順に返す。  pyfltr: allow-comment"""
    if launcher is None or not agents_db.exists(state_root):
        return []
    launchers = agents_db.same_worker(launcher, state_root)
    with agents_db.connect(state_root) as connection:
        agents = [
            agent
            for agent in connection.execute("SELECT * FROM agents ORDER BY created_at").fetchall()
            if agent["launcher"] in launchers
        ]
    found = []
    for agent in agents:
        if agent["id"] == excluded or (resume := decode_resume(agent)) is None:
            continue
        row = json.loads(agent["row"])
        found.append(_peer(resume, agent["id"], row.get("weekly_limit_reset"), failing=row.get("api_error") is not None))
    return found


def launch_records(state_root: pathlib.Path | None = None) -> dict[str, dict[str, Any]]:
    """runnerの担当の会話ごとに、登録簿と同じ項目の記録を返す。交代の前の会話も含める。  pyfltr: allow-comment

    コストやレビューの回数は会話のIDで記録されるため、担当のIDでなく会話のIDで引く。
    """
    if not agents_db.exists(state_root):
        return {}
    found: dict[str, dict[str, Any]] = {}
    with agents_db.connect(state_root) as connection:
        for agent in connection.execute("SELECT * FROM agents WHERE resume IS NOT NULL ORDER BY created_at").fetchall():
            replaced = connection.execute(
                "SELECT body FROM messages WHERE agent_id=? AND kind='replace' ORDER BY id", (agent["id"],)
            ).fetchall()
            versions = [json.loads(row["body"])["previous"]["resume"] for row in replaced] + [json.loads(agent["resume"])]
            chain = {resume.session_id: resume for resume in map(_CODEC.decode, versions)}
            for (conversation, resume), successor in zip(chain.items(), [*list(chain)[1:], None], strict=True):
                found[conversation] = {
                    **dataclasses.asdict(resume),
                    "launcher_session_id": agent["launcher"],
                    "owner_root_session_id": agent["owner_root"],
                    "handoff_successor": successor,
                }
    return found
