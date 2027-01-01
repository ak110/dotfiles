from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import pathlib
import sqlite3
import threading
from collections import Counter, defaultdict
from collections.abc import Generator
from typing import Any, override
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    cli_turn,
    resume_waits,
    runner,
    runner_wait,
    state,
    turn_state,
    unread_sends,
    wait_output,
)
from agent_toolkit._common import (
    agents_db,
    agents_replacement,
    agents_replies,
)
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _complete
from agent_toolkit._testing.interleaving_properties import Property
from agent_toolkit._testing.runner_support import add_child, end_child

AGENT = "a2-model"
HELD = ("send-held", "send-held-together")
STEERED = ("send-steered", "send-steered-lost")
UNREAD = ("send-unread", "send-unread-left", "send-unclosed")
TAKEN_BACK = ("send-taken-back", "send-taken-back-late")
OVERLOADED = ("send-overloaded", "interrupt-overloaded", "stop-overloaded")
CHILDREN = ("send-children", "interrupt-children", "receive-children", "send-children-ended")
EARLY, LATE = "a2-early", "a2-late"
WAITS = ("wait", "wait-killed-before-print", "wait-killed-after-print")
TOKENS = ("依頼その1", "依頼その2", "依頼その3", "依頼その4")
TWICE = ("renew-twice", "renew-ended")
RENEWING = ("renew", "renew-received", "renew-unread", *TWICE)
REPLACING = ("replace", *RENEWING)
OVERRIDE = "モデル設定の上書き: 工程=explore; 指定値=claude:haiku/low; 区分=user_instruction。"


class Killed(BaseException):
    pass


@dataclasses.dataclass
class Conversation:
    inherited: list[str] = dataclasses.field(default_factory=list)
    received: list[str] = dataclasses.field(default_factory=list)


CARRIED = Property(
    "引き継ぐ追送を取り違えない",
    "process-loopの交代では、前の会話の最後のターンが受け取った追送だけが新しい会話の依頼に載り、受け取らなかった追送は載らずに渡る。前の会話も引き継いだ追送は、前の会話がターンを1つも終えずに止まった時だけ、分けて載る",
    "前任が処置せずに止まった指示を失うか、同じ指示を2回処理する",
)


NEXT_RUNNER = Property(
    "交代は後のランナーが始める",
    "交代は、受け付けた後に始まったランナーが始める",
    "後任が、前のバージョンと前の資格情報で動き続ける",
)


CHILD_RESULTS = Property(
    "子の結果を1回だけ渡す",
    "先に終わった子の結果は、残りの子を待つ間に担当へ渡り、残りの子の結果は終わった後に渡る。担当の裏の待機が先に受け取った子は、再開の本文に挙がらない。渡す前に追送・中断・強制終了が重なっても、渡るか、未受領で残る。2回渡すのは、強制終了がある時と、送達が不明のままターンが進んだ時だけである（後者は、この試験では起きない）",
    "担当が終わった子の結果を受け取らずに止まるか、同じ結果へ2回処置する",
)


