from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import uuid
from collections.abc import AsyncGenerator, Awaitable

from agent_toolkit._agents_server import service_types


class MoveRequired(BaseException):
    """未配送の入力を現行世代へ渡す。通常のbackend失敗と区別する。"""

    def __init__(self, target: service_types.TurnTarget | None = None) -> None:
        super().__init__("新しいturnの受付先が変更されました")
        self.target = {} if target is None else target.copy()


@dataclasses.dataclass(frozen=True)
class Ticket:
    identifier: str
    generation: str
    new_turn: bool
    session_id: str | None


_TICKET: contextvars.ContextVar[Ticket | None] = contextvars.ContextVar("agents_server_turn_ticket", default=None)
_GATE: contextvars.ContextVar[TurnGate | None] = contextvars.ContextVar("agents_server_turn_gate", default=None)


class TurnGate:
    def __init__(self, generation: str, target: service_types.TurnTarget) -> None:
        self.generation = generation
        self.current = target.copy()
        self._condition = asyncio.Condition()
        self._freezes: set[str] = set()
        self._preparing = asyncio.Event()
        self._tickets: dict[str, tuple[Ticket, int]] = {}
        self._paused: set[str] = set()

    def capture(self) -> Ticket | None:
        ticket = _TICKET.get()
        return ticket if ticket is not None and ticket.identifier in self._tickets else None

    @contextlib.asynccontextmanager
    async def admit(
        self, *, new_turn: bool, session_id: str | None = None, ticket: Ticket | None = None
    ) -> AsyncGenerator[Ticket]:
        async with self._condition:
            inherited = ticket or self.capture()
            active = self._tickets.get(inherited.identifier) if inherited is not None else None
            if session_id in self._paused and active is None:
                raise MoveRequired(self.current)
            if new_turn:
                await self._condition.wait_for(
                    lambda: (
                        self.current["generation"] != self.generation
                        or not self._freezes
                        or active is not None
                        and active[0].new_turn
                    )
                )
                if self.current["generation"] != self.generation:
                    raise MoveRequired(self.current)
            if active is None:
                selected = Ticket(uuid.uuid4().hex, self.generation, new_turn, session_id)
                self._tickets[selected.identifier] = (selected, 1)
            elif new_turn and not active[0].new_turn:
                selected = Ticket(uuid.uuid4().hex, self.generation, True, session_id)
                self._tickets[selected.identifier] = (selected, 1)
            else:
                selected = active[0]
                self._tickets[selected.identifier] = (selected, active[1] + 1)
        current_token = _TICKET.set(selected)
        gate_token = _GATE.set(self)
        try:
            yield selected
        finally:
            _GATE.reset(gate_token)
            _TICKET.reset(current_token)
            async with self._condition:
                selected, references = self._tickets[selected.identifier]
                if references == 1:
                    del self._tickets[selected.identifier]
                else:
                    self._tickets[selected.identifier] = (selected, references - 1)
                self._condition.notify_all()

    async def freeze(self, token: str) -> None:
        async with self._condition:
            self._freezes.add(token)
            self._preparing.set()
            await self._condition.wait_for(lambda: not any(ticket.new_turn for ticket, _ in self._tickets.values()))

    async def observe_until_preparing(self, observe: Awaitable[object]) -> None:
        watching = asyncio.ensure_future(observe)
        preparing = asyncio.create_task(self._preparing.wait())
        try:
            done, _ = await asyncio.wait((watching, preparing), return_when=asyncio.FIRST_COMPLETED)
            if watching in done:
                watching.result()
        finally:
            watching.cancel()
            preparing.cancel()
            await asyncio.gather(watching, preparing, return_exceptions=True)

    def holders(self) -> list[str]:
        return sorted(
            ticket.session_id or "会話の作成・自動再開" for ticket, _references in self._tickets.values() if ticket.new_turn
        )

    async def thaw(self, token: str) -> None:
        """準備失敗した1起動だけを解除し、他の更新の静止を維持する。"""
        async with self._condition:
            self._freezes.discard(token)
            if not self._freezes:
                self._preparing.clear()
            self._condition.notify_all()

    async def observe_current(self, target: service_types.TurnTarget) -> None:
        """遅れた通知で受付を戻さず、待機中の入力へ確定した移譲先を示す。"""
        async with self._condition:
            if target["epoch"] >= self.current["epoch"]:
                self.current = target.copy()
                self._condition.notify_all()

    async def drain_session(self, session_id: str) -> None:
        async with self._condition:
            await self._condition.wait_for(
                lambda: not any(ticket.session_id == session_id for ticket, _ in self._tickets.values())
            )

    async def pause_session(self, session_id: str, *, drain: bool = True) -> None:
        async with self._condition:
            self._paused.add(session_id)
        if drain:
            await self.drain_session(session_id)

    async def resume_session(self, session_id: str) -> None:
        """所有を変更していない移譲の失敗だけを解除する。"""
        async with self._condition:
            self._paused.discard(session_id)
            self._condition.notify_all()


def current() -> TurnGate | None:
    return _GATE.get()


@contextlib.contextmanager
def bind(gate: TurnGate):
    token = _GATE.set(gate)
    try:
        yield
    finally:
        _GATE.reset(token)
