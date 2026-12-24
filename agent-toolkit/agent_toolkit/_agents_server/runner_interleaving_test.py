"""担当1人のrunnerを、DBの各書き込みの前後で止め、依頼が届く時点と組み合わせて全部確かめる。

実際の`runner`と`agents_db`を、記録の残る模擬エンジンで動かす。前提・性質は`.claude/skills/runner-agent-interleavings/SKILL.md`にある。
pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import pathlib
import sqlite3
from collections import Counter
from collections.abc import Generator
from typing import Any, override
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    claude,
    conversation_inputs,
    runner,
    runner_wait,
    session_handoff,
    state,
    steward,
    wait_output,
)
from agent_toolkit._common import agents_db, agents_replacement, agents_replies, session_record_paths
from agent_toolkit._testing import interleaving_mutants
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _complete
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS

_EXHAUSTIVE = os.environ.get("AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS", "") == "all"
_MUTANT = interleaving_mutants.selected(
    "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
    (
        "resend-taken",
        "drop-late-send",
        "leave-open-on-close",
        "consume-before-print",
        "drop-previous-result",
        "forget-conversation",
        "hide-waiting-replacement",
        "silent-failed-opening",
        "drop-last-turn",
    ),
)
_AGENT = "a2-model"
_MAX_RUNS = 8
_WAITS = ("wait", "wait-killed-before-print", "wait-killed-after-print")
_TOKENS = ("依頼その1", "依頼その2", "依頼その3")
_RENEWING = ("renew", "renew-received")
_REPLACING = ("replace", *_RENEWING)
_OVERRIDE = "モデル設定の上書き: 工程=explore; 指定値=claude:haiku/low; 区分=user_instruction。"


class _Killed(BaseException):
    """プロセスの強制終了。以後の書き込みとエンジンの操作は起きない。  pyfltr: allow-comment"""


@dataclasses.dataclass
class _World:
    """プロセスが止まっても残るものと、止める位置・依頼を届ける位置。  pyfltr: allow-comment"""

    record: pathlib.Path
    operation: str
    arrives: int
    kill_at: int | None
    executed: Counter[str] = dataclasses.field(default_factory=Counter)
    finished: list[str] = dataclasses.field(default_factory=list)
    """終わったturnの返答。続きの指示で作り直した返答は、前の返答を兼ねるので、そこで空に戻す。  pyfltr: allow-comment"""
    boundary: int = 0
    dead: bool = False
    arrived: bool = False
    posted: int | None = None
    hidden: bool = False
    """始まる前の交代を持つ担当が、終わった担当に見えたか。  pyfltr: allow-comment"""
    sent: bool = False
    carried: list[str] = dataclasses.field(default_factory=list)
    """新しい会話の依頼に載った、前の会話の最後のturnの追送。  pyfltr: allow-comment"""
    shown: Counter[tuple[int, str]] = dataclasses.field(default_factory=Counter)
    """待機が出力した結果の、turnと返答ごとの回数。交代の後の会話では、turnの番号が1から始まる。  pyfltr: allow-comment"""

    def alive(self) -> None:
        if self.dead:
            raise _Killed

    def cross(self) -> None:
        """書き込みの直前と直後の1か所を通る。  pyfltr: allow-comment"""
        self.alive()
        if not self.arrived and (
            self.boundary == self.arrives or self.operation in _REPLACING and self.boundary > self.arrives
        ):
            self.arrive()
        if self.operation in _REPLACING and self.posted is not None:
            self.hidden |= _waiting_replacement_is_hidden()
        if self.boundary == self.kill_at:
            self.boundary += 1
            self.dead = True
            raise _Killed
        self.boundary += 1

    def arrive(self) -> None:
        if self.operation in _RENEWING and not self.sent:
            self.sent = True
            with _writes_uncounted(), agents_db.connect() as connection:
                agents_db.post(connection, _AGENT, "send", {"prompt": _TOKENS[2]})
        if self.operation == "renew-received" and _message_waits():
            return
        if self.operation in _REPLACING:
            # 受け付けられない状態の間は断られるので、頼み直す。  # pyfltr: allow-comment
            # 始まらずに閉じた担当の交代は、断られたままになる。  # pyfltr: allow-comment
            self.posted = _request_replacement(fresh=self.operation in _RENEWING)
            with _writes_uncounted(), agents_db.connect() as connection:
                agent = agents_db.agent(connection, _AGENT)
            self.arrived = self.posted is not None or agent is not None and agent["state"] == "closed"
            return
        self.arrived = True
        if self.operation in _WAITS:
            self.wait(self.operation)
            return
        kind, body = {
            "send-held": ("send", {"prompt": _TOKENS[1]}),
            "send": ("send", {"prompt": _TOKENS[1]}),
            "interrupt": ("interrupt", {"timeout": 1.0}),
            "stop": ("interrupt", {"timeout": 1.0, "stop": True}),
            "close": ("close", {}),
        }[self.operation]
        with _writes_uncounted(), agents_db.connect() as connection:
            self.posted = agents_db.post(connection, _AGENT, kind, body)

    def wait(self, operation: str = "wait") -> list[str]:
        """待機の1周を行い、その時点の対象を返す。`operation`は、出力の前後で止まる場面を選ぶ。  pyfltr: allow-comment"""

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
        prompt, _, carried = prompt.partition(_CARRIED)
        self.carried += [token for token in _TOKENS if token in carried]
        self.executed.update(token for token in _TOKENS if token in prompt)
        with self.record.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "user", "message": {"content": prompt + carried}}, ensure_ascii=False) + "\n")


_CARRIED = agents_replies.unhandled_section([""]).strip().splitlines()[0]


def _message_waits() -> bool:
    """追送が、受け取られるのを待っているか。閉じた担当は、もう受け取らない。  pyfltr: allow-comment"""
    with _writes_uncounted(), agents_db.connect() as connection:
        agent = agents_db.agent(connection, _AGENT)
        waits = connection.execute("SELECT 1 FROM messages WHERE kind='send' AND consumed_at IS NULL").fetchone()
    return agent is not None and agent["state"] != "closed" and waits is not None


def _launch(prompt: str) -> dict[str, Any]:
    return {
        "mode": "explore",
        "prompt": prompt,
        "model_type": "claude:haiku/low",
        "label": "l",
        "model_override_record": _OVERRIDE,
        "reply_awaited": False,
    }


def _request_replacement(*, fresh: bool) -> int | None:
    with _writes_uncounted(), agents_db.connect() as connection:
        return agents_replacement.request_replacement(
            connection,
            _AGENT,
            _launch(_TOKENS[1]) if fresh else {"instruction": _TOKENS[1], "reply_awaited": False},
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
        # 前のturnの結果が未回収なら待機の対象に残るため、待機の対象では見分けられない。  # pyfltr: allow-comment
        return requested and (
            agents_db.rows()[0]["status"] not in {"starting", "running"} or not agents_db.launched()[0].working
        )


_transaction = agents_db.transaction
_world: _World | None = None


@contextlib.contextmanager
def _writes_uncounted() -> Generator[None]:
    global _world  # noqa: PLW0603 -- 届ける側の書き込みを、止める位置に数えない
    saved, _world = _world, None
    try:
        yield
    finally:
        _world = saved


@contextlib.contextmanager
def _counted_transaction(connection: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    world = _world
    if world is not None:
        world.cross()
    with _transaction(connection):
        yield connection
    if world is not None:
        world.cross()


_connect = agents_db.connect


@contextlib.contextmanager
def _connect_without_fsync(
    state_root: pathlib.Path | None = None, *, wait: float | None = None
) -> Generator[sqlite3.Connection]:
    """止めるのは例外であって電源断ではないため、ディスクへの同期を待たない。  pyfltr: allow-comment"""
    with _connect(state_root, wait=wait) as connection:
        connection.execute("PRAGMA synchronous=OFF")
        yield connection


class _Engine(FakeBackend):
    """turnを数周で終え、実行した依頼を全部並べて答える。会話の記録はプロセスより長く残る。  pyfltr: allow-comment"""

    def __init__(self, sessions: dict[str, state.SessionState], condition: asyncio.Condition, world: _World) -> None:
        super().__init__(sessions, "claude")
        self.condition = condition
        self.world = world

    async def _work(self, session: state.SessionState) -> None:
        for _ in range(3):
            await asyncio.sleep(0)
            session.observe_model_output()
            session.touch()
            await self._notify()
        if session.status == "running" and not self.world.dead:
            message = "、".join(sorted(self.world.executed))
            _complete(session, message=message)
            self.world.finished.append(message)
            await self._notify()

    async def _notify(self) -> None:
        async with self.condition:
            self.condition.notify_all()

    def _run_turn(self, session: state.SessionState) -> None:
        self.pending.append(asyncio.create_task(self._work(session)))

    @override
    async def start(self, prompt: str, *args: Any, **kwargs: Any) -> state.SessionState:
        self.world.deliver(prompt)
        session = await super().start(prompt, *args, **kwargs)
        if _TOKENS[1] in prompt:
            del self.sessions[session.session_id]
            session.session_id = "replaced-session"
            self.sessions[session.session_id] = session
        self._run_turn(session)
        return session

    @override
    async def resume(self, session_id: str, prompt: Any, *args: Any, **kwargs: Any) -> state.SessionState:
        async def deliver(value: str) -> None:
            self.world.deliver(value)

        await prompt.deliver(deliver)
        session = await super().resume(session_id, Mock(deliver=AsyncMock()), *args, **kwargs)
        self._run_turn(session)
        return session

    @override
    async def send_message(self, session: state.SessionState, prompt: str) -> dict[str, Any]:
        self.world.deliver(prompt)
        response = await super().send_message(session, prompt)
        self._run_turn(session)
        return response

    @override
    async def interrupt(self, session: state.SessionState) -> None:
        self.world.alive()
        await super().interrupt(session)
        if session.status == "running":
            session.status = "interrupted"
            session.record_turn_completed()
            session.touch()
        await self._notify()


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


def _run(world: _World) -> list[str]:
    """仕事がなくなるまでrunnerを起動し直し、破れた性質を返す。  pyfltr: allow-comment"""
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
            with contextlib.suppress(_Killed):
                if runner.run(_AGENT) != 0:
                    return ["性質5: runnerが例外で終わった"]
        else:
            return ["性質4: runnerを起動し直しても仕事がなくならない"]
    finally:
        _world = None
    world.wait()
    return _violations(world)


def _violations(world: _World) -> list[str]:
    found = []
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, _AGENT)
        assert agent is not None
        messages = _rows(connection, "SELECT * FROM messages ORDER BY id")
    results = [json.loads(row["body"]) for row in messages if row["kind"] == "result"]
    if doubled := [token for token, count in world.executed.items() if count > 1]:
        found.append(f"性質1: 同じ依頼を2回実行した {doubled}")
    if pending := [row["kind"] for row in messages if row["kind"] in agents_db.REQUESTS and row["consumed_at"] is None]:
        found.append(f"性質2: 返答のない依頼が残った {pending}")
    for row in messages:
        if row["kind"] not in {"start", "replace", "send"} or row["response"] is None:
            continue
        token = _TOKENS[1] if row["kind"] == "replace" else json.loads(row["body"])["prompt"]
        if "message" not in (json.loads(row["response"]).get("error") or {}) and world.executed[token] != 1:
            found.append(f"性質2: 受け付けた依頼を実行していない {token}")
    if world.operation in _RENEWING and world.executed[_TOKENS[1]]:
        found += _lost_message(world)
    if world.hidden:
        found.append("性質6: 始まる前の交代を持つ担当が、終わった担当に見えた")
    failed = sum(
        row["kind"] in agents_db.OPENINGS and row["response"] is not None and "error" in json.loads(row["response"])
        for row in messages
    )
    told = sum(row["kind"] == "notice" for row in messages)
    if told > failed or told < failed and world.operation not in {"interrupt", "stop", "close"}:
        found.append(f"性質2: 失敗した起動と交代{failed}件を、頼んだ側へ{told}件知らせた")
    if remaining := world.wait():
        found.append(f"性質6: 終わった担当が待機の対象に残った {remaining}")
    for result in results:
        times = world.shown[result["turn_seq"], result["agent_message"]]
        if times == 0 or times > (2 if world.operation == "wait-killed-after-print" else 1):
            found.append(f"性質6: turn {result['turn_seq']}の結果を待機が{times}回出力した")
    if len(results) != len(
        {(result["turn_seq"], world.operation in _REPLACING and result["agent_message"]) for result in results}
    ):
        found.append("性質3: 同じturnの結果が2つある")
    stopped = world.posted is not None and world.operation in {"interrupt", "stop", "close"}
    refused_start = any(
        row["kind"] in agents_db.OPENINGS and row["response"] is not None and "error" in json.loads(row["response"])
        for row in messages
    )
    if world.executed and not stopped and not refused_start:
        shown = results[-1]["agent_message"] if results else ""
        if missing := [token for token in world.executed if token not in shown]:
            found.append(f"性質3: 実行した依頼の結果が届かない {missing}")
        # 結果を残す前に落ち、続きを始めずに交代したturnは、中断として届く。  # pyfltr: allow-comment
        replaced = world.operation in _RENEWING and any(result["status"] == "interrupted" for result in results)
        lost = Counter(world.finished) - Counter(result["agent_message"] for result in results)
        if lost and not replaced:
            found.append(f"性質3: 次のturnの前に終わったturnの結果が届かない {sorted(lost)}")
    if agent["state"] not in {"done", "closed"}:
        found.append(f"性質4: runnerなしで{agent['state']}のまま残った")
    if world.operation in {"stop", "close"} and world.posted is not None and agent["state"] != "closed":
        found.append("性質4: 破棄した担当が残った")
    return found


def _lost_message(world: _World) -> list[str]:
    """前の会話が受け取った追送は後任の依頼に載り、受け取らなかった追送は載らずに渡る。  pyfltr: allow-comment"""
    prompts = [json.loads(line)["message"]["content"] for line in world.record.read_text(encoding="utf-8").splitlines()]
    opened = next(index for index, prompt in enumerate(prompts) if _TOKENS[1] in prompt)
    before = any(_TOKENS[2] in prompt for prompt in prompts[:opened])
    if world.carried == ([_TOKENS[2]] if before else []):
        return []
    return [f"性質7: 前の会話が{'受け取った' if before else '受け取らない'}追送の、後任への載せ方が違う {world.carried}"]


@pytest.fixture(name="simulated")
def _simulated(monkeypatch: pytest.MonkeyPatch, agents_server_isolation: None) -> None:
    del agents_server_isolation
    monkeypatch.setattr(runner, "POLL_SECONDS", 0)
    monkeypatch.setattr(runner, "SAVE_SECONDS", 0)
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(steward, "spawn", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agents_db, "transaction", _counted_transaction)
    monkeypatch.setattr(agents_db, "connect", _connect_without_fsync)

    def backend(self: runner.RunnerManager, engine: str) -> Any:
        assert _world is not None
        return self._backends.setdefault(engine, _Engine(self.sessions, self._condition, _world))  # ty: ignore[no-matching-overload]

    monkeypatch.setattr(runner.RunnerManager, "_backend", backend)
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "引き継ぎ")
    monkeypatch.setattr(session_record_paths, "find_claude_records", lambda _conversation, **_options: (_record_path(),))
    _apply_mutant(monkeypatch)


def _record_path() -> pathlib.Path:
    assert _world is not None
    return _world.record


def _apply_mutant(monkeypatch: pytest.MonkeyPatch) -> None:
    match _MUTANT:
        case "resend-taken":
            interleaving_mutants.replace(
                monkeypatch,
                conversation_inputs,
                "recorded",
                _MUTANT,
                lambda original: (
                    lambda engine, conversation, message: _is_start(message) and original(engine, conversation, message)
                ),
            )
        case "drop-late-send":
            interleaving_mutants.replace(
                monkeypatch,
                agents_db,
                "has_work",
                _MUTANT,
                lambda _original: lambda _connection, selected: selected["state"] in agents_db.OPEN_STATES,
            )
        case "leave-open-on-close":
            interleaving_mutants.replace(
                monkeypatch, agents_db, "_refuse_open_requests", _MUTANT, lambda _original: lambda *_args: None
            )
        case "drop-previous-result":
            interleaving_mutants.replace(monkeypatch, runner.Runner, "_settle", _MUTANT, lambda _original: lambda _self: None)
            interleaving_mutants.replace(
                monkeypatch, agents_db, "add_result", _MUTANT, lambda _original: lambda *_arguments: None
            )
        case "forget-conversation":
            interleaving_mutants.replace(
                monkeypatch, agents_db, "_remember_conversation", _MUTANT, lambda _original: lambda *_arguments: None
            )
        case "hide-waiting-replacement":
            interleaving_mutants.replace(
                monkeypatch,
                agents_db,
                "working",
                _MUTANT,
                lambda _original: lambda _connection, selected: selected["state"] in agents_db.OPEN_STATES,
            )
        case "silent-failed-opening":
            interleaving_mutants.replace(
                monkeypatch, agents_db, "_report_failed_opening", _MUTANT, lambda _original: lambda *_arguments: None
            )
        case "drop-last-turn":
            interleaving_mutants.replace(
                monkeypatch, agents_replacement, "last_turn_sends", _MUTANT, lambda _original: lambda *_arguments: []
            )
        case "consume-before-print":
            interleaving_mutants.replace(monkeypatch, runner_wait, "collect", _MUTANT, _consume_first)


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
        for name in ("none", "send", "send-held", *_REPLACING, "interrupt", "stop", "close", *_WAITS)
    ],
)
def test_every_kill_and_arrival_keeps_requests_and_results(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    if operation == "send-held":
        # 実行中のturnへ追送を足せないエンジン（AntigravityとOpenCode）の扱いにする。  # pyfltr: allow-comment
        monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)

    def explore(arrives: int, kill_at: int | None) -> int:
        world = _World(tmp_path / "record.jsonl", operation, arrives, kill_at)
        world.record.unlink(missing_ok=True)
        world.record.touch()
        _clear()
        violations = _run(world)
        if operation in _REPLACING and kill_at is None:
            assert world.executed[_TOKENS[1]] == 1, "交代した会話が始まっていない"
        assert not violations, f"{operation} 届く位置={arrives} 止める位置={kill_at}: {'; '.join(violations)}"
        return world.boundary

    step = 1 if _EXHAUSTIVE else 5
    total = explore(10_000, None)
    explored = 0
    for arrives in range(0, total + 1, step) if operation != "none" else (10_000,):
        crossed = explore(arrives, None)
        for kill_at in range(0, crossed, 1 if operation == "none" else step):
            explore(arrives, kill_at)
            explored += 1
    print(f"{operation}: 書き込みの前後{total}か所、組{explored}件")
    assert explored > 10