@dataclasses.dataclass
class World:
    record: pathlib.Path
    operation: str
    arrives: int
    kill_at: int | None
    executed: Counter[str] = dataclasses.field(default_factory=Counter)
    finished: list[str] = dataclasses.field(default_factory=list)
    boundary: int = 0
    dead: bool = False
    arrived: bool = False
    ended_before_arrival: bool = False
    posted: int | None = None
    unread: list[str] = dataclasses.field(default_factory=list)
    received: int = 0
    unanswered: list[str] = dataclasses.field(default_factory=list)
    hidden: bool = False
    sent: bool = False
    taken_back: bool | None = None
    renewed: bool = False
    accepted_in: str | None = None
    conversations: dict[str, Conversation] = dataclasses.field(default_factory=lambda: defaultdict(Conversation))
    wrong: list[str] = dataclasses.field(default_factory=list)
    overloaded: bool = False
    turns: int = 0
    turns_at_stop: int | None = None
    overlapped: int = 0
    shown: Counter[tuple[int, str]] = dataclasses.field(default_factory=Counter)
    children: Counter[str] = dataclasses.field(default_factory=Counter)
    collected: bool = False
    late_ended: bool = False
    delivered_at_kill: frozenset[str] = frozenset()
    rounds: int = 0
    held_rounds: int = 0

    def alive(self) -> None:
        if self.dead:
            raise Killed

    def cross(self) -> None:
        self.alive()
        if not self.arrived and (self.boundary == self.arrives or self.operation in REPLACING and self.boundary > self.arrives):
            self.arrive()
        elif (
            self.operation in TAKEN_BACK
            and self.posted is not None
            and (self.operation == "send-taken-back" or message_is_taken(self.posted))
        ):
            self.take_back()
        if self.operation in REPLACING and self.posted is not None:
            self.hidden |= waiting_replacement_is_hidden()
        if self.boundary == self.kill_at:
            self.boundary += 1
            self.delivered_at_kill = frozenset(self.children)
            self.dead = True
            raise Killed
        self.boundary += 1

    def take_back(self) -> None:
        assert self.posted is not None
        with writes_uncounted(), agents_db.connect() as connection:
            self.taken_back = agents_db.take_back(connection, self.posted, {"message": "送った側が止めた"})
        self.posted = None

    def arrive(self) -> None:
        if self.operation in RENEWING and not self.sent:
            self.sent = True
            with writes_uncounted(), agents_db.connect() as connection:
                agents_db.post(connection, AGENT, "send", {"prompt": TOKENS[2]})
        if self.operation in RENEWING[1:] and message_waits():
            return
        if self.operation == "renew-ended" and self.renewed and works():
            return
        if self.operation in REPLACING:
            request = TOKENS[3 if self.renewed else 1]
            posted = request_replacement(request, fresh=self.operation in RENEWING)
            with writes_uncounted(), agents_db.connect() as connection:
                agent = agents_db.agent(connection, AGENT)
            assert agent is not None
            if posted is not None:
                self.posted, self.accepted_in = posted, agent["run_id"]
            again = self.operation in TWICE and not self.renewed
            self.renewed |= posted is not None
            self.arrived = posted is not None and not again or agent["state"] == "closed"
            return
        self.arrived = True
        if self.operation in WAITS:
            self.wait(self.operation)
            return
        if self.operation == "receive-children":
            self.collect_early()
            return
        kind, body = {
            "send-held": ("send", {"prompt": TOKENS[1]}),
            "send-held-together": ("send", {"prompt": TOKENS[1]}),
            "send-steered": ("send", {"prompt": TOKENS[1]}),
            "send-steered-lost": ("send", {"prompt": TOKENS[1]}),
            "send-unread": ("send", {"prompt": TOKENS[1]}),
            "send-unread-left": ("send", {"prompt": TOKENS[1]}),
            "send-unclosed": ("send", {"prompt": TOKENS[1]}),
            "send": ("send", {"prompt": TOKENS[1]}),
            "send-overloaded": ("send", {"prompt": TOKENS[1]}),
            "send-children": ("send", {"prompt": TOKENS[1]}),
            "send-children-ended": ("send", {"prompt": TOKENS[1]}),
            "interrupt-children": ("interrupt", {"timeout": 1.0}),
            "interrupt-overloaded": ("interrupt", {"timeout": 1.0}),
            "stop-overloaded": ("interrupt", {"timeout": 1.0, "stop": True}),
            "send-taken-back": ("send", {"prompt": TOKENS[1]}),
            "send-taken-back-late": ("send", {"prompt": TOKENS[1]}),
            "interrupt": ("interrupt", {"timeout": 1.0}),
            "stop": ("interrupt", {"timeout": 1.0, "stop": True}),
            "close": ("close", {}),
        }[self.operation]
        if self.operation == "send-children-ended":
            self.end_late()
        with writes_uncounted(), agents_db.connect() as connection:
            self.posted = agents_db.post(connection, AGENT, kind, body)
            if self.operation == "send-held-together":
                agents_db.post(connection, AGENT, "send", {"prompt": TOKENS[2]})

    def end_late(self) -> None:
        if not self.late_ended:
            self.late_ended = True
            with writes_uncounted():
                end_child(LATE, f"{LATE}の結果")

    def wait(self, operation: str = "wait") -> list[str]:
        def show(rows: list[dict[str, Any]]) -> None:
            if operation == "wait-killed-before-print":
                raise Killed
            self.shown.update((row["turn_seq"], row["agent_message"]) for row in rows if "turn_seq" in row)
            if operation == "wait-killed-after-print":
                raise Killed

        with writes_uncounted(), pytest.MonkeyPatch.context() as patch, contextlib.suppress(Killed):
            patch.setattr(wait_output, "print_rows", show)
            targets = runner_wait.targets("root", "root.json", None)
            runner_wait.collect(targets, lambda _agent, result, _notices: result, lambda _items: None)
            return targets
        return []

    def collect_early(self) -> None:
        with writes_uncounted(), pytest.MonkeyPatch.context() as patch:
            patch.setattr(wait_output, "print_rows", lambda _rows: None)
            if runner_wait.collect([EARLY], lambda _agent, result, _notices: result, lambda _items: None):
                self.collected = True
                self.children[EARLY] += 1
                self.end_late()

    def deliver(self, prompt: str) -> None:
        self.alive()
        if runner._CONTINUE in prompt:
            self.finished.clear()
            if not self.executed[TOKENS[1]]:
                self.ended_before_arrival = False
        asked = prompt.partition(RECEIVED)[0].partition(INHERITED)[0]
        self.executed.update(token for text in (asked, *self.unanswered) for token in TOKENS if token in text)
        self.unanswered.clear()
        self.write("user", prompt)
        self.receive_children(prompt)

    def receive_children(self, prompt: str) -> None:
        received = [child for child in (EARLY, LATE) if f"{child}の結果" in prompt]
        if self.collected and EARLY in prompt:
            self.wrong.append(CHILD_RESULTS.violated("裏の待機が受け取った子を、再開の本文に挙げた"))
        self.children.update(received)
        if EARLY in received and self.children[EARLY] == 1:
            self.end_late()

    def open(self, prompt: str) -> Conversation:
        head, _, inherited = prompt.partition(INHERITED)
        received_body = head.partition(RECEIVED)[2].partition(LAST_REPLY)[0]
        found = Conversation(*([token for token in TOKENS if token in text] for text in (inherited, received_body)))
        with writes_uncounted(), agents_db.connect() as connection:
            agent = agents_db.agent(connection, AGENT)
            assert agent is not None
            previous = self.conversations[agent["conv_id"]] if agent["conv_id"] is not None else Conversation()
            completed = connection.execute(
                "SELECT 1 FROM messages WHERE kind='result' AND json_extract(body, '$.status')='completed'"
                " AND dedup_key LIKE '%:' || ?",
                (agent["conv_id"],),
            ).fetchone()
        kept = [] if completed else [*previous.inherited]
        if found != Conversation(kept, previous.received):
            self.wrong.append(
                CARRIED.violated(
                    f"前の会話の追送の、後任への載せ方が違う 載った分={found} 前の会話={previous}"
                    f" 終えた={completed is not None}"
                )
            )
        if agent["run_id"] == self.accepted_in and self.accepted_in is not None:
            self.wrong.append(NEXT_RUNNER.violated("交代を、頼まれる前から動くランナーが前のバージョンと環境で始めた"))
        return Conversation([*found.inherited, *found.received])

    def write(self, kind: str, text: str) -> None:
        with self.record.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": kind, "message": {"content": text}}, ensure_ascii=False) + "\n")

    def read_unread(self) -> None:
        for prompt in self.unread:
            self.deliver(prompt)
        self.unread.clear()

    def record_unread(self) -> None:
        for prompt in self.unread:
            self.write("user", prompt)
        self.unanswered += self.unread
        self.unread.clear()


