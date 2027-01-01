from __future__ import annotations

import copy
import dataclasses
import json
import pathlib
import pickle
import re
from collections.abc import Callable, Iterator
from typing import Any

from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_payg, supervisor_records
from agent_toolkit._atk.loop.supervisor_lines import item_line
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._testing.interleaving_properties import Property
from agent_toolkit._testing.supervisor_world_support import NOW, Choices, Session, Supervisor, World, events

ADVANCES = (30.0, sv.USAGE_LIMIT_WAIT_SECONDS + 1.0, supervisor_records.AUDIT_INTERVAL_SECONDS + 1.0)
RECOVERY_STEP = 300.0
RECOVERY_STEPS = 48


@dataclasses.dataclass
class Node:
    state: supervisor_records.State
    world: World
    trace: tuple[str, ...]
    deviations: int = 0


ALIVE = Property(
    "点検が例外を出さない",
    "点検が想定外の例外を出さない",
    "スーパーバイザーが異常終了し、端末で動かすときは復旧しない",
)
OWNED = Property(
    "動く会話には持ち主がいる",
    "動く会話は、今のオーケストレーターか監査役、または結果を確かめ続ける起動のどれかに当たる。停止の上限による休止の間の、失敗したとみなした会話を除く",
    "2つのオーケストレーターが並行してWIを処理し、利用枠も二重に使う",
)
OWN_END_NOT_ITEM = Property(
    "オーケストレーターと監査役の終了を項目にしない",
    "起動が確定したオーケストレーターと監査役の終了を、担当の終了の項目に残さない",
    "オーケストレーターが無関係な終了の処置に利用枠を使う",
)
AUDIT_END = Property(
    "監査役の終了を受け取る",
    "取り込んだ監査役の終了を、監査の終了として受け取る",
    "数秒で失敗した監査役を1時間待ち、理由も失う",
)
ADOPTED = Property(
    "始まった後任を採用してから次を起動する",
    "始まった起動の会話を採用して保存するまで、次の番号の起動を頼まない（保存の直後に強制終了した場合を含む）",
    "オーケストレーターが2つ動くか、始まったばかりの後任を止めて替える",
)
WORKER_END = Property(
    "担当の終了を失わない",
    "担当の終了は、届くか、渡ったか確かめられないと知らせるまで項目に残る",
    "終わった担当の成果が検収されず、レーンが止まる",
)


def _conversations(node: Node) -> Iterator[str]:
    st, world = node.state, node.world
    if sv.STEP in st.failure_streaks:
        yield ALIVE.violated("点検が想定外の例外を出した")
    unresolved = {world.keys.get(key) for key in (f"orchestrator:{st.launch_attempt}", f"audit:{st.audit_attempt}")}
    for session_id, session in world.sessions.items():
        if session.status is not None and session_id not in {st.orchestrator, st.audit_session} | unresolved:
            paused = session.role == "orchestrator" and st.failure_pause_until is not None
            if not paused:
                yield OWNED.violated(f"誰も持たない会話が残った（役割: {session.role}）")
    if world.relaunched:
        yield ADOPTED.violated("始まった起動の会話を採用する前に、次の番号で起動した")
    if any(item.get("session") in world.sessions.keys() - unresolved for item in st.pending if "unconfirmed" not in item):
        yield OWN_END_NOT_ITEM.violated("オーケストレーターか監査役の終了を担当の項目にした")
    ended = {entry["row"]["session_id"] for entry in world.entries if entry["seq"] <= st.ingested}
    if st.audit_session in ended and not st.audit_ended:
        yield AUDIT_END.violated("監査役の終了を受け取らなかった")
    worker_ends = {f"end-{entry['seq']}" for entry in world.entries if entry["row"]["session_id"] == "worker"}
    if (
        "worker" in ended - world.delivered
        and not any(item.get("session") == "worker" for item in st.pending)
        and not worker_ends & _doubted(node)
    ):
        yield WORKER_END.violated("担当の終了が失われた")


def _doubted(node: Node) -> set[str]:
    return node.world.told("\n".join(item_line(item) for item in node.state.pending if "unconfirmed" in item))


