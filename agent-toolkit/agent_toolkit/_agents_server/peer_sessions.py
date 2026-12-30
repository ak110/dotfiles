from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime
import functools
import json
import logging
import pathlib
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._agents_server import service_state, state
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, SessionResumeState, SessionState
from agent_toolkit._common import agents_db, display_time, task_documents, usage_settings

_CODEC = service_state._StateCodec()
_LOG = logging.getLogger("agent-toolkit.agents-server.peer-sessions")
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
    weekly_limit_reset: float | None


@functools.lru_cache
def _warn_unreadable(agent_id: str, detail: str) -> None:
    """表示は同じ行を繰り返し読むため、同じ失敗は1回だけ残す。 pyfltr: allow-comment(判断の理由)"""
    _LOG.warning("resume_unreadable agent=%s error=%s", agent_id, detail)


def _decode(agent_id: str, saved: Any, row: Mapping[str, Any]) -> SessionResumeState:
    try:
        resume = _CODEC.decode(json.loads(saved) if isinstance(saved, str) else saved)
        if not isinstance(resume, SessionResumeState):
            raise TypeError(f"保存した再開情報の型が違う: {type(resume).__name__}")
        return dataclasses.replace(
            resume,
            status=row["status"],
            turn_seq=row["turn_seq"],
            finalized_at=row.get("finalized_at"),
            result_delivered=True,
        )
    except (ValueError, KeyError, TypeError) as error:
        _warn_unreadable(agent_id, f"{type(error).__name__}: {error}")
        raise


def decode_resume(agent: sqlite3.Row) -> SessionResumeState | None:
    return None if agent["resume"] is None else _decode(agent["id"], agent["resume"], json.loads(agent["row"]))


def readable_resume(agent: sqlite3.Row) -> SessionResumeState | None:
    """ほかの担当の状態を参考にする所で使い、読めない1件で宛先の操作や一覧を止めない。 pyfltr: allow-comment(判断の理由)"""
    with contextlib.suppress(ValueError, KeyError, TypeError):
        return decode_resume(agent)
    return None


def agent_resume(agent_id: str, state_root: pathlib.Path | None = None) -> SessionResumeState | None:
    if not agents_db.exists(state_root):
        return None
    with agents_db.connect(state_root) as connection:
        agent = agents_db.agent(connection, agent_id)
    return None if agent is None else readable_resume(agent)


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
    if launcher is None or not agents_db.exists(state_root):
        return []
    launchers = agents_db.same_worker(launcher, state_root)
    with agents_db.connect(state_root) as connection:
        agents = connection.execute(
            f"SELECT id, resume, row FROM agents WHERE launcher IN ({','.join('?' * len(launchers))})"  # noqa: S608
            " ORDER BY created_at",
            tuple(launchers),
        ).fetchall()
    found = []
    for agent in agents:
        if agent["id"] == excluded or (resume := readable_resume(agent)) is None:
            continue
        row = json.loads(agent["row"])
        found.append(_peer(resume, agent["id"], row.get("weekly_limit_reset"), failing=row.get("api_error") is not None))
    return found


