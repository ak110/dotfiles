"""前提は`.claude/skills/runner-agent-interleavings/SKILL.md`にある。 pyfltr: allow-comment(連動先)"""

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
    claude,
    conversation_inputs,
    manager_resume,
    resume_waits,
    runner,
    runner_manager,
    runner_requests,
    runner_wait,
    session_handoff,
    state,
    steward,
    turn_state,
    wait_output,
)
from agent_toolkit._common import (
    agents_db,
    agents_db_reads,
    agents_replacement,
    agents_replies,
    session_record_paths,
    session_registry,
)
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _complete
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property

_MODE = os.environ.get("AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS", "")
_EXHAUSTIVE = _MODE == "all"
_AGENT = "a2-model"
_MAX_RUNS = 16
_UNREAD = ("send-unread", "send-unread-left", "send-unclosed")
_TAKEN_BACK = ("send-taken-back", "send-taken-back-late")
_OVERLOADED = ("send-overloaded", "interrupt-overloaded", "stop-overloaded")
_WAITS = ("wait", "wait-killed-before-print", "wait-killed-after-print")
_STOPS = ("interrupt", "stop", "close", "interrupt-overloaded", "stop-overloaded")
_TOKENS = ("依頼その1", "依頼その2", "依頼その3", "依頼その4")
_TWICE = ("renew-twice", "renew-ended")
_RENEWING = ("renew", "renew-received", "renew-unread", *_TWICE)
_REPLACING = ("replace", *_RENEWING)
_OVERRIDE = "モデル設定の上書き: 工程=explore; 指定値=claude:haiku/low; 区分=user_instruction。"


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    del metafunc
    if _MODE not in ("all", "short"):
        pytest.skip(
            "全ての重なりを実行する重い検査のため通常の試験から外す。"
            "実行方法は.claude/skills/runner-agent-interleavings/SKILL.md"
        )


class _Killed(BaseException):
    pass


@dataclasses.dataclass
class _Conversation:
    inherited: list[str] = dataclasses.field(default_factory=list)
    received: list[str] = dataclasses.field(default_factory=list)


_CARRIED = Property(
    "引き継ぐ追送を取り違えない",
    "process-loopの交代では、前の会話の最後のターンが受け取った追送だけが新しい会話の依頼に載り、受け取らなかった追送は載らずに渡る。前の会話も引き継いだ追送は、前の会話がターンを1つも終えずに止まった時だけ、分けて載る",
    "前任が処置せずに止まった指示を失うか、同じ指示を2回処理する",
)
_NEXT_RUNNER = Property(
    "交代は後のランナーが始める",
    "交代は、受け付けた後に始まったランナーが始める",
    "後任が、前のバージョンと前の資格情報で動き続ける",
)


