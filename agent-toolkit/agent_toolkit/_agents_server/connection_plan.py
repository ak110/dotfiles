from __future__ import annotations

import contextvars
import dataclasses
import logging
import math
import sqlite3
import time
from collections.abc import Mapping
from typing import Any, cast

from agent_toolkit._agents_server import api_credits, child_environment, configured_model, engine_types
from agent_toolkit._agents_server.state import SessionResumeState, SessionState
from agent_toolkit._atk import claude_connection, claude_connection_plan, claude_release, config_resolution
from agent_toolkit._atk.claude_connection_plan import Block, Decision, Situation
from agent_toolkit._common import claude_usage_limit, connection_limit, delivery_class
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.claude")
_READ_ERRORS = (OSError, ValueError, sqlite3.Error)

STARTING_BLOCKS: contextvars.ContextVar[Mapping[str, Block] | None] = contextvars.ContextVar("STARTING_BLOCKS", default=None)


def current_kind(session: SessionState) -> str:
    return session.claude_connection or ("api" if session.claude_api_env_file else "inherit")


def use(session: SessionState, connection: claude_connection.Connection) -> None:
    session.claude_connection = connection.kind
    session.claude_api_env_file = connection.api_env_file


def used(session: SessionState) -> claude_connection.Connection | None:
    if session.claude_connection is None:
        return None
    return claude_connection.Connection(
        cast(claude_connection.ConnectionKind, session.claude_connection), session.claude_api_env_file
    )


def connection_choices(role: str, *, payg_mode: config_resolution.PaygMode = "all") -> claude_connection.Candidates:
    """週予算を確かめられない間は従量課金だけを外し、ほかの接続で仕事を続ける。 pyfltr: allow-comment(判断の理由)"""
    env = child_environment.inherited()
    try:
        return claude_connection.candidates(role, env=env, payg_mode=payg_mode)
    except _READ_ERRORS as error:
        _LOG.warning("利用枠の観測を読めないため、従量課金を除いて次の接続を選びます: %s", error)
        return claude_connection.candidates(role, env=env, payg_mode="exclude")


def with_shared_shortage(
    blocks: Mapping[str, Block], order: tuple[claude_connection.Connection, ...], now: float, credit_file: str | None = None
) -> dict[str, Block]:
    credit_file = next((item.api_env_file for item in order if item.kind == "credits"), None) or credit_file
    observed = api_credits.shortage_since("claude", credit_file, now)
    if observed is None:
        return dict(blocks)
    shared = claude_connection_plan.refused("credits", "api_credits", observed)
    own = blocks.get("credits")
    return {**blocks, "credits": shared if own is None or not own.active(now) else own}


def startable(
    order: tuple[claude_connection.Connection, ...], blocks: Mapping[str, Block]
) -> tuple[tuple[claude_connection.Connection, ...], str]:
    now = time.time()
    known = with_shared_shortage(blocks, order, now) if any(item.kind == "credits" for item in order) else dict(blocks)
    active = {kind: block for kind, block in known.items() if block.active(now)}
    return tuple(item for item in order if item.kind not in active), claude_connection_plan.describe(active, now)


def plan(session: SessionState, *, current: str | None = None, observe: bool = True) -> Decision:
    kind = current or current_kind(session)
    role = engine_types.claude_connection_role(session.model_type)
    now = time.time()
    limit = connection_limit.current()
    if limit is not None and not limit.prepaid:
        fixed = (claude_connection.Connection("subscription"),) if limit.kind == "subscription" else ()
        found = claude_connection.Candidates(fixed)
    elif limit is not None and limit.prepaid:
        found = (
            connection_choices(role, payg_mode="exclude")
            if claude_connection.managed()
            else claude_connection.Candidates((claude_connection.Connection("subscription"),))
        )
    elif kind == "inherit":
        found = claude_connection.Candidates((claude_connection.Connection("inherit"),))
    else:
        found = connection_choices(role)
    blocks = dict(session.claude_blocks)
    if kind == "credits" or any(item.kind == "credits" for item in found.connections):
        blocks = with_shared_shortage(blocks, found.connections, now, session.claude_api_env_file)
    limited = kind if kind == "inherit" else "subscription"
    if (
        observe
        and (block := blocks.get(limited)) is not None
        and block.active(now)
        and not block.postponed
        and claude_release.recovered(block, session.model_type or "delegate")
    ):
        _LOG.info("claude_usage_recovered session_id=%s turn=%s", session.session_id, session.turn_seq)
        blocks[limited] = dataclasses.replace(block, retry_at=now)
    decision = claude_connection_plan.decide(
        Situation(
            kind,
            found.connections,
            blocks,
            now,
            payg_fits=lambda: _payg_fits(session, role, peers=observe),
            other_candidate=lambda: configured_model.has_other_pass1_candidate(session),
            subscription_held=lambda: _subscription_held(session),
            started=session.has_started_work,
            diagnostics=found.diagnostics,
        )
    )
    if limit is not None and isinstance(decision, claude_connection_plan.Wait):
        reason = (
            "従量課金を使わない会話のため、解除を待つ"
            if limit.prepaid
            else "接続をサブスクリプションに固定した会話のため、解除を待つ"
        )
        return dataclasses.replace(decision, payg_reason=reason)
    return decision