PAYG_USED = Property(
    "従量課金で起動できる間は待たない",
    "従量課金で起動できる間は、使える候補がないとして待たない。5時間枠など解除を待つ上限は含まない（従量課金より待ちを優先する仕様のため）",
    "予算が残るのに週次の解除まで止まる",
)
CANDIDATE_RETURN = Property(
    "戻った候補をすぐ試す",
    "待つ間に使える候補が戻ったら、期限前でも次の点検で後任の起動を試す",
    "使える別の候補が戻った後も週次上限の解除までprocess-loopが止まる",
)
CLAUDE_RETURN = Property(
    "Claudeの枠の回復で待ちを終える",
    "Claudeを外しているか解除を待つ間は、枠の回復を300秒ごとに確かめ、回復していれば除外と待ちを終える。待つかは、停止の表の行の期限だけで判定する",
    "ユーザーがリセット権を使っても、週の解除までprocess-loopが止まる",
)


def _waits(node: Node) -> Iterator[str]:
    world = node.world
    if world.waiting and any(item.reason is None and item.payment == "only" for item in world.admissions(world.now)):
        yield PAYG_USED.violated("従量課金で起動できるのに、使える候補が無いとして待った")
    if world.waiting and any(item.reason is None and item.payment != "only" for item in world.admissions(world.now)):
        yield CANDIDATE_RETURN.violated("使える候補が戻っても起動を試さなかった")
    since = world.claude_unchecked_since
    unchecked = since is not None and world.now - since >= supervisor_payg.CHECK_SECONDS
    if (world.claude_back and unchecked) or world.kept_recovered_wait:
        yield CLAUDE_RETURN.violated("Claudeの枠が回復しても、除外と起動の待ちを終えなかった")


DELIVERED_ONCE = Property(
    "同じ項目を1回だけ渡す",
    "同じ項目を渡すのは、前任と後任を含む全ての会話を通じて1回までである。渡ったか確かめられない項目は送り直さずに知らせる。前の伝言が渡るまで次の伝言を足さない",
    "同じ指示を2回実行するか、届いたか分からない項目に誰も気付かない",
)
ONE_WRITER = Property(
    "前任を残して後任を起動しない",
    "前任を破棄する前に、別の担当を後任として起動しない",
    "前任と後任が同時に書き込む",
)
RESUMED_KEPT = Property(
    "再開した前任を交代で止めない",
    "利用上限の解除を待つ前任が再開したと照会で分かれば、新しい交代を頼まない",
    "引き継ぎを書く前のターンを止め、途中の判断を失う",
)
AUDIT_PAYG = Property(
    "監査役の従量課金の指定が判定と一致する",
    "受付に記録の無い監査役の起動へ渡す従量課金の指定は、その時点の`supervisor_payg.usable`（監査役の工程）と一致する",
    "週次枠が尽きた間に監査役が毎回上限で失敗して監査が欠けるか、予算が尽きたか拒否された従量課金で監査役を起動する",
)


def _deliveries(node: Node) -> Iterator[str]:
    world = node.world
    if world.overlapping_wake or any(count > 1 for count in world.wake_deliveries.values()):
        yield DELIVERED_ONCE.violated("同じ項目を2回渡した、又は前の伝言が渡る前に次の伝言を足した")
    if world.conflicting_launch:
        yield ONE_WRITER.violated("前任を破棄する前に、別の担当を後任として起動した")
    if world.replaced_resumed:
        yield RESUMED_KEPT.violated("利用上限の解除で再開した前任を、交代で止めた")
    if world.wrong_audit_payg:
        yield AUDIT_PAYG.violated("監査役の起動の従量課金の指定が、その時点の判定と一致しない")


COMMAND_RESULT = Property(
    "定期の仕事の結果を失わない",
    "定期の仕事のコマンドを重ねて動かさず、渡すと決まった結果は届くまで項目に残り、渡すものがない結果を項目にしない",
    "CI失敗や未公開の変更に誰も気付かないか、判断の要らない仕事でオーケストレーターの費用を使う",
)


def _commands(node: Node) -> Iterator[str]:
    world = node.world
    items = {item["id"] for item in node.state.pending} | _doubted(node)
    made = {f"periodic-{run}" for run in world.commands} & (items | world.received_items)
    if world.overlapping_command or made - world.owed_items() or world.owed_items() - made:
        yield COMMAND_RESULT.violated("コマンドを重ねて動かした、渡すと決まった結果を失った、又は不要な結果を渡した")


QUESTION_KEPT = Property(
    "復旧していない失敗のUWIを閉じない",
    "空きの確認の失敗を知らせたUWIは、その確認が成功するまで閉じない",
    "直っていない失敗が直ったと伝わり、ユーザーが原因を残したまま離れる",
)


def _questions(node: Node) -> Iterator[str]:
    if node.world.closed_unrecovered:
        yield QUESTION_KEPT.violated("成功していない空きの確認のUWIを閉じた")