@dataclasses.dataclass
class _World:
    record: pathlib.Path
    operation: str
    arrives: int
    kill_at: int | None
    executed: Counter[str] = dataclasses.field(default_factory=Counter)
    finished: list[str] = dataclasses.field(default_factory=list)
    boundary: int = 0
    dead: bool = False
    arrived: bool = False
    posted: int | None = None
    unread: list[str] = dataclasses.field(default_factory=list)
    received: int = 0
    unanswered: list[str] = dataclasses.field(default_factory=list)
    hidden: bool = False
    sent: bool = False
    waited: int = 0
    taken_back: bool | None = None
    renewed: bool = False
    accepted_in: str | None = None
    conversations: dict[str, _Conversation] = dataclasses.field(default_factory=lambda: defaultdict(_Conversation))
    wrong: list[str] = dataclasses.field(default_factory=list)
    overloaded: bool = False
    turns: int = 0
    turns_at_stop: int | None = None
    overlapped: int = 0
    shown: Counter[tuple[int, str]] = dataclasses.field(default_factory=Counter)

    def alive(self) -> None:
        if self.dead:
            raise _Killed

    def cross(self) -> None:
        self.alive()
        if not self.arrived and (
            self.boundary == self.arrives or self.operation in _REPLACING and self.boundary > self.arrives
        ):
            self.arrive()
        elif self.operation in _TAKEN_BACK and self.posted is not None:
            self.waited += 1
            if self.waited > _TAKEN_BACK.index(self.operation):
                self.take_back()
        if self.operation in _REPLACING and self.posted is not None:
            self.hidden |= _waiting_replacement_is_hidden()
        if self.boundary == self.kill_at:
            self.boundary += 1
            self.dead = True
            raise _Killed
        self.boundary += 1

    def take_back(self) -> None:
        assert self.posted is not None
        with _writes_uncounted(), agents_db.connect() as connection:
            self.taken_back = agents_db.take_back(connection, self.posted, {"message": "送った側が止めた"})
        self.posted = None

    def arrive(self) -> None:
        if self.operation in _RENEWING and not self.sent:
            self.sent = True
            with _writes_uncounted(), agents_db.connect() as connection:
                agents_db.post(connection, _AGENT, "send", {"prompt": _TOKENS[2]})
        if self.operation in _RENEWING[1:] and _message_waits():
            return
        if self.operation == "renew-ended" and self.renewed and _works():
            return
        if self.operation in _REPLACING:
            request = _TOKENS[3 if self.renewed else 1]
            posted = _request_replacement(request, fresh=self.operation in _RENEWING)
            with _writes_uncounted(), agents_db.connect() as connection:
                agent = agents_db.agent(connection, _AGENT)
            assert agent is not None
            if posted is not None:
                self.posted, self.accepted_in = posted, agent["run_id"]
            again = self.operation in _TWICE and not self.renewed
            self.renewed |= posted is not None
            self.arrived = posted is not None and not again or agent["state"] == "closed"
            return
        self.arrived = True
        if self.operation in _WAITS:
            self.wait(self.operation)
            return
        kind, body = {
            "send-held": ("send", {"prompt": _TOKENS[1]}),
            "send-unread": ("send", {"prompt": _TOKENS[1]}),
            "send-unread-left": ("send", {"prompt": _TOKENS[1]}),
            "send-unclosed": ("send", {"prompt": _TOKENS[1]}),
            "send": ("send", {"prompt": _TOKENS[1]}),
            "send-overloaded": ("send", {"prompt": _TOKENS[1]}),
            "interrupt-overloaded": ("interrupt", {"timeout": 1.0}),
            "stop-overloaded": ("interrupt", {"timeout": 1.0, "stop": True}),
            "send-taken-back": ("send", {"prompt": _TOKENS[1]}),
            "send-taken-back-late": ("send", {"prompt": _TOKENS[1]}),
            "interrupt": ("interrupt", {"timeout": 1.0}),
            "stop": ("interrupt", {"timeout": 1.0, "stop": True}),
            "close": ("close", {}),
        }[self.operation]
        with _writes_uncounted(), agents_db.connect() as connection:
            self.posted = agents_db.post(connection, _AGENT, kind, body)

    def wait(self, operation: str = "wait") -> list[str]:
        def show(rows: list[dict[str, Any]]) -> None:
            if operation == "wait-killed-before-print":
                raise _Killed
            self.shown.update((row["turn_seq"], row["agent_message"]) for row in rows if "turn_seq" in row)
            if operation == "wait-killed-after-print":
                raise _Killed

        with _writes_uncounted(), pytest.MonkeyPatch.context() as patch, contextlib.suppress(_Killed):
            patch.setattr(wait_output, "print_rows", show)
            targets = runner_wait.targets("root", "root.json", None)
            runner_wait.collect(targets, lambda _agent, result, _notices: result, lambda _items: None)
            return targets
        return []

    def deliver(self, prompt: str) -> None:
        self.alive()
        if runner._CONTINUE in prompt:
            self.finished.clear()
        asked = prompt.partition(_RECEIVED)[0].partition(_INHERITED)[0]
        self.executed.update(token for text in (asked, *self.unanswered) for token in _TOKENS if token in text)
        self.unanswered.clear()
        self.write("user", prompt)

    def open(self, prompt: str) -> _Conversation:
        head, _, inherited = prompt.partition(_INHERITED)
        found = _Conversation(
            *([token for token in _TOKENS if token in text] for text in (inherited, head.partition(_RECEIVED)[2]))
        )
        with _writes_uncounted(), agents_db.connect() as connection:
            agent = agents_db.agent(connection, _AGENT)
            assert agent is not None
            previous = self.conversations[agent["conv_id"]] if agent["conv_id"] is not None else _Conversation()
            completed = connection.execute(
                "SELECT 1 FROM messages WHERE kind='result' AND json_extract(body, '$.status')='completed'"
                " AND dedup_key LIKE '%:' || ?",
                (agent["conv_id"],),
            ).fetchone()
        kept = [] if completed else [*previous.inherited]
        if found != _Conversation(kept, previous.received):
            self.wrong.append(
                _CARRIED.violated(
                    f"前の会話の追送の、後任への載せ方が違う 載った分={found} 前の会話={previous}"
                    f" 終えた={completed is not None}"
                )
            )
        if agent["run_id"] == self.accepted_in and self.accepted_in is not None:
            self.wrong.append(_NEXT_RUNNER.violated("交代を、頼まれる前から動くランナーが前のバージョンと環境で始めた"))
        return _Conversation([*found.inherited, *found.received])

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