RECEIVED = agents_replies.unhandled_section([""], []).strip().splitlines()[0]

LAST_REPLY = next(
    line for line in agents_replies.unhandled_section([""], [], last_reply="応答").splitlines() if line.startswith("### ")
)

INHERITED = agents_replies.unhandled_section([], [""]).strip().splitlines()[0]


def message_waits() -> bool:
    with writes_uncounted(), agents_db.connect() as connection:
        agent = agents_db.agent(connection, AGENT)
        waits = connection.execute("SELECT 1 FROM messages WHERE kind='send' AND response IS NULL").fetchone()
    return agent is not None and agent["state"] != "closed" and waits is not None


def message_is_taken(message_id: int) -> bool:
    with writes_uncounted(), agents_db.connect() as connection:
        row = connection.execute("SELECT taken_by FROM messages WHERE id=?", (message_id,)).fetchone()
    return row["taken_by"] is not None


def works() -> bool:
    with writes_uncounted(), agents_db.connect() as connection:
        agent = agents_db.agent(connection, AGENT)
        return agent is not None and agent["state"] != "closed" and agents_db.has_work(connection, agent)


def launch(prompt: str) -> dict[str, Any]:
    return {
        "mode": "explore",
        "prompt": prompt,
        "model_type": "claude:haiku/low",
        "label": "l",
        "model_override_record": OVERRIDE,
        "reply_awaited": False,
    }