STOPPABLE = Property(
    "停止要求に従う",
    "モデルのターンが進む間と1回目の照会の失敗を除き、停止要求に次の点検で従う",
    "止めたつもりのprocess-loopが後任を起動し続ける",
)
RECOVERS = Property(
    "回復すれば項目が届く",
    "外部の操作が成功するようになれば、4時間以内に動くオーケストレーターへ項目が届く。「成功するようになれば」は、以後の外部の操作がすべて成功し、動く会話のターンが点検ごとに終わることを指す",
    "原因が消えた後もprocess-loopが止まり続ける",
)


class Explorer:
    def __init__(self, directory: pathlib.Path) -> None:
        self.supervisor = Supervisor(directory, World())
        self.supervisor.state.recovered_failures.clear()
        self.directory = directory
        self.violations: dict[str, tuple[str, ...]] = {}
        self.outcomes: dict[str, int] = {}
        self.steps = 0

    def step(self, node: Node) -> sv.Outcome:
        self.steps += 1
        self.supervisor.state = node.state
        self.supervisor.ops = node.world
        node.world.supervisor_id = node.state.supervisor_id
        node.world.state = node.state
        node.world.draining = (self.directory / drain.FILE).exists()
        self.supervisor._recovery_checked_at = float("-inf")  # noqa: SLF001
        self.supervisor._codex_checked_at = float("-inf")  # noqa: SLF001
        self.supervisor._budget_checked_at = float("-inf")  # noqa: SLF001
        self.supervisor._hold_until = 0.0  # noqa: SLF001
        self.supervisor._vacancy_checked_at = float("-inf")  # noqa: SLF001
        self.supervisor._refused_engines = set(node.world.refused)  # noqa: SLF001
        waits = node.world.claude_waits()
        outcome = self.supervisor.step(node.world.now, "gen")
        node.state = node.world.state = self.supervisor.state
        node.world.waiting = self.supervisor.waiting
        node.world.refused = set(self.supervisor._refused_engines)  # noqa: SLF001
        node.world.note_claude_wait(waits)
        return outcome

    def branches(
        self, node: Node, advance: float, event: str, *, limit: int | None = None, crashes: bool = False
    ) -> Iterator[tuple[Node, sv.Outcome, Choices]]:
        if limit is not None and node.deviations + (event != "なし") > limit:
            return
        prefixes: list[tuple[int, ...]] = [()]
        while prefixes:
            choices = Choices(prefixes.pop())
            child = copy.deepcopy(node)
            child.world.now += advance
            events(child.world)[event](child.world)
            child.world.choices = choices
            saved: list[Node] = []
            if crashes and (limit is None or node.deviations + (event != "なし") < limit):
                child.world.on_save = lambda child=child, saved=saved: self._crash_after_save(child, saved)
            waits = child.world.claude_waits()
            outcome = self.step(child)
            child.world.choices, child.world.on_save = None, None
            results = ", ".join(label for label, _, _ in choices.taken) or "外部の操作なし"
            child.trace = (*node.trace, f"{advance:.0f}秒後、{event}: {results}")
            for label, _, _ in choices.taken:
                kind = label.split()[0].split(":")[0] + "=" + label.rpartition("=")[2]
                self.outcomes[kind] = self.outcomes.get(kind, 0) + 1
            child.deviations += (event != "なし") + sum(index > 0 for _, index, _ in choices.taken)
            if limit is None or child.deviations < limit:
                prefixes.extend(choices.alternatives())
            yield child, outcome, choices
            for crashed in saved:
                taken = len(crashed.trace)
                deviations = node.deviations + (event != "なし") + sum(index > 0 for _, index, _ in choices.taken[:taken]) + 1
                if taken < len(choices.prefix) or limit is not None and deviations > limit:
                    continue
                crashed.trace = (
                    *node.trace,
                    f"{advance:.0f}秒後、{event}: {', '.join((*crashed.trace, '保存の直後に強制終了'))}",
                )
                crashed.deviations = deviations
                crashed.world.note_claude_wait(waits)
                yield crashed, "continue", choices

    def _crash_after_save(self, node: Node, saved: list[Node]) -> None:
        """メモリーの中だけの値は落ちると消える。続けて同じ状態を保存した時は、後だけを残す。
        pyfltr: allow-comment(判断の理由)
        """
        choices, on_save = node.world.choices, node.world.on_save
        assert choices is not None
        node.world.choices, node.world.on_save = None, None
        node.world.state = self.supervisor.state
        crashed = copy.deepcopy(Node(self.supervisor.state, node.world, tuple(label for label, _, _ in choices.taken)))
        node.world.choices, node.world.on_save = choices, on_save
        crashed.world.waiting, crashed.world.refused = False, set()
        if saved and saved[-1].trace == crashed.trace and saved[-1].state == crashed.state:
            saved.pop()
        saved.append(crashed)

    def violate(self, name: str, node: Node) -> None:
        current = self.violations.get(name)
        if current is None or len(node.trace) < len(current):
            self.violations[name] = node.trace

    def judge(self, node: Node) -> None:
        for judged in (_conversations, _waits, _deliveries, _commands, _questions):
            for found in judged(node):
                self.violate(found, node)

    def _probe_stop(self, node: Node) -> None:
        stop = self.directory / "stop.json"
        # 同じ親から多数の停止分岐を作るため、試験内の状態を一度だけ直列化して各分岐で復元する。 pyfltr: allow-comment(判断の理由)
        snapshot = pickle.dumps(node)
        prefixes: list[tuple[int, ...]] = [()]
        while prefixes:
            child: Node = pickle.loads(snapshot)  # noqa: S301
            child.world.now += ADVANCES[0]
            child.world.choices = choices = Choices(prefixes.pop())
            first_unreachable = sv.INFO not in child.state.failure_streaks
            if not stop.exists():
                stop.touch()
            outcome = self.step(child)
            prefixes.extend(choices.alternatives())
            session = child.world.sessions.get(child.state.orchestrator or "")
            in_turn = session is not None and session.status == "running" and session.quota is None
            unreachable = any(label == "info=unreachable" for label, _, _ in choices.taken) and first_unreachable
            if outcome != "stop" and not in_turn and not unreachable:
                child.trace = (*node.trace, "停止要求: " + ", ".join(label for label, _, _ in choices.taken))
                self.violate(STOPPABLE.violated("停止要求に従わなかった"), child)
        stop.unlink(missing_ok=True)

    def probe_recovery(self, node: Node) -> None:
        child = copy.deepcopy(node)
        child.world.hidden.clear()
        child.world.end("probe", "completed")
        for _ in range(RECOVERY_STEPS):
            child.world.now += RECOVERY_STEP
            current = child.world.sessions.get(child.state.orchestrator or "")
            if current is not None and current.status == "running" and current.quota is None:
                current.status = "completed"
            self.step(child)
            current = child.world.sessions.get(child.state.orchestrator or "")
            has_worker = any(entry["row"]["session_id"] == "worker" for entry in child.world.entries)
            retired_wakes = any(
                attempt["session"] != child.state.orchestrator for attempt in child.state.wake_attempts.values()
            )
            owed = child.world.owed_items() - child.world.received_items
            if (
                "probe" in child.world.delivered
                and (not has_worker or "worker" in child.world.delivered)
                and not owed
                and not retired_wakes
                and current is not None
                and current.status == "running"
            ):
                return
        child.trace = (*node.trace, "以後の外部の操作は全て成功")
        self.violate(RECOVERS.violated("環境が回復しても、オーケストレーターへ項目が届かなかった"), child)

    def _probe_handoff_recovery(self, node: Node) -> None:
        if not node.state.wake_attempts or node.state.orchestrator is None:
            return
        predecessor, generation = node.state.orchestrator, node.state.generation
        child = copy.deepcopy(node)
        child.world.hidden.clear()
        handoff = self.directory / "handoff.json"
        handoff.write_text(json.dumps({"session_id": predecessor, "note": "回復確認の交代"}), encoding="utf-8")
        try:
            for _ in range(RECOVERY_STEPS):
                child.world.now += RECOVERY_STEP
                current = child.world.sessions.get(child.state.orchestrator or "")
                if current is not None and current.status == "running" and current.quota is None:
                    current.status = "completed"
                self.step(child)
                self.judge(child)
                current = child.world.sessions.get(child.state.orchestrator or "")
                has_worker = any(entry["row"]["session_id"] == "worker" for entry in child.world.entries)
                retired_wakes = any(
                    attempt["session"] != child.state.orchestrator for attempt in child.state.wake_attempts.values()
                )
                if (
                    child.state.generation > generation
                    and not retired_wakes
                    and (not has_worker or "worker" in child.world.delivered)
                    and child.world.owed_items() <= child.world.received_items
                    and current is not None
                    and current.status == "running"
                ):
                    return
        finally:
            handoff.unlink(missing_ok=True)
        child.trace = (*node.trace, f"交代({predecessor}→後任)後に以後の外部の操作は全て成功")
        self.violate(RECOVERS.violated("交代の後に、残る伝言の項目が後任へ届かなかった"), child)

    def probe_all(self, node: Node) -> None:
        self._probe_stop(node)
        self.probe_recovery(node)
        self._probe_handoff_recovery(node)

    def explore(
        self, depth: int, deviations: int, probe: Callable[[Node], None] | None = None, *, crashes: bool = False
    ) -> int:
        probe = probe or self.probe_all
        initial = Node(self.supervisor.state, World(), ())
        initial.world.supervisor_id = initial.state.supervisor_id
        seen = {fingerprint(initial): 0}
        frontier = [initial]
        for level in range(depth):
            following = []
            for node in frontier:
                for advance in ADVANCES if level else (0.0,):
                    for event in events(node.world):
                        for child, _outcome, _choices in self.branches(node, advance, event, limit=deviations, crashes=crashes):
                            mark = fingerprint(child)
                            known = seen.get(mark)
                            if known is not None and known <= child.deviations:
                                continue
                            seen[mark] = child.deviations
                            following.append(child)
                            if known is None:
                                self.judge(child)
                                probe(child)
            frontier = following
        return len(seen)