_RECEIVED = agents_replies.unhandled_section([""], []).strip().splitlines()[0]
_INHERITED = agents_replies.unhandled_section([], [""]).strip().splitlines()[0]


def _message_waits() -> bool:
    with _writes_uncounted(), agents_db.connect() as connection:
        agent = agents_db.agent(connection, _AGENT)
        waits = connection.execute("SELECT 1 FROM messages WHERE kind='send' AND response IS NULL").fetchone()
    return agent is not None and agent["state"] != "closed" and waits is not None


def _works() -> bool:
    with _writes_uncounted(), agents_db.connect() as connection:
        agent = agents_db.agent(connection, _AGENT)
        return agent is not None and agent["state"] != "closed" and agents_db.has_work(connection, agent)


def _launch(prompt: str) -> dict[str, Any]:
    return {
        "mode": "explore",
        "prompt": prompt,
        "model_type": "claude:haiku/low",
        "label": "l",
        "model_override_record": _OVERRIDE,
        "reply_awaited": False,
    }


def _request_replacement(token: str, *, fresh: bool) -> int | None:
    with _writes_uncounted(), agents_db.connect() as connection:
        return agents_replacement.request_replacement(
            connection,
            _AGENT,
            _launch(token) if fresh else {"instruction": token, "reply_awaited": False},
            owner_root="root",
            owner_writer="root.json",
            launcher="launcher",
            parent_id=None,
            caller=None,
            plugin_root="/plugin",
            fresh=fresh,
        )


def _waiting_replacement_is_hidden() -> bool:
    with _writes_uncounted(), agents_db.connect() as connection:
        requested = any(request["kind"] == "replace" for request in agents_db.open_requests(connection, _AGENT))
        # 前のターンの結果が未回収なら待機の対象に残るため、待機の対象では見分けられない。
        # pyfltr: allow-comment(判断の理由)
        return requested and (
            agents_db.rows()[0]["status"] not in {"starting", "running"} or not agents_db.launched()[0].working
        )


_transaction = agents_db.transaction
_world: _World | None = None
_uncounted = threading.local()
"""セッション記録は別のスレッドで照会するため、`_world`を外さずスレッドごとに持つ。
pyfltr: allow-comment(判断の理由)
"""


@contextlib.contextmanager
def _writes_uncounted() -> Generator[None]:
    saved, _uncounted.active = getattr(_uncounted, "active", False), True
    try:
        yield
    finally:
        _uncounted.active = saved