def request_replacement(token: str, *, fresh: bool) -> int | None:
    with writes_uncounted(), agents_db.connect() as connection:
        return agents_replacement.request_replacement(
            connection,
            AGENT,
            launch(token) if fresh else {"instruction": token, "reply_awaited": False},
            owner_root="root",
            owner_writer="root.json",
            launcher="launcher",
            parent_id=None,
            caller=None,
            plugin_root="/plugin",
            fresh=fresh,
        )


def waiting_replacement_is_hidden() -> bool:
    with writes_uncounted(), agents_db.connect() as connection:
        requested = any(request["kind"] == "replace" for request in agents_db.open_requests(connection, AGENT))
        # 前のターンの結果が未回収なら待機の対象に残るため、待機の対象では見分けられない。
        # pyfltr: allow-comment(判断の理由)
        return requested and (
            agents_db.rows()[0]["status"] not in {"starting", "running"} or not agents_db.launched()[0].working
        )


transaction = agents_db.transaction


current: World | None = None


uncounted = threading.local()


"""セッション記録は別のスレッドで照会するため、`current`を外さずスレッドごとに持つ。
pyfltr: allow-comment(判断の理由)
"""


@contextlib.contextmanager
def writes_uncounted() -> Generator[None]:
    saved, uncounted.active = getattr(uncounted, "active", False), True
    try:
        yield
    finally:
        uncounted.active = saved


