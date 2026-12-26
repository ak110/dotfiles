from __future__ import annotations

import contextlib
import dataclasses
import re
import time
from types import TracebackType
from typing import Literal, cast

from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.session_errors import DelegateBackendError
from agent_toolkit._atk import antigravity_usage, config_resolution, usage_materials
from agent_toolkit._common import file_lock, payg_budget, payg_spending, session_registry, state_paths

_PAYMENT_REQUIRED = re.compile(
    r"(?:HTTP(?:/\d(?:\.\d)?)?\s+402\b|\(402\)|\b402 Payment Required|\bError 402\b)", re.I | re.ASCII
)


def payment_required(message: str) -> bool:
    """agyは`Error 402`の警告文、APIは`HTTP 402`などで返す。 pyfltr: allow-comment(外部制約)"""
    return _PAYMENT_REQUIRED.search(message) is not None


def credits_depleted(connection: str | None, reason: str) -> bool:
    return connection == "credits" and payment_required(reason)


def payment_required_notice(message: str) -> bool:
    return message.lstrip(" \n").startswith("⚠") and payment_required(message)


def interrupted_by_rejection(message: str) -> bool:
    """作業の途中の拒否は、それまでの返答の後ろに警告文が続く。モデルが引用した文と分けるため、末尾の段落に限る。
    pyfltr: allow-comment(外部制約)
    """
    _, head, detail = ("\n" + message.strip()).rpartition("\n⚠ agent executor error")
    return bool(head) and "\n\n" not in detail and payment_required(detail)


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


def start_order(model: str | None, effort: str | None) -> tuple[config_resolution.ConnectionKind, ...]:
    return _usable(config_resolution.agy_payments(model), model, effort)


def _usable(
    kinds: tuple[config_resolution.ConnectionKind, ...], model: str | None, effort: str | None
) -> tuple[config_resolution.ConnectionKind, ...]:
    if len(kinds) > 1 and antigravity_usage.antigravity_exhausted_until(model, now=time.time()) is not None:
        kinds = tuple(kind for kind in kinds if kind != "subscription")
    return tuple(kind for kind in kinds if config_resolution.agy_offers(kind, model, effort)) or kinds


def acquire(
    resources: contextlib.AsyncExitStack,
    model: str | None,
    effort: str | None,
    conversation_id: str | None,
    previous: str | None,
    seq: int,
) -> Connection | None:
    if conversation_id:
        if previous is None:
            info = session_registry.resolve_conversation(conversation_id).resume_info
            previous = info.gemini_connection if info else None
        if previous is None:
            return None
        kinds = _usable(
            (
                cast("config_resolution.ConnectionKind", previous),
                *(kind for kind in config_resolution.agy_payments(model) if kind != previous),
            ),
            model,
            effort,
        )
    else:
        kinds = start_order(model, effort)
    refusal = StartCandidateUnavailable("Geminiの接続を確認できません", scope="launch_candidate")
    for kind in kinds:
        if kind == "subscription":
            return None
        try:
            return _open(resources, kind, model, conversation_id, seq)
        except StartCandidateUnavailable as error:
            refusal = error
    # 続きのターンでは、使える接続がなければ枠へ渡し、枠の解除を待つ今の扱いに乗せる。 pyfltr: allow-comment(判断の理由)
    if conversation_id:
        return None
    raise refusal


def _open(
    resources: contextlib.AsyncExitStack, kind: str, model: str | None, conversation_id: str | None, seq: int
) -> Connection:
    key = config_resolution.resolve_mutable_setting(f"gemini_{kind}_api_key")
    if not key or not model or not model.startswith("gemini-"):
        raise StartCandidateUnavailable("Geminiの接続を確認できません", scope="launch_candidate")
    if kind == "credits":
        if not usage_materials.credits_available(key):
            raise StartCandidateUnavailable("Gemini APIは残高不足です", scope="launch_candidate")
        result = Connection(kind, key)
        resources.push_async_exit(result.on_error)
        return result
    if kind != "payg" or model not in payg_budget.gemini_models()[0]:
        raise StartCandidateUnavailable("Geminiの使用量か単価を確認できません", scope="launch_candidate")
    path = state_paths.lock_dir() / "gemini-payg.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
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
        raise StartCandidateUnavailable(str(error), scope="launch_candidate") from error
    result = Connection(kind, key, turn)
    resources.push_async_callback(run_file_operation, result.finish)
    resources.push_async_exit(result.on_error)
    return result