@contextlib.contextmanager
def _counted_transaction(connection: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    world = None if getattr(_uncounted, "active", False) else _world
    if world is not None:
        world.cross()
    with _transaction(connection):
        yield connection
    if world is not None:
        world.cross()


class _Engine(FakeBackend):
    def __init__(self, sessions: dict[str, state.SessionState], condition: asyncio.Condition, world: _World) -> None:
        super().__init__(sessions, "claude")
        self.condition = condition
        self.world = world

    async def _work(self, session: state.SessionState) -> None:
        if self.world.operation in (*_UNREAD, "renew-unread"):
            await self._hold_turn(session)
        self.world.turns += 1
        for _ in range(3):
            await asyncio.sleep(0)
            session.observe_model_output()
            session.touch()
            await self._notify()
        if self.world.operation in _OVERLOADED and not self.world.overloaded and session.status == "running":
            self.world.overloaded = True
            session.record_turn_completed()
            session.hold_result(turn_state.OverloadWait({"status": "failed", "agent_message": "", "error": None}, 0.0))
            session.touch()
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
        while not world.unread and not world.dead and _send_waits():
            await asyncio.sleep(0)
        for _ in range(30 if world.unread else 0):
            await asyncio.sleep(0)
            session.touch()
        if world.operation != "send-unread-left" and session.status == "running" and not world.dead:
            self._received(session.session_id, "".join(world.unread))
            world.read_unread()

    def _received(self, session_id: str, text: str) -> None:
        if _TOKENS[2] in text:
            self.world.conversations[session_id].received.append(_TOKENS[2])

    async def _notify(self) -> None:
        async with self.condition:
            self.condition.notify_all()

    def _run_turn(self, session: state.SessionState) -> None:
        self.pending.append(asyncio.create_task(self._work(session)))

    @override
    async def start(self, prompt: str, *args: Any, **kwargs: Any) -> state.SessionState:
        self.world.unread.clear()
        opened = self.world.open(prompt) if self.world.operation in _RENEWING else _Conversation()
        self.world.deliver(prompt)
        session = await super().start(prompt, *args, **kwargs)
        for token, name in ((_TOKENS[1], "replaced-session"), (_TOKENS[3], "renewed-session")):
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
        if self.world.operation not in _OVERLOADED:
            return await self._send(session, prompt)
        for _ in range(3):
            await asyncio.sleep(0)
        async with session.turn_control_lock:
            resume_waits.require_unchanged_hold(session)
            if session.pending_result is not None:
                resume_waits.finalize_pending_result(session, touch=False)
            for _ in range(3):
                await asyncio.sleep(0)
            return await self._send(session, prompt)

    async def _send(self, session: state.SessionState, prompt: str) -> dict[str, Any]:
        steered = not session.terminal and self.world.operation in (*_UNREAD, "renew-unread")
        if steered:
            self.world.alive()
            self.world.unread.append(prompt)
            self.world.received += 1
        else:
            self.world.deliver(prompt)
            self._received(session.session_id, prompt)
        response = await super().send_message(session, prompt)
        if not steered:
            self._run_turn(session)
        return response

    @override
    async def close(self) -> None:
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


def _send_waits() -> bool:
    with _writes_uncounted(), agents_db.connect() as connection:
        return any(row["kind"] == "send" and row["response"] is None for row in agents_db.open_requests(connection, _AGENT))


def _create() -> None:
    with _writes_uncounted(), agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=_AGENT,
            owner_root="root",
            owner_writer="root.json",
            launcher="launcher",
            parent_id=None,
            cwd=str(pathlib.Path.cwd()),
            caller={"environment": dict(os.environ), "cwd": str(pathlib.Path.cwd()), "parent_settings": None},
            plugin_root="/plugin",
            launch=_launch(_TOKENS[0]),
            row={
                "session_id": _AGENT,
                "turn_seq": 1,
                "status": "starting",
                "engine": "claude",
                "model": None,
                "effort": None,
                "model_type": "claude:haiku/low",
                "label": "l",
            },
        )


def _rows(connection: sqlite3.Connection, query: str) -> list[sqlite3.Row]:
    return connection.execute(query).fetchall()


_FINISHES = Property(
    "起動し直せば仕事がなくなる",
    "ランナーを起動し直せば必ず仕事がなくなり、破棄した担当は残らない",
    "担当が止まったまま残るか、止めたはずの担当が動き出す",
)
_NO_CRASH = Property(
    "ランナーが例外で終わらない",
    "ランナーが例外で終わらない",
    "担当が失敗として終わる",
)


_STAYS_STOPPED = Property(
    "止めた担当が動かない",
    "中断が終わった後に、自動再開のターンが始まらない",
    "止めたと答えた担当が、利用枠を使い作業ツリーを変える",
)


def _run(world: _World) -> list[str]:
    global _world  # noqa: PLW0603 -- 差し替えた`transaction`が今の実行を見る
    _create()
    _world = world
    try:
        for _ in range(_MAX_RUNS):
            with _writes_uncounted(), agents_db.connect() as connection:
                if not agents_db.runnable(connection, float("inf")):
                    if not world.arrived and world.operation != "none":
                        world.arrive()
                        continue
                    break
            world.dead = False
            world.unread.clear()
            world.turns_at_stop = None
            with contextlib.suppress(_Killed):
                if runner.run(_AGENT) != 0:
                    return [_NO_CRASH.violated("ランナーが例外で終わった")]
            if world.turns_at_stop not in (None, world.turns):
                return [_STAYS_STOPPED.violated("中断に答えた後に次のターンが始まった")]
        else:
            return [_FINISHES.violated("ランナーを起動し直しても仕事がなくならない")]
    finally:
        _world = None
    world.wait()
    return _violations(world)


