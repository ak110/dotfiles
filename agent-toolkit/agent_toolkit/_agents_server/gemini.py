from __future__ import annotations

import contextlib
import dataclasses
import re
from collections.abc import Generator
from types import TracebackType
from typing import Literal

from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.session_errors import DelegateBackendError
from agent_toolkit._atk import config_resolution, usage_materials
from agent_toolkit._common import file_lock, payg_budget, payg_spending, session_registry, state_paths

_PAYMENT_REQUIRED = re.compile(r"(?:HTTP(?:/\d(?:\.\d)?)?\s+402\b|\(402\)|\b402 Payment Required|\bError 402\b)", re.I)


def payment_required(message: str) -> bool:
    """Gemini APIの残高不足（402）を示す文面か。agyは`Error 402`の警告文、APIは`HTTP 402`などで返す。  pyfltr: allow-comment"""
    return _PAYMENT_REQUIRED.search(message) is not None


def payment_required_notice(message: str) -> bool:
    """モデル出力でない`⚠`の警告応答が402を示すか。通常の出力中の`Error 402`は数えない。  pyfltr: allow-comment"""
    return message.lstrip(" \n").startswith("⚠") and payment_required(message)


@contextlib.contextmanager
def credit_slot() -> Generator[None]:
    path = state_paths.lock_dir() / "gemini-credits.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            file_lock.acquire_lock(handle, blocking=False)
        except OSError as error:
            raise StartCandidateUnavailable("Geminiの特典枠を取得できません", scope="launch_engine") from error
        try:
            yield
        finally:
            file_lock.release_lock(handle)


@dataclasses.dataclass
class Connection:
    kind: Literal["credits", "payg"]
    key: str = dataclasses.field(repr=False)
    turn: payg_spending.Turn | None = None
    session_id: str | None = None

    def bind(self, session_id: str) -> None:
        self.session_id = session_id
        if self.turn:
            payg_spending.default().bind(self.turn, session_id)

    def finish(self) -> None:
        if self.turn:
            payg_spending.default().end(self.turn, "finished" if self.session_id else "launch_failed")

    async def on_error(
        self, _kind: type[BaseException] | None, error: BaseException | None, _trace: TracebackType | None
    ) -> None:
        if not isinstance(error, DelegateBackendError):
            return
        message = str(error)
        if self.kind == "credits" and payment_required(message):
            await run_file_operation(usage_materials.observe_gemini_rejection, self.key)
            raise DelegateBackendError("Gemini API: HTTP 402") from None
        if self.key in message:
            raise DelegateBackendError(message.replace(self.key, "[REDACTED]")) from None


def acquire(
    resources: contextlib.AsyncExitStack, model: str | None, conversation_id: str | None, previous: str | None, seq: int
) -> Connection | None:
    if conversation_id:
        if previous is None:
            info = session_registry.resolve_conversation(conversation_id).resume_info
            previous = info.gemini_connection if info else None
        kind = previous or "subscription"
    else:
        kind = config_resolution.agy_payment(model)
    if kind == "subscription":
        return None
    if kind == "credits":
        resources.enter_context(credit_slot())
    key = config_resolution.resolve_mutable_setting(f"gemini_{kind}_api_key")
    if not key or not model or not model.startswith("gemini-"):
        raise StartCandidateUnavailable("Geminiの接続を確認できません", scope="launch_engine")
    if kind == "credits":
        if not usage_materials.credits_available(key):
            raise StartCandidateUnavailable("Gemini APIは残高不足です", scope="launch_engine")
        result = Connection(kind, key)
        resources.push_async_exit(result.on_error)
        return result
    if kind != "payg" or model not in payg_budget.gemini_models()[0]:
        raise StartCandidateUnavailable("Geminiの使用量か単価を確認できません", scope="launch_engine")
    path = state_paths.lock_dir() / "gemini-payg.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # 同時の起動が予算判定の版を互いに更新しないよう、仮計上だけを直列にする。 pyfltr: allow-comment
        with path.open("a+b") as handle:
            file_lock.acquire_lock(handle)
            try:
                turn = config_resolution.open_payg_turn(
                    "gemini",
                    launch=payg_spending.launch_id(),
                    turn=str(seq),
                    model=model,
                    role="delegate",
                    session_id=conversation_id,
                )
            finally:
                file_lock.release_lock(handle)
    except payg_spending.Refused as error:
        raise StartCandidateUnavailable(str(error), scope="launch_engine") from error
    result = Connection(kind, key, turn)
    resources.push_async_callback(run_file_operation, result.finish)
    resources.push_async_exit(result.on_error)
    return result
