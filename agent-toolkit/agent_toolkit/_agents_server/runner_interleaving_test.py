"""前提は`.claude/skills/runner-agent-interleavings/SKILL.md`にある。 pyfltr: allow-comment(連動先)"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import pathlib
import sqlite3
from collections import Counter
from typing import Any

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
    state_resume,
    steward,
    unread_sends,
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
from agent_toolkit._testing import runner_world_support
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property
from agent_toolkit._testing.runner_world_support import (
    AGENT,
    CARRIED,
    CHILD_RESULTS,
    CHILDREN,
    EARLY,
    HELD,
    LATE,
    NEXT_RUNNER,
    OVERLOADED,
    RENEWING,
    REPLACING,
    STEERED,
    TAKEN_BACK,
    TOKENS,
    TWICE,
    UNREAD,
    WAITS,
    Engine,
    Killed,
    World,
    clear,
    counted_transaction,
    create,
    create_children,
    is_start,
    record_path,
    rows,
    writes_uncounted,
)

_MODE = os.environ.get("AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS", "")
_EXHAUSTIVE = _MODE == "all"
_MAX_RUNS = 16
_MAX_HELD_ROUNDS = 300
_STOPS = ("interrupt", "stop", "close", "interrupt-overloaded", "stop-overloaded", "interrupt-children")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    del metafunc
    if _MODE not in ("all", "short"):
        pytest.skip(
            "全ての重なりを実行する重い検査のため通常の試験から外す。"
            "実行方法は.claude/skills/runner-agent-interleavings/SKILL.md"
        )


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


def _run(world: World) -> list[str]:
    create()
    if world.operation in CHILDREN:
        create_children()
    runner_world_support.current = world
    try:
        for _ in range(_MAX_RUNS):
            with writes_uncounted(), agents_db.connect() as connection:
                if all(row["id"] != AGENT for row in agents_db.runnable(connection, float("inf"))):
                    if not world.arrived and world.operation != "none":
                        world.arrive()
                        continue
                    break
            world.dead = False
            world.unread.clear()
            world.turns_at_stop = None
            with contextlib.suppress(Killed):
                if runner.run(AGENT) != 0:
                    return [_NO_CRASH.violated("ランナーが例外で終わった")]
            if world.held_rounds > _MAX_HELD_ROUNDS:
                return [CHILD_RESULTS.violated("終わった子の結果が渡らず、担当が待ち続けた")]
            if world.turns_at_stop not in (None, world.turns):
                return [_STAYS_STOPPED.violated("中断に答えた後に次のターンが始まった")]
        else:
            return [_FINISHES.violated("ランナーを起動し直しても仕事がなくならない")]
    finally:
        runner_world_support.current = None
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
    "実行した依頼の結果は、会話とターンごとに1つだけ届く。保留追送で続く間は最後の結果だけが届く（停止と起動・交代の失敗を除く）",
    "成果が届かないか、同じ結果へ2回処置する",
)
_WAIT = Property(
    "待機が結果と担当を見失わない",
    "待機は結果を失わず、2回出すのは出力の直後に止まった時だけとする。終わった担当は待機の対象に残らず、始まる前の交代を持つ担当は、実行中とみなされて一覧に残る",
    "結果が届かないか、`atk agents wait`が終わらない。受け付けた交代を失敗と読んで取り消す",
)


def _violations(world: World) -> list[str]:
    found = []
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, AGENT)
        assert agent is not None
        messages = rows(connection, f"SELECT * FROM messages WHERE agent_id='{AGENT}' ORDER BY id")  # noqa: S608 -- 定数
        unread = {report["agent_id"] for report in agents_db.pending_reports(connection, (EARLY, LATE))}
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
    if world.taken_back and world.executed[TOKENS[1]]:
        found.append(_ANSWERED.violated("取りやめたと返した追送を実行した"))
    failed = sum(
        row["kind"] in agents_db.OPENINGS and row["response"] is not None and "error" in json.loads(row["response"])
        for row in messages
    )
    found += world.wrong
    if world.operation in CHILDREN and not found:
        ended = {EARLY, *([LATE] if world.late_ended else [])}
        if lost := ended - unread - world.children.keys():
            found.append(CHILD_RESULTS.violated(f"子の結果が渡らず、未受領でも残らない {sorted(lost)}"))
        # 渡した後、受領の印の前に止まると、続きのターンは本文を読んで終え、印のない結果だけが残る。
        # pyfltr: allow-comment(判断の理由)
        unread -= world.delivered_at_kill
        if world.operation in {"send-children", "receive-children", "send-children-ended"} and unread and not failed:
            found.append(CHILD_RESULTS.violated(f"子の結果を渡さずに担当が終わった {sorted(unread)}"))
        if max(world.children.values(), default=0) > (1 if world.kill_at is None else 2):
            found.append(CHILD_RESULTS.violated(f"同じ子の結果を何度も渡した {dict(world.children)}"))
    if world.hidden:
        found.append(_WAIT.violated("始まる前の交代を持つ担当が、終わった担当に見えた"))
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
        (result["turn_seq"], world.operation in REPLACING and result["agent_message"])
        for result in results
        if world.operation not in TWICE or result["agent_message"]
    ]
    if len(ended) != len(set(ended)):
        found.append(_RESULT_ONCE.violated("同じターンの結果が2つある"))
    stopped = world.posted is not None and world.operation in _STOPS
    if world.executed and not stopped and not failed:
        shown = results[-1]["agent_message"] if results else ""
        if missing := [token for token in world.executed if token not in shown]:
            found.append(_RESULT_ONCE.violated(f"実行した依頼の結果が届かない {missing}"))
        replaced = world.operation in RENEWING and any(result["status"] == "interrupted" for result in results)
        lost = Counter(world.finished) - Counter(result["agent_message"] for result in results)
        held = world.operation in (*HELD, *STEERED) and not world.ended_before_arrival
        if held and len(results) != 1:
            found.append(_RESULT_ONCE.violated("保留追送の途中で結果が届いた"))
        # 受け取った追送を渡す前に止まると、直前に終わったターンの結果は、追送のターンの結果だけに含まれる。
        # pyfltr: allow-comment(判断の理由)
        if (
            lost
            and not held
            and not replaced
            and not (
                world.operation in {"send-overloaded", "send-children", "receive-children", "send-children-ended"}
                and world.kill_at is not None
            )
        ):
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
    monkeypatch.setattr(agents_db, "transaction", counted_transaction)

    def backend(self: runner_manager.RunnerManager, engine: str) -> Any:
        assert runner_world_support.current is not None
        return self._backends.setdefault(engine, Engine(self.sessions, self._condition, runner_world_support.current))  # ty: ignore[no-matching-overload]

    interrupt = runner.Runner._interrupt

    async def observed_interrupt(self: runner.Runner, *args: Any, **kwargs: Any) -> None:
        assert runner_world_support.current is not None
        resuming = self.session is not None and self.session.auto_resume is not None
        runner_world_support.current.overlapped += resuming
        await interrupt(self, *args, **kwargs)
        runner_world_support.current.turns_at_stop = runner_world_support.current.turns

    advance = runner_manager.RunnerManager._process_auto_resume

    async def bounded_advance(self: runner_manager.RunnerManager) -> None:
        assert runner_world_support.current is not None
        runner_world_support.current.rounds += 1
        held = any(resume_waits.is_background_completion_wait(session) for session in self.sessions.values())
        runner_world_support.current.held_rounds = runner_world_support.current.held_rounds + 1 if held else 0
        if runner_world_support.current.held_rounds > _MAX_HELD_ROUNDS:
            raise Killed
        await advance(self)

    monkeypatch.setattr(runner_manager.RunnerManager, "_process_auto_resume", bounded_advance)
    monkeypatch.setattr(runner.Runner, "_interrupt", observed_interrupt)
    monkeypatch.setattr(runner_manager.RunnerManager, "_backend", backend)
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "引き継ぎ")
    monkeypatch.setattr(session_record_paths, "find_claude_records", lambda _conversation, **_options: (record_path(),))
    MUTANTS.apply(request)


def _all_accepted_sends(connection: sqlite3.Connection, agent_id: str) -> dict[str, list[int]]:
    rows = connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND kind='send' AND consumed_at IS NOT NULL", (agent_id,)
    ).fetchall()
    return {"received": [row["id"] for row in rows if agents_replies.sent_mark(row) == "accepted"], "inherited": []}


def _serve_late(original: Any) -> Any:

    async def give_way(self: runner.Runner, message_id: int) -> None:
        await (original(self, message_id) if self.session is not None else self._replace(message_id))

    return give_way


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


def _see_working_only(real: Any) -> Any:
    return lambda *arguments, **options: agents_db.Children(real(*arguments, **options).working)


def _keep_first_seen(real: Any) -> Any:
    seen: list[Any] = [None, {}]

    def view(*arguments: Any, **options: Any) -> agents_db.Children:
        found = real(*arguments, **options)
        world = runner_world_support.current
        if seen[0] is not world:
            seen[:] = [world, {}]
        seen[1].update({child: found.since[child] for child in found.reported})
        gone = {child: moment for child, moment in seen[1].items() if child not in found.reported | found.working}
        return dataclasses.replace(found, since={**gone, **found.since}, silent={child: f"kept:{child}" for child in gone})

    return view


def _count_any_turn_as_resumed(real: Any) -> Any:
    def initialize(session: state.SessionState, **options: Any) -> None:
        real(session, **options)
        session.auto_resumed_turn = session.turn_seq

    return initialize


def _receive_children_first(real: Any) -> Any:
    async def deliver(self: Any, session: Any, identifiers: list[str], *arguments: Any) -> bool:
        with agents_db.connect() as connection:
            agents_db.consume(connection, [report["id"] for report in agents_db.pending_reports(connection, identifiers)])
        return await real(self, session, identifiers, *arguments)

    return deliver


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
                        lambda engine, conversation, message: is_start(message) and real(engine, conversation, message)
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
            ("test_every_kill_and_arrival_keeps_requests_and_results[send]",),
            detail="次のターンの前に終わったターンの結果が届かない",
        ),
        Mutant(
            "finish-before-held-send",
            "保留した追送の前に完了を返す。",
            _RESULT_ONCE,
            (Swap(runner.Runner, "_continues_turn", lambda _real: lambda _self: False),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-held]",),
            detail="保留追送の途中で結果が届いた",
        ),
        Mutant(
            "drop-batched-sends",
            "1つのターンへまとめた追送のうち、最初の1件だけを担当へ渡す。",
            _ANSWERED,
            (Swap(unread_sends, "join", lambda _real: lambda first, _later: first),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-held-together]",),
            detail="受け付けた依頼を実行していない",
        ),
        Mutant(
            "resend-steered",
            "フックが実行中のターンへ渡した追送を、ターンの終わりにもう一度渡す。",
            _ONCE,
            (
                Swap(runner.Runner, "_steered", lambda _real: lambda _self: []),
                Swap(agents_db, "take", _take_always),
            ),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-steered]",),
            detail="同じ依頼を2回実行した",
        ),
        Mutant(
            "settle-lost-steered",
            "フックが渡した追送を、担当が読んだと確かめずに済みにする。",
            _ANSWERED,
            (Swap(conversation_inputs, "read", lambda _real: lambda *_arguments: True),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-steered-lost]",),
            detail="受け付けた依頼を実行していない",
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
            CARRIED,
            (Swap(agents_replacement, "carried", lambda _real: lambda *_arguments: {"received": [], "inherited": []}),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[renew-received]",),
            detail="前の会話の追送の、後任への載せ方が違う",
        ),
        Mutant(
            "carry-earlier-generations",
            "会話の替わり目を見ずに、担当が受け取った全ての追送を載せる。",
            CARRIED,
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
            "forget-undelivered-children",
            "終わった子の、渡していない結果をDBから拾わない。",
            CHILD_RESULTS,
            (Swap(agents_db, "child_view", _see_working_only),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-children]",),
        ),
        Mutant(
            "remember-ended-children",
            "一度見た終わった子を、受け取り済みになった後も覚えておく。",
            CHILD_RESULTS,
            (Swap(agents_db, "child_view", _keep_first_seen),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[receive-children]",),
            detail="裏の待機が受け取った子を、再開の本文に挙げた",
        ),
        Mutant(
            "count-any-turn-as-resumed",
            "追送が始めたターンも、子の結果を渡して始めたターンとみなす。",
            CHILD_RESULTS,
            (Swap(state_resume, "initialize_turn", _count_any_turn_as_resumed),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-children-ended]",),
            detail="子の結果を渡さずに担当が終わった",
        ),
        Mutant(
            "receive-children-before-delivery",
            "子の結果を担当へ渡す前に、受け取りの印を付ける。",
            CHILD_RESULTS,
            (Swap(manager_resume.ManagerResume, "_deliver_child_results", _receive_children_first),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[send-children]",),
        ),
        Mutant(
            "serve-late-replacement",
            "後から届いた交代を、次のランナーに任せずに始める。",
            NEXT_RUNNER,
            (Swap(runner.Runner, "_give_way", _serve_late),),
            ("test_every_kill_and_arrival_keeps_requests_and_results[renew]",),
        ),
    ),
    {"AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS": "short"},
)


@pytest.mark.usefixtures("simulated")
@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(name, marks=HEAVY_SCENARIO_MARKS)
        for name in (
            "none",
            "send",
            *TAKEN_BACK,
            *HELD,
            *STEERED,
            *UNREAD,
            *REPLACING,
            "interrupt",
            "stop",
            "close",
            *OVERLOADED,
            *CHILDREN,
            *WAITS,
        )
    ],
)
def test_every_kill_and_arrival_keeps_requests_and_results(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    if operation in (*HELD, *STEERED):
        monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)

    def explore(arrives: int, kill_at: int | None) -> int:
        world = World(tmp_path / "record.jsonl", operation, arrives, kill_at)
        world.record.unlink(missing_ok=True)
        world.record.touch()
        clear()
        violations = _run(world)
        if operation in REPLACING and kill_at is None:
            assert world.executed[TOKENS[1]] == 1, "交代した会話が始まっていない"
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
    arrives_step = step if operation not in RENEWING[1:] else 5 if _EXHAUSTIVE else 20
    if operation in CHILDREN:
        arrives_step = 5
    if operation in (*TAKEN_BACK, *OVERLOADED):
        # 受け取りの前後は1か所ずつなので、間引くと外れる。 pyfltr: allow-comment(判断の理由)
        arrives_step = 1
    for arrives in range(0, total + 1, arrives_step) if operation != "none" else (10_000,):
        crossed = explore(arrives, None)
        # 子の結果を渡す前に受領する誤りは、印と送達の間で止めると分かる。 pyfltr: allow-comment(判断の理由)
        kill_step = 1 if operation == "none" or (operation == "send-children" and arrives == 0) else step
        for kill_at in range(0, crossed, kill_step):
            explore(arrives, kill_at)
            explored += 1
    print(f"{operation}: 書き込みの前後{total}か所、組{explored}件")
    assert explored > 10
    assert operation not in TAKEN_BACK or (operation == "send-taken-back") in taken_back, "狙った時点で取りやめていない"
    assert operation not in OVERLOADED[1:] or overlapped[0] > 0, "中断が自動再開の途中に届いていない"
    assert operation != "send-children-ended" or overlapped[0] > 0, "追送が自動再開の途中に届いていない"
    assert operation not in (*STEERED, *UNREAD) or received[0] > 10, "追送が実行中のターンへ届いていない"
