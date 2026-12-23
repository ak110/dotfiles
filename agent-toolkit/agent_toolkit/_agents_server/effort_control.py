from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import pathlib
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict, cast

from agent_toolkit._agents_server import engine_types
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import SessionResumeState, SessionState, local_now
from agent_toolkit._common import effort, effort_requests, message_format, session_registry
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.effort")


class _PendingRequest(TypedDict):
    session_id: str
    deadline: float
    actor: NotRequired[object]
    direction: NotRequired[object]


class AppliedEffort(TypedDict):
    previous_effort: str | None
    effort: str
    changed: bool
    at_boundary: bool
    applies: Literal["next_turn"]
    auto_resume: bool


async def process_requests(
    sessions: Mapping[str, SessionState],
    catalog: Callable[[str], Awaitable[list[dict[str, Any]]]],
    apply: Callable[[SessionState, str], Awaitable[None]],
    *,
    state_root: pathlib.Path | None = None,
    requests: Sequence[tuple[pathlib.Path, dict[str, Any]]] | None = None,
) -> None:
    pending = await run_file_operation(effort_requests.pending, state_root=state_root) if requests is None else requests
    groups: dict[str, list[tuple[pathlib.Path, _PendingRequest]]] = {}
    for path, payload in pending:
        groups.setdefault(str(payload.get("session_id")), []).append((path, cast(_PendingRequest, payload)))
    await asyncio.gather(*(_process_session(sessions, catalog, apply, group, state_root) for group in groups.values()))


async def _process_session(
    sessions: Mapping[str, SessionState],
    catalog: Callable[[str], Awaitable[list[dict[str, Any]]]],
    apply: Callable[[SessionState, str], Awaitable[None]],
    requests: Sequence[tuple[pathlib.Path, _PendingRequest]],
    state_root: pathlib.Path | None,
) -> None:
    for path, payload in requests:
        session_id = payload.get("session_id")
        session = sessions.get(session_id) if isinstance(session_id, str) else None
        if session is not None and path.stem in session.effort_request_results:
            try:
                await run_file_operation(effort_requests.respond, path, session.effort_request_results[path.stem])
            except OSError:
                _LOG.exception("effort応答を保存できない。保存先の権限を確認する: path=%s", path)
            continue
        response: dict[str, Any] = {"session_id": session_id}
        try:
            if session is None:
                raise ValueError(Check.OWNER.explain("所有MCPに対象sessionが無い。親へ同じ会話の再開を依頼する"))
            actor = payload.get("actor")
            if not isinstance(actor, str) or not actor:
                raise ValueError(Check.MISTAKE.explain("操作主体の会話IDが不正"))
            record_path = session_registry.registry_directory(state_root) / f"{session_id}.json"
            record = json.loads(await run_file_operation(record_path.read_text, encoding="utf-8"))
            if not isinstance(record, dict) or not effort_requests.authorized(actor, session.session_id, record):
                raise ValueError(Check.OWNER.explain("effortを変更できるのは自身と直接の親だけ"))
            deadline = payload["deadline"]
            levels = await supported_levels(session, catalog, deadline)
            async with session.turn_control_lock:
                if time.monotonic() >= deadline or not await run_file_operation(path.exists):
                    continue
                response.update(await change(session, payload.get("direction"), actor, levels, apply, deadline))
            warning = await session.publish_registration_async()
            if warning is not None:
                raise OSError(f"effort変更後の登録を保存できない: {warning}")
            await session.drain_registration()
        except Exception as error:  # noqa: BLE001  # 失敗を要求の応答へ記録する
            response["error"] = str(error)
            response["next_action"] = "atk agents showで対象と現在値を確認し、受理段が不明なら親へモデルの対応確認を依頼する"
        if session is not None:
            session.effort_request_results[path.stem] = response
        try:
            await run_file_operation(effort_requests.respond, path, response)
        except OSError:
            _LOG.exception("effort応答を保存できない。次の監視で保存だけ再試行する: path=%s", path)