@contextlib.contextmanager
def counted_transaction(connection: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    world = None if getattr(uncounted, "active", False) else current
    if world is not None:
        world.cross()
    with transaction(connection):
        yield connection
    if world is not None:
        world.cross()


class Engine(FakeBackend):
    def __init__(self, sessions: dict[str, state.SessionState], condition: asyncio.Condition, world: World) -> None:
        super().__init__(sessions, "claude")
        self.condition = condition
        self.world = world

    async def _work(self, session: state.SessionState) -> None:
        if self.world.operation in (*UNREAD, "renew-unread"):
            await self._hold_turn(session)
        if self.world.operation in STEERED:
            await self._steer_turn(session)
        self.world.turns += 1
        begun = self.world.rounds
        while self.world.operation in CHILDREN and self.world.rounds == begun and not self.world.dead:
            # 実際のターンは、ランナーの周回より長く続く。 pyfltr: allow-comment(外部制約)
            await asyncio.sleep(0)
        for _ in range(3):
            await asyncio.sleep(0)
            session.observe_model_output()
            session.touch()
            await self._notify()
        if self.world.operation in OVERLOADED and not self.world.overloaded and session.status == "running":
            self.world.overloaded = True
            session.record_turn_completed()
            session.hold_result(turn_state.OverloadWait({"status": "failed", "agent_message": "", "error": None}, 0.0))
            session.touch()
        elif self.world.operation in CHILDREN and session.awaiting_auto_resume:
            return
        elif self.world.operation in CHILDREN and session.status == "running" and len(self.world.children) < 2:
            _complete(session, message=f"待機中: {EARLY}, {LATE}")
            cli_turn.hold_for_children(session)
            await self._notify()
        elif session.status == "running" and not self.world.dead:
            message = "、".join(sorted(self.world.executed))
            self.world.write("assistant", message)
            _complete(session, message=message)
            self.world.finished.append(message)
            if self.world.operation == "send-unread-left":
                self.world.record_unread()
            await self._notify()

    async def _hold_turn(self, session: state.SessionState) -> None:
        world = self.world
        while not world.unread and not world.dead and send_waits():
            await asyncio.sleep(0)
        for _ in range(30 if world.unread else 0):
            await asyncio.sleep(0)
            session.touch()
        if world.operation != "send-unread-left" and session.status == "running" and not world.dead:
            self._received(session.session_id, "".join(world.unread))
            world.read_unread()

    async def _steer_turn(self, session: state.SessionState) -> None:
        """`_hooks/runner_followups.py`と同じく、モデルを呼ぶ前ごとに、預かった追送を引き取る。 pyfltr: allow-comment(連動先)"""
        for _ in range(6):
            await asyncio.sleep(0)
            session.touch()
            if session.status != "running" or self.world.dead:
                return
            if not send_untaken():
                continue
            with agents_db.connect() as connection:
                agent = agents_db.agent(connection, AGENT)
                assert agent is not None
                given = agents_db.steer(connection, AGENT, agent["run_id"], session.session_id)
            self.world.received += len(given)
            if self.world.operation == "send-steered":
                for row in given:
                    self.world.deliver(unread_sends.marked(row))

    def _received(self, session_id: str, text: str) -> None:
        if TOKENS[2] in text:
            self.world.conversations[session_id].received.append(TOKENS[2])

    async def _notify(self) -> None:
        async with self.condition:
            self.condition.notify_all()

    def _run_turn(self, session: state.SessionState) -> None:
        self.pending.append(asyncio.create_task(self._work(session)))

    @override
    async def start(self, prompt: str, *args: Any, **kwargs: Any) -> state.SessionState:
        self.world.unread.clear()
        opened = self.world.open(prompt) if self.world.operation in RENEWING else Conversation()
        self.world.deliver(prompt)
        session = await super().start(prompt, *args, **kwargs)
        for token, name in ((TOKENS[1], "replaced-session"), (TOKENS[3], "renewed-session")):
            if token in prompt:
                self.sessions.pop(session.session_id, None)
                session.session_id = name
                self.sessions[session.session_id] = session
        self.world.conversations[session.session_id] = opened
        self._run_turn(session)
        return session

    @override
    async def resume(self, session_id: str, prompt: Any, *args: Any, **kwargs: Any) -> state.SessionState:
        async def deliver(value: str) -> None:
            self.world.deliver(value)
            self._received(session_id, value)

        self.world.unread.clear()
        await prompt.deliver(deliver)
        session = await super().resume(session_id, Mock(deliver=AsyncMock()), *args, **kwargs)
        self._run_turn(session)
        return session

    @override
    async def send_message(self, session: state.SessionState, prompt: str) -> dict[str, Any]:
        if self.world.operation not in (*OVERLOADED, *CHILDREN):
            return await self._send(session, prompt)
        for _ in range(3):
            await asyncio.sleep(0)
        async with session.turn_control_lock:
            resume_waits.claim_hold(session)
            overlapped = await self._overlaps_resume(session)
            if session.pending_result is not None:
                resume_waits.finalize_pending_result(session, touch=False)
            for _ in range(3):
                await asyncio.sleep(0)
            return await self._send(session, prompt, ends_at_once=overlapped)

    async def _overlaps_resume(self, session: state.SessionState) -> bool:
        """追送が排他を持つ間に、自動再開が子の結果の本文を作り終えて排他を待つまで進める。
        実際の`turn/start`の応答待ちに当たる。 pyfltr: allow-comment(外部制約)
        """
        if self.world.operation != "send-children-ended" or turn_state.AUTO_RESUME.get() is not None:
            return False
        # 子は全員終わっているため、巡回は再開を始めるか保留を終える。どちらにも進まなければ、巡回の上限が失敗にする。
        # pyfltr: allow-comment(判断の理由)
        while session.auto_resume is None and resume_waits.is_background_completion_wait(session):
            await asyncio.sleep(0.001)
        self.world.overlapped += session.auto_resume is not None
        return session.auto_resume is not None

    async def _send(self, session: state.SessionState, prompt: str, *, ends_at_once: bool = False) -> dict[str, Any]:
        steered = not session.terminal and self.world.operation in (*UNREAD, "renew-unread")
        if steered:
            self.world.alive()
            self.world.unread.append(prompt)
            self.world.received += 1
        else:
            self.world.deliver(prompt)
            self._received(session.session_id, prompt)
        response = await super().send_message(session, prompt)
        if ends_at_once:
            _complete(session, message=f"待機中: {EARLY}, {LATE}")
            cli_turn.hold_for_children(session)
        elif not steered:
            self._run_turn(session)
        return response

    @override
    async def close(self) -> None:
        if not self.world.dead and not self.world.arrived:
            self.world.ended_before_arrival = True
        await super().close()
        if self.world.operation == "send-unclosed":
            raise TimeoutError("停止が期限を過ぎた")

    @override
    async def interrupt(self, session: state.SessionState) -> None:
        self.world.alive()
        await super().interrupt(session)
        session.clear_hold()
        if session.status == "running":
            session.status = "interrupted"
            session.record_turn_completed()
            session.touch()
        await self._notify()


def send_waits() -> bool:
    with writes_uncounted(), agents_db.connect() as connection:
        return any(row["kind"] == "send" and row["response"] is None for row in agents_db.open_requests(connection, AGENT))


def send_untaken() -> bool:
    with writes_uncounted(), agents_db.connect() as connection:
        return any(row["kind"] == "send" and row["taken_by"] is None for row in agents_db.open_requests(connection, AGENT))


def create() -> None:
    with writes_uncounted(), agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=AGENT,
            owner_root="root",
            owner_writer="root.json",
            launcher="launcher",
            parent_id=None,
            cwd=str(pathlib.Path.cwd()),
            caller={"environment": dict(os.environ), "cwd": str(pathlib.Path.cwd()), "parent_settings": None},
            plugin_root="/plugin",
            launch=launch(TOKENS[0]),
            row={
                "session_id": AGENT,
                "turn_seq": 1,
                "status": "starting",
                "engine": "claude",
                "model": None,
                "effort": None,
                "model_type": "claude:haiku/low",
                "label": "l",
            },
        )


def create_children() -> None:
    with writes_uncounted():
        for child in (EARLY, LATE):
            add_child(child, AGENT, status="running", label="子")
        end_child(EARLY, f"{EARLY}の結果", ended_at="2026-12-01T00:00:00+09:00")


def rows(connection: sqlite3.Connection, query: str) -> list[sqlite3.Row]:
    return connection.execute(query).fetchall()


def record_path() -> pathlib.Path:
    assert current is not None
    return current.record


def is_start(message_id: int) -> bool:
    with agents_db.connect() as connection:
        return agents_db.message(connection, message_id)["kind"] == "start"


def clear() -> None:
    with agents_db.connect() as connection:
        connection.execute("DELETE FROM messages")
        connection.execute("DELETE FROM conversations")
        connection.execute("DELETE FROM agents")