_ONCE = Property(
    "同じ依頼を2回実行しない",
    "同じ依頼を2回実行しない",
    "コマンドや書き込みが2回行われる",
)
_ANSWERED = Property(
    "依頼に必ず返答する",
    "どの依頼にも返答があり、受け付けたと返した依頼は実行されている。応答を待たずに受け付けた起動と交代の失敗は、頼んだ側の待機へ1回だけ知らせる（止める依頼がある実行では、知らせないことがある）",
    "送った側が待ち続けるか、行われていない作業を済んだと扱う",
)
_RESULT_ONCE = Property(
    "結果が1つだけ届く",
    "実行した依頼の結果は、会話とターンごとに1つだけ届く（止める依頼がある実行と、起動か交代が失敗を返した実行を除く）",
    "成果が届かないか、同じ結果へ2回処置する",
)
_WAIT = Property(
    "待機が結果と担当を見失わない",
    "待機は結果を失わず、2回出すのは出力の直後に止まった時だけとする。終わった担当は待機の対象に残らず、始まる前の交代を持つ担当は、実行中とみなされて一覧に残る",
    "結果が届かないか、`atk agents wait`が終わらない。受け付けた交代を失敗と読んで取り消す",
)


def _violations(world: _World) -> list[str]:
    found = []
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, _AGENT)
        assert agent is not None
        messages = _rows(connection, "SELECT * FROM messages ORDER BY id")
    results = [json.loads(row["body"]) for row in messages if row["kind"] == "result"]
    if doubled := [token for token, count in world.executed.items() if count > 1]:
        found.append(_ONCE.violated(f"同じ依頼を2回実行した {doubled}"))
    if pending := [row["kind"] for row in messages if row["kind"] in agents_db.REQUESTS and row["consumed_at"] is None]:
        found.append(_ANSWERED.violated(f"返答のない依頼が残った {pending}"))
    for row in messages:
        if row["kind"] not in {"start", "replace", "send"} or row["response"] is None:
            continue
        body = json.loads(row["body"])
        options = body["options"] if row["kind"] == "replace" else body
        token = options.get("prompt") or options["instruction"]
        if "message" not in (json.loads(row["response"]).get("error") or {}) and world.executed[token] != 1:
            found.append(_ANSWERED.violated(f"受け付けた依頼を実行していない {token}"))
    if world.taken_back and world.executed[_TOKENS[1]]:
        found.append(_ANSWERED.violated("取りやめたと返した追送を実行した"))
    found += world.wrong
    if world.hidden:
        found.append(_WAIT.violated("始まる前の交代を持つ担当が、終わった担当に見えた"))
    failed = sum(
        row["kind"] in agents_db.OPENINGS and row["response"] is not None and "error" in json.loads(row["response"])
        for row in messages
    )
    told = sum(row["kind"] == "notice" for row in messages)
    if told > failed or told < failed and world.operation not in _STOPS:
        found.append(_ANSWERED.violated(f"頼んだ側へ知らせた件数が{told}件で、失敗した起動と交代の{failed}件と違う"))
    if remaining := world.wait():
        found.append(_WAIT.violated(f"終わった担当が待機の対象に残った {remaining}"))
    same = Counter((result["turn_seq"], result["agent_message"]) for result in results)
    for result in results:
        times = world.shown[result["turn_seq"], result["agent_message"]]
        limit = same[result["turn_seq"], result["agent_message"]]
        if times == 0 or times > (2 if world.operation == "wait-killed-after-print" else limit):
            found.append(_WAIT.violated(f"待機が結果を{times}回出力した（ターン {result['turn_seq']}）"))
    ended = [
        (result["turn_seq"], world.operation in _REPLACING and result["agent_message"])
        for result in results
        if world.operation not in _TWICE or result["agent_message"]
    ]
    if len(ended) != len(set(ended)):
        found.append(_RESULT_ONCE.violated("同じターンの結果が2つある"))
    stopped = world.posted is not None and world.operation in _STOPS
    refused_start = any(
        row["kind"] in agents_db.OPENINGS and row["response"] is not None and "error" in json.loads(row["response"])
        for row in messages
    )
    if world.executed and not stopped and not refused_start:
        shown = results[-1]["agent_message"] if results else ""
        if missing := [token for token in world.executed if token not in shown]:
            found.append(_RESULT_ONCE.violated(f"実行した依頼の結果が届かない {missing}"))
        replaced = world.operation in _RENEWING and any(result["status"] == "interrupted" for result in results)
        lost = Counter(world.finished) - Counter(result["agent_message"] for result in results)
        # 受け取った追送を渡す前に止まると、直前に終わったターンの結果は、追送のターンの結果だけに含まれる。
        # pyfltr: allow-comment(判断の理由)
        if lost and not replaced and not (world.operation == "send-overloaded" and world.kill_at is not None):
            found.append(_RESULT_ONCE.violated(f"次のターンの前に終わったターンの結果が届かない {sorted(lost)}"))
    if agent["state"] not in {"done", "closed"}:
        found.append(_FINISHES.violated(f"ランナーなしで{agent['state']}のまま残った"))
    if world.operation in {"stop", "stop-overloaded", "close"} and world.posted is not None and agent["state"] != "closed":
        found.append(_FINISHES.violated("破棄した担当が残った"))
    return found