async def supported_levels(
    session: SessionState | SessionResumeState, catalog: Callable[[str], Awaitable[list[dict[str, Any]]]], deadline: float
) -> tuple[str, ...]:
    if session.launch_kind != "delegate" or session.model_type == "cli":
        raise ValueError(Check.MISTAKE.explain("effort操作はcliを除くtask/delegateだけが対象"))
    if session.effort_levels:
        return session.effort_levels
    async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
        return (
            effort.catalog_levels(session.model or "", await catalog(session.engine))
            if session.engine == "codex"
            else await run_file_operation(effort.cli_levels, session.engine, session.model)
        )


async def change(
    session: SessionState,
    direction: object,
    actor: str,
    levels: tuple[str, ...],
    apply: Callable[[SessionState, str], Awaitable[None]],
    deadline: float,
) -> AppliedEffort:
    """会話の段を次のturnから変える。`session.turn_control_lock`を持って呼ぶ。  pyfltr: allow-comment"""
    previous = session.effort
    updated = _relative(previous, direction, levels)
    session.effort_levels = levels
    if updated != previous:
        async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
            await apply(session, updated)
        session.effort = updated
        session.effort_history += ((local_now(), previous or "", updated, actor),)
        if actor == session.session_id:
            session.reserve_effort_resume(session.turn_seq)
        session.touch()
    return applied(previous, updated, auto_resume=actor == session.session_id)


def change_ended(
    resume: SessionResumeState, direction: object, actor: str, levels: tuple[str, ...]
) -> tuple[SessionResumeState, AppliedEffort]:
    """終わった会話を次に再開する時の段を変える。  pyfltr: allow-comment"""
    updated = _relative(resume.effort, direction, levels)
    history = resume.effort_history
    if updated != resume.effort:
        history += ((local_now(), resume.effort or "", updated, actor),)
    changed = dataclasses.replace(resume, effort=updated, effort_levels=levels, effort_history=history)
    return changed, applied(resume.effort, updated, auto_resume=False)


def _relative(previous: str | None, direction: object, levels: tuple[str, ...]) -> str:
    if not isinstance(direction, str):
        raise ValueError(Check.MISTAKE.explain("effort操作はupかdownを指定する"))
    return effort.relative(previous, direction, levels)


def applied(previous: str | None, updated: str, *, auto_resume: bool) -> AppliedEffort:
    return {
        "previous_effort": previous,
        "effort": updated,
        "changed": updated != previous,
        "at_boundary": updated == previous,
        "applies": "next_turn",
        "auto_resume": auto_resume and updated != previous,
    }


async def resume_changed(
    sessions: Mapping[str, SessionState], send: Callable[[SessionState, str], Awaitable[engine_types.DeliveryResult]]
) -> None:
    for session in tuple(sessions.values()):
        reserved = session.effort_resume_turn is not None
        if not session.begin_effort_resume():
            if reserved and session.effort_resume_turn is None:
                # 予約の取消で公開できる状態になった結果へ、公開に要る終了時刻を付ける。  pyfltr: allow-comment
                session.touch()
            continue
        # 応答喪失時にも重複送信せず、失敗はsessionに残して親へ返す。
        body = message_format.auto_message(
            "自身が要求したeffort変更を次のturnへ適用して同じ会話を再開した。"
            "引き継ぎ記録と直前の成果を確認し、残る作業を続けよ。",
            source="agents-server",
            kind="effort-resume",
        )
        try:
            async with asyncio.timeout(90):
                result = await send(session, body)
            if result.get("delivery") not in {"reply_started", "steered", "queued", "reply_ambiguous"}:
                raise RuntimeError(f"effort変更後の再開を確認できない: {result}")
        except Exception as error:  # noqa: BLE001  # 失敗をsessionのerrorへ記録する
            session.error = {
                "message": str(error),
                "nextAction": "atk agents showで状態を確認し、親からsend_messageで続きを指示する",
            }
            session.touch()
        finally:
            session.finish_effort_resume()
            session.touch()
