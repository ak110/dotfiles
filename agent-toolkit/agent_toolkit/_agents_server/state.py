from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
import typing
from collections.abc import Callable
from typing import Any

from agent_toolkit._agents_server import delivery_uncertainty, state_resume, turn_state
from agent_toolkit._agents_server.result_projection import append_result_next_action
from agent_toolkit._common import task_documents
from agent_toolkit._common.next_action import ActionableError

MODEL_OVERRIDE_RECORD: contextvars.ContextVar[str | None] = contextvars.ContextVar("MODEL_OVERRIDE_RECORD", default=None)

ResumeDelivery = state_resume.ResumeDelivery
ResumePrompt = state_resume.ResumePrompt
SessionResumeState = state_resume.SessionResumeState
begin_reply = state_resume.begin_reply
fast_mode_fields = state_resume.fast_mode_fields
initialize_turn = state_resume.initialize_turn
selected_candidate = state_resume.selected_candidate
terminal_result_payload = state_resume.terminal_result_payload
previous_result_payload = state_resume.previous_result_payload
local_now = state_resume.local_now

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.session_state import SessionState as SessionState


def __getattr__(name: str) -> Any:
    if name == "SessionState":
        from agent_toolkit._agents_server.session_state import SessionState

        return SessionState
    raise AttributeError(name)


_LOG = logging.getLogger("agent-toolkit.agents-server.state")

DEFAULT_KILL_TIMEOUT = delivery_uncertainty.DEFAULT_KILL_TIMEOUT
# CodexのAPI再試行が本値を超えて続くと、`atk agents wait`が委譲元へ1度返す。
# Codexの応答ストリームの無応答上限300秒の2回分を超えた再試行を、一時的な切断と区別する。
# pyfltr: allow-comment(判断の理由)
API_RETRY_NOTICE_SECONDS = 600.0
HOST_BACKGROUND_THRESHOLD_SECONDS = 120.0
# バックエンドがセッションの初期化を完了するまでagents_serverが待つ上限秒数と、同じ候補で試みる回数。
# Claude Codeの記録では、`start`の呼び出しから起動された子セッションの記録の先頭エントリまでの
# 経過が233件中232件で47.65秒以内に収まり、残る1件が604.22秒だった。
# 同じ母集団のうち7件は初期化が到達せず、ホストがMCPツール呼び出しを1800.5秒で打ち切っていた。
# 1回の上限は観測の上位側の47.65秒を含む値とし、回数との積へ起動直後の可用性失敗を待つ上限
# （`_agents_server/manager.py`のSTART_AVAILABILITY_TIMEOUT）を直列に加えた和が
# HOST_BACKGROUND_THRESHOLD_SECONDSを下回るように選ぶ。
# この関係が成立しなくなると、初期化の失敗が確定する前にホストがツール呼び出しを背景へ移し、
# 委譲元は`start`の失敗を受け取らないまま待機へ進む。
# 監査記録は`docs/development/audit-records-agents-server.md`の
# 「agent-toolkit/agent_toolkit/_agents_server/state.py：セッション初期化の待機上限：2026年9月11日」にある。
# pyfltr: allow-comment(判断の理由)
SESSION_INITIALIZATION_TIMEOUT = 50.0
SESSION_INITIALIZATION_ATTEMPTS = 2
SESSION_INITIALIZATION_RETRY_INTERVAL = 2.0
# Codex CLI 0.152.0で利用上限に達した状態のターンは、バックエンドの起動応答から3.84〜4.27秒後に`turn/completed`で失敗した（
# 2026-09-02、`explore_fast`候補`gpt-5.6-terra/medium`で3回測定）。
# 可用性失敗は最初のモデル出力より前に生じるため、正常起動ではモデル出力の観測で上限を待たずに打ち切る。
# pyfltr: allow-comment(判断の理由)
START_AVAILABILITY_TIMEOUT = 15.0
# Antigravityは最初のモデル出力が遅く（2026-12-26の中央値16.45秒）、上限まで待つ起動が大半になる。
# 利用上限の失敗35件（2026-12-17〜23）は依頼の送信から1.2〜5.1秒で届き、結果を確定する前に待つCLIの終了は0.57〜0.74秒だった
# （2026-12-26に5回測定）ため、その和に余裕を加えた値で打ち切る。
# pyfltr: allow-comment(判断の理由)
AGY_START_AVAILABILITY_TIMEOUT = 8.0
TERMINAL_STATUSES = turn_state.TERMINAL_STATUSES


ModelCandidate = tuple[str, str, str]
LaunchKind = task_documents.LaunchKind
_TOUCH_LISTENERS: set[Callable[[], None]] = set()
_TOUCH_OWNERS: dict[Callable[[], None], tuple[dict[str, SessionState], Callable[[str], None] | None]] = {}
_TERMINAL_LISTENERS: set[Callable[[SessionState], None]] = set()


def append_bounded(existing: str, delta: str, limit: int = 4000) -> str:
    value = existing + delta
    return value if len(value) <= limit else value[-limit:]


@dataclasses.dataclass(frozen=True)
class RetryChain:
    count: int
    first_at: str

    @classmethod
    def advance(cls, previous: RetryChain | None) -> RetryChain:
        return cls(1, local_now()) if previous is None else cls(previous.count + 1, previous.first_at)


@dataclasses.dataclass(frozen=True)
class ActiveItem:
    item: dict[str, Any]
    started_at: str


@dataclasses.dataclass(frozen=True)
class LiveTask:
    task_type: str
    description: str
    started_at: str
    waits_for_children: bool = False


def cancelled_by_resume_stop(error: BaseException) -> bool:
    resume = turn_state.AUTO_RESUME.get()
    return isinstance(error, asyncio.CancelledError) and resume is not None and resume.cancelled


def finish_unowned_start(
    initialized: asyncio.Future[SessionState],
    turn_seq: int,
    error: BaseException,
    *,
    session: SessionState | None = None,
) -> bool:
    if initialized.done() and not initialized.cancelled() and initialized.exception() is None:
        session = initialized.result()
    if session is None or session.turn_seq != turn_seq or session.turn_completed or session.terminal:
        return False
    if cancelled_by_resume_stop(error):
        return False
    session.clear_hold()
    session.status = "failed"
    session.error = (
        {"message": error.reason, "next_action": error.next_action}
        if isinstance(error, ActionableError)
        else append_result_next_action(
            {"message": f"初期化の受付確定前に所有タスクが終了した: {type(error).__name__}"},
            "showで元のターンの状態と結果を確認し、新しいターンが始まっていなければ同じ入力を送る",
        )
    )
    session.record_turn_completed()
    session.touch()
    return True