@pytest.fixture(name="simulated")
def _simulated(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, agents_server_isolation: None) -> None:
    del agents_server_isolation
    monkeypatch.setattr(runner, "_retry_at", lambda _: 0.0)
    monkeypatch.setattr(runner, "POLL_SECONDS", 0)
    monkeypatch.setattr(runner_requests, "SAVE_SECONDS", 0)
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(steward, "spawn", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agents_db, "transaction", _counted_transaction)

    def backend(self: runner_manager.RunnerManager, engine: str) -> Any:
        assert _world is not None
        return self._backends.setdefault(engine, _Engine(self.sessions, self._condition, _world))  # ty: ignore[no-matching-overload]

    interrupt = runner.Runner._interrupt

    async def observed_interrupt(self: runner.Runner, *args: Any, **kwargs: Any) -> None:
        assert _world is not None
        resuming = self.session is not None and self.session.auto_resume is not None
        _world.overlapped += resuming
        await interrupt(self, *args, **kwargs)
        _world.turns_at_stop = _world.turns

    monkeypatch.setattr(runner.Runner, "_interrupt", observed_interrupt)
    monkeypatch.setattr(runner_manager.RunnerManager, "_backend", backend)
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "引き継ぎ")
    monkeypatch.setattr(session_record_paths, "find_claude_records", lambda _conversation, **_options: (_record_path(),))
    MUTANTS.apply(request)


def _record_path() -> pathlib.Path:
    assert _world is not None
    return _world.record


def _all_accepted_sends(connection: sqlite3.Connection, agent_id: str) -> dict[str, list[int]]:
    rows = connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND kind='send' AND consumed_at IS NOT NULL", (agent_id,)
    ).fetchall()
    return {"received": [row["id"] for row in rows if agents_replies.sent_mark(row) == "accepted"], "inherited": []}


def _serve_late(original: Any) -> Any:

    async def give_way(self: runner.Runner, message_id: int) -> None:
        await (original(self, message_id) if self.session is not None else self._replace(message_id))

    return give_way


def _is_start(message_id: int) -> bool:
    with agents_db.connect() as connection:
        return agents_db.message(connection, message_id)["kind"] == "start"


def _consume_first(original: Any) -> Any:
    def collect(agent_ids: list[str], *arguments: Any) -> int | None:
        output = wait_output.print_rows

        def consume_and_print(rows: list[dict[str, Any]]) -> None:
            with agents_db.connect() as connection:
                agents_db.consume(connection, [report["id"] for report in agents_db.pending_reports(connection, agent_ids)])
            output(rows)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(wait_output, "print_rows", consume_and_print)
            return original(agent_ids, *arguments)

    return collect


def _nothing(_real: Any) -> Any:
    return lambda *_arguments: None


def _only_open_states(_real: Any) -> Any:
    return lambda _connection, selected: selected["state"] in agents_db.OPEN_STATES


def _phase_by_state_only(_real: Any) -> Any:
    return lambda state, _unread: (
        session_registry.Phase.RUNNING if state in agents_db.OPEN_STATES else session_registry.Phase.ENDED
    )