def fingerprint(node: Node) -> str:
    raw = dataclasses.asdict(node.state)
    for name in (
        "supervisor_id",
        "orchestrators",
        "generation",
        "wake_sequence",
        "last_periodic_at",
        "last_decision_at",
        "delivered_queue",
        "last_throughput",
        "audit_succeeded_at",
        "audit_failure_count",
        "audit_last_failure_at",
        "audit_last_failure_reason",
        "failure_pause_cause",
        "auth_stops",
        "distribution_update_attempted",
        "distribution_update_status",
    ):
        raw.pop(name)
    session = node.world.sessions.get(node.state.orchestrator or "")
    quota = None if session is None else session.quota
    raw["usage_wait_seen"] = (
        session is not None
        and quota is not None
        and node.state.usage_wait_seen
        == [
            node.state.generation,
            quota.engine,
            quota.limit_type,
            quota.resets_at,
        ]
    )

    def relative(value: Any) -> Any:
        if isinstance(value, float) and value > NOW / 2:
            return round(value - node.world.now)
        if isinstance(value, dict):
            return {str(key): relative(item) for key, item in value.items()}
        return [relative(item) for item in value] if isinstance(value, (list, tuple)) else value

    world = node.world
    # 本文は時刻を含み、会話が受け取る内容は項目で決まる。 pyfltr: allow-comment(判断の理由)
    raw["wake_attempts"] = [
        ({**attempt, "text": attempt["text"] is None}, ident in world.rows)
        for ident, attempt in node.state.wake_attempts.items()
    ]
    doubted = sorted(_doubted(node))
    sessions = {
        key: (item.role, item.status, item.turn, item.payg, _resets(item, world.now)) for key, item in world.sessions.items()
    }
    rows = [(entry["seq"], entry["row"]) for entry in world.entries]
    undelivered = {
        run: end
        for run, end in world.commands.items()
        if end not in ("nothing", "deferred") and f"periodic-{run}" not in world.received_items
    }
    text = json.dumps(
        [
            relative(raw),
            sessions,
            world.keys,
            world.payg_requests,
            world.replacing,
            sorted(world.hidden),
            rows,
            sorted(world.delivered),
            sorted(world.wake_deliveries.items()),
            doubted,
            world.overlapping_wake,
            world.conflicting_launch,
            world.replaced_resumed,
            world.wrong_audit_payg,
            world.other_candidate,
            world.waiting,
            sorted(world.refused),
            relative([list(stop) for stop in world.stops if stop.until > world.now]),
            world.claude_back,
            relative(world.claude_unchecked_since),
            world.kept_recovered_wait,
            relative(world.periodic_done),
            undelivered,
            world.overlapping_command,
            relative(world.vacancy_failing_since),
            world.closed_unrecovered,
            world.unadopted(),
            world.relaunched,
        ],
        sort_keys=True,
        default=str,
    )
    text = re.sub(r"unconfirmed-[0-9a-f]{12}", "unconfirmed", text)
    return re.sub(r"(?<=queue-)\d+", lambda found: str(int(found[0]) - round(world.now)), text)


def _resets(session: Session, now: float) -> tuple[bool, int] | None:
    if session.quota is None:
        return None
    return session.quota.waits, round((session.quota.resets() or now) - now)