def _payg_fits(session: SessionState, role: str, *, peers: bool) -> bool:
    try:
        return config_resolution.payg_turn_fits("claude", model=session.model, role=role, refresh_peers=peers)
    except _READ_ERRORS as error:
        _LOG.warning("従量課金の残りを読めないため、従量課金を除いて次の接続を選びます: %s", error)
        return False


def _subscription_held(session: SessionState) -> bool:
    from agent_toolkit._agents_server import launch_admission  # noqa: PLC0415

    try:
        block = launch_admission.claude_subscription_block(
            session.model_type or "delegate", new_work=configured_model.session_new_work(session)
        )
    except _READ_ERRORS as error:
        _LOG.warning("週次枠の観測を読めないため、サブスクリプションで続けます: %s", error)
        return False
    return block is not None


def connection_for_turn(session: SessionState, selected: claude_connection.Connection) -> claude_connection.Connection:
    """待つか引き継ぐ答えでも、届いた依頼は待つ先の接続で始める。断られれば、依頼が会話に残ったまま待ちへ入るためである。
    残高がないと分かっている特典クレジットだけは、始めても必ず失敗するため始めない。
    pyfltr: allow-comment(判断の理由)
    """
    decision = plan(session, current=selected.kind)
    if isinstance(decision, claude_connection_plan.Stay):
        return selected
    if isinstance(decision, claude_connection_plan.Move):
        return decision.connection
    if isinstance(decision, claude_connection_plan.Wait | claude_connection_plan.HandOff) and decision.kind != selected.kind:
        return claude_connection.Connection(cast(claude_connection.ConnectionKind, decision.kind))
    if selected.kind != "credits":
        return selected
    now = time.time()
    known = with_shared_shortage(session.claude_blocks, (), now, selected.api_env_file)
    raise delivery_class.mark(
        ActionableError(
            Check.AUTHORITY.explain(
                f"使えるClaudeの接続がないため、ターンを始めない。試した接続: {claude_connection_plan.describe(known, now)}"
            ),
            next_action="`claude auth login`か従量課金の週予算で使える接続を増やすか、次に試す時刻の後に送り直す",
        ),
        delivery_class.RESENDABLE,
    )


def release(session: SessionState, kind: str) -> None:
    if (block := session.claude_blocks.get(kind)) is not None:
        session.claude_blocks[kind] = dataclasses.replace(block, retry_at=time.time())


def postpone(session: SessionState, kind: str) -> None:
    if (block := session.claude_blocks.get(kind)) is not None:
        retry_at = time.time() + claude_connection_plan.CHECK_SECONDS
        session.claude_blocks[kind] = dataclasses.replace(block, retry_at=retry_at, postponed=True)


def answered(session: SessionState) -> None:
    session.claude_blocks.pop(current_kind(session), None)


def saved_blocks(resume: SessionResumeState) -> dict[str, Block]:
    if resume.claude_blocks or resume.claude_subscription_retry_at is None:
        return {kind: Block.restored(block) for kind, block in resume.claude_blocks.items()}
    retry_at = resume.claude_subscription_retry_at
    limit = claude_usage_limit.UsageLimitState("rejected", None, math.ceil(retry_at))
    return {"subscription": Block("usage_limit", time.time(), retry_at, limit=limit)}


def failure_details(session: SessionState) -> dict[str, dict[str, Any]]:
    return {kind: dict(detail) for kind, block in session.claude_blocks.items() if (detail := block.detail()) is not None}