def _refuse_untaken(_real: Any) -> Any:
    refusal = {"error": {"message": "担当が止まった"}}
    return lambda connection, message_id: agents_db.answer(connection, message_id, refusal)


def _take_always(_real: Any) -> Any:
    def take(connection: sqlite3.Connection, message_id: int, run_id: str) -> bool:
        with agents_db.transaction(connection):
            connection.execute("UPDATE messages SET taken_by=? WHERE id=?", (run_id, message_id))
        return True

    return take


def _release_hold_first(_real: Any) -> Any:
    async def resume(_manager: Any, session: state.SessionState, send: Any) -> Any:
        resume_waits.finalize_pending_result(session, touch=False)
        return await send()

    return resume


MUTANTS = Mutants(
    "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
    (
        Mutant(
            "resend-taken",
            "会話の記録を見ずに、送った後の追送を送り直す。",
            _ONCE,
            (
                Swap(
                    conversation_inputs,
                    "recorded",
                    lambda real: (
                        lambda engine, conversation, message: _is_start(message) and real(engine, conversation, message)
                    ),
                ),
            ),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send]",),
            detail="同じ依頼を2回実行した",
        ),
        Mutant(
            "drop-late-send",
            "終わった担当に残る依頼を、仕事とみなさない。",
            _FINISHES,
            (Swap(agents_db, "has_work", _only_open_states),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send]",),
            detail="ランナーを起動し直しても仕事がなくならない",
        ),
        Mutant(
            "leave-open-on-close",
            "破棄の時に、残りの依頼へ断りを返さない。",
            _ANSWERED,
            (Swap(agents_db, "_refuse_open_requests", _nothing),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[close]",),
            detail="返答のない依頼が残った",
        ),
        Mutant(
            "consume-before-print",
            "待機が、出力の前に受け取りの印を付ける。",
            _WAIT,
            (Swap(runner_wait, "collect", _consume_first),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[wait-killed-before-print]",),
            detail="待機が結果を0回出力した",
        ),
        Mutant(
            "drop-previous-result",
            "次のターンを始める前に、終わったターンの結果を残さない。",
            _RESULT_ONCE,
            (
                Swap(runner.Runner, "_settle", _nothing),
                Swap(agents_db, "add_result", _nothing),
            ),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-held]",),
            detail="次のターンの前に終わったターンの結果が届かない",
        ),
        Mutant(
            "forget-conversation",
            "交代で替わった会話の一覧を残さない。",
            _RESULT_ONCE,
            (Swap(agents_db, "_remember_conversation", _nothing),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[replace]",),
            detail="実行した依頼の結果が届かない",
        ),
        Mutant(
            "settle-steered",
            "実行中のターンへ足した追送を、読まれたと確かめる前に済みにする。",
            _ANSWERED,
            (Swap(agents_db, "acknowledge", lambda _real: agents_db.answer),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-unread]",),
            detail="受け付けた依頼を実行していない",
        ),
        Mutant(
            "hide-waiting-replacement",
            "始まる前の交代を持つ担当を、実行中とみなさない。",
            _WAIT,
            (Swap(agents_db_reads, "_phase", _phase_by_state_only),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[replace]",),
            detail="始まる前の交代を持つ担当が、終わった担当に見えた",
        ),
        Mutant(
            "silent-failed-opening",
            "応答を待たずに受け付けた起動と交代の失敗を知らせない。",
            _ANSWERED,
            (Swap(agents_db, "_report_failed_opening", _nothing),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[none]",),
            detail="頼んだ側へ知らせた件数が0件",
        ),
        Mutant(
            "drop-last-turn",
            "前の会話の最後のターンの追送を、新しい会話の依頼に載せない。",
            _CARRIED,
            (Swap(agents_replacement, "carried", lambda _real: lambda *_arguments: {"received": [], "inherited": []}),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[renew-received]",),
            detail="前の会話の追送の、後任への載せ方が違う",
        ),
        Mutant(
            "carry-earlier-generations",
            "会話の替わり目を見ずに、担当が受け取った全ての追送を載せる。",
            _CARRIED,
            (Swap(agents_replacement, "carried", lambda _real: _all_accepted_sends),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[renew-ended]",),
            detail="前の会話の追送の、後任への載せ方が違う",
        ),
        Mutant(
            "refuse-unread-on-replacement",
            "交代で止めたターンが読まなかった追送を、新しい会話へ渡さずに断る。",
            _ANSWERED,
            (Swap(agents_db, "untake", _refuse_untaken),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[renew-unread]",),
        ),
        Mutant(
            "fail-on-close",
            "エンジンの停止が失敗したら、残りを止められるかを見ずに例外で終わる。",
            _NO_CRASH,
            (Swap(runner.Runner, "_stop_engine", lambda _real: lambda self: self.manager.close()),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-unclosed]",),
            detail="ランナーが例外で終わった",
        ),
        Mutant(
            "take-taken-back",
            "取りやめた追送を、読んだ時の一覧のまま受け取る。",
            _ANSWERED,
            (Swap(agents_db, "take", _take_always),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-taken-back]",),
            detail="取りやめたと返した追送を実行した",
        ),
        Mutant(
            "release-hold-early",
            "自動再開が、排他を取る前に保留を外し、始めている途中の印も置かない。",
            _STAYS_STOPPED,
            (Swap(manager_resume.ManagerResume, "_auto_resume", _release_hold_first),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[interrupt-overloaded]",),
        ),
        Mutant(
            "serve-late-replacement",
            "後から届いた交代を、次のランナーに任せずに始める。",
            _NEXT_RUNNER,
            (Swap(runner.Runner, "_give_way", _serve_late),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[renew]",),
        ),
    ),
    {"AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS": "short"},
)


def _clear() -> None:
    with agents_db.connect() as connection:
        connection.execute("DELETE FROM messages")
        connection.execute("DELETE FROM conversations")
        connection.execute("DELETE FROM agents")


@pytest.mark.usefixtures("simulated")
@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(name, marks=HEAVY_SCENARIO_MARKS)
        for name in (
            "none",
            "send",
            *_TAKEN_BACK,
            "send-held",
            *_UNREAD,
            *_REPLACING,
            "interrupt",
            "stop",
            "close",
            *_OVERLOADED,
            *_WAITS,
        )
    ],
)
def test_every_kill_and_arrival_keeps_requests_and_results(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    if operation == "send-held":
        monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)

    def explore(arrives: int, kill_at: int | None) -> int:
        world = _World(tmp_path / "record.jsonl", operation, arrives, kill_at)
        world.record.unlink(missing_ok=True)
        world.record.touch()
        _clear()
        violations = _run(world)
        if operation in _REPLACING and kill_at is None:
            assert world.executed[_TOKENS[1]] == 1, "交代した会話が始まっていない"
        received[0] += world.received
        overlapped[0] += world.overlapped
        taken_back.add(world.taken_back)
        assert not violations, f"{operation} 届く位置={arrives} 止める位置={kill_at}: {'; '.join(violations)}"
        return world.boundary

    received = [0]
    overlapped = [0]
    taken_back: set[bool | None] = set()
    step = 1 if _EXHAUSTIVE else 5
    total = explore(10_000, None)
    explored = 0
    if operation == "renew" and not _EXHAUSTIVE:
        # 引き受けた直後は、間隔を空けるための書き込みがあると2か所後ろにずれる。
        # pyfltr: allow-comment(判断の理由)
        for kill_at in range(total):
            explore(kill_at + 2, kill_at)
            explore(kill_at + 4, kill_at)
            explored += 2
    arrives_step = step if operation not in _RENEWING[1:] else 5 if _EXHAUSTIVE else 20
    if operation in (*_TAKEN_BACK, *_OVERLOADED):
        # 受け取りの前後は1か所ずつなので、間引くと外れる。 pyfltr: allow-comment(判断の理由)
        arrives_step = 1
    for arrives in range(0, total + 1, arrives_step) if operation != "none" else (10_000,):
        crossed = explore(arrives, None)
        for kill_at in range(0, crossed, 1 if operation == "none" else step):
            explore(arrives, kill_at)
            explored += 1
    print(f"{operation}: 書き込みの前後{total}か所、組{explored}件")
    assert explored > 10
    assert operation not in _TAKEN_BACK or (operation == "send-taken-back") in taken_back, "狙った時点で取りやめていない"
    assert operation not in _OVERLOADED[1:] or overlapped[0] > 0, "中断が自動再開の途中に届いていない"
    assert operation not in _UNREAD or received[0] > 10, "追送が実行中のターンへ届いていない"