def _lane_agents(
    connection: sqlite3.Connection,
    lanes: set[str],
    legacy: set[str],
    worktree: pathlib.Path | None,
    since: datetime.datetime | None,
) -> list[sqlite3.Row]:
    root = worktree.resolve() if worktree is not None else None

    @functools.cache
    def in_tree(cwd: str | None) -> bool:
        if root is None or not isinstance(cwd, str):
            return False
        try:
            return pathlib.Path(cwd).resolve().is_relative_to(root)
        except OSError, ValueError:
            return False

    def recent(value: str | None) -> bool:
        if since is None:
            return True
        created = display_time.parse_or_utc(value)
        return created is not None and created >= since

    def matches_lane(prompt: str | None) -> bool:
        if not isinstance(prompt, str) or not any(lane in prompt for lane in lanes):
            return False
        try:
            return task_documents.task_prompt_inputs(prompt).get("レーン識別子") in lanes
        except ValueError:
            return False

    connection.create_function("in_tree", 1, in_tree, deterministic=True)
    connection.create_function("recent", 1, recent, deterministic=True)
    connection.create_function("matches_lane", 1, matches_lane, deterministic=True)
    return connection.execute(
        """
        WITH legacy AS (SELECT value FROM json_each(:legacy)), versions(id, fields) AS (
          SELECT id, json_extract(resume,'$.fields') FROM agents
            WHERE instr(resume,'exec.subagent.md') OR instr(resume,'exec-review.subagent.md')
          UNION ALL
          SELECT agent_id, json_extract(body,'$.previous.resume.fields') FROM messages
            WHERE kind='replace' AND (instr(body,'exec.subagent.md') OR instr(body,'exec-review.subagent.md'))
        ), candidates AS (
          SELECT id, json_extract(fields,'$.task_role.value') AS role, fields FROM versions
            WHERE recent(json_extract(fields,'$.created_at.value'))
        ), workers AS (
          SELECT id FROM candidates WHERE role='exec.subagent.md'
            AND matches_lane(json_extract(fields,'$.prompt.value'))
        ), parents AS (
          SELECT conv_id FROM conversations WHERE agent_id IN workers
          UNION ALL SELECT conv_id FROM agents WHERE id IN workers
          UNION ALL SELECT value FROM legacy
        ), reviews AS (
          SELECT c.id FROM candidates c JOIN agents a ON a.id=c.id
          WHERE c.role='exec-review.subagent.md' AND (a.launcher IN parents
            OR (:tree AND (a.launcher IS NULL OR in_tree(json_extract(c.fields,'$.cwd.value')))))
        )
        SELECT id, launcher, owner_root, resume, row FROM agents
        WHERE resume IS NOT NULL AND (
          id IN workers OR id IN reviews
          OR conv_id IN legacy OR id IN (SELECT agent_id FROM conversations WHERE conv_id IN legacy)
        ) ORDER BY created_at
        """,
        {"tree": root is not None, "legacy": json.dumps(sorted(legacy))},
    ).fetchall()


def launch_records(
    state_root: pathlib.Path | None = None,
    *,
    lanes: set[str] | None = None,
    legacy: set[str] | None = None,
    worktree: pathlib.Path | None = None,
    since: datetime.datetime | None = None,
) -> dict[str, dict[str, Any]]:
    if not agents_db.exists(state_root):
        return {}
    found: dict[str, dict[str, Any]] = {}
    with agents_db.connect(state_root) as connection, agents_db.snapshot(connection):
        agents = (
            _lane_agents(connection, lanes, legacy or set(), worktree, since)
            if lanes is not None
            else connection.execute(
                "SELECT id, launcher, owner_root, resume, row FROM agents WHERE resume IS NOT NULL ORDER BY created_at"
            ).fetchall()
        )
        replaced: dict[str, list[str]] = defaultdict(list)
        for item in connection.execute(
            "SELECT agent_id, body FROM messages WHERE kind='replace'"
            " AND agent_id IN (SELECT value FROM json_each(?)) ORDER BY id",
            (json.dumps([agent["id"] for agent in agents]),),
        ):
            replaced[item["agent_id"]].append(item["body"])
    for agent in agents:
        previous = [json.loads(body)["previous"] for body in replaced.get(agent["id"], ())]
        try:
            versions = [
                *((saved["resume"], saved["row"]) for saved in previous),
                (agent["resume"], json.loads(agent["row"])),
            ]
            chain = {resume.session_id: resume for resume in (_decode(agent["id"], *version) for version in versions)}
        except ValueError, KeyError, TypeError:
            continue
        for (conversation, resume), successor in zip(chain.items(), [*list(chain)[1:], None], strict=True):
            found[conversation] = {
                **dataclasses.asdict(resume),
                "launcher_session_id": agent["launcher"],
                "owner_root_session_id": agent["owner_root"],
                "handoff_successor": successor,
            }
    return found
