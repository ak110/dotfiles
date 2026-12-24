"""スーパーバイザーの点検を、外部の操作の結果・出来事・時間の経過の全ての組で進める探索と、到達した状態の判定。

性質と範囲は`.claude/skills/process-loop-supervisor-interleavings/SKILL.md`にある。

pyfltr: allow-comment
"""

from __future__ import annotations

import copy
import dataclasses
import json
import pathlib
import re
from collections.abc import Callable, Iterator
from typing import Any

from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_payg, supervisor_records
from agent_toolkit._atk.loop.supervisor_lines import item_line
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._testing.supervisor_world_support import NOW, Choices, Session, Supervisor, World, events

ADVANCES = (30.0, sv.USAGE_LIMIT_WAIT_SECONDS + 1.0, supervisor_records.AUDIT_INTERVAL_SECONDS + 1.0)
RECOVERY_STEP = 300.0
RECOVERY_STEPS = 48
"""環境が回復してから4時間以内に、動くオーケストレーターへ全ての項目が届くことを求める。  pyfltr: allow-comment"""


@dataclasses.dataclass
class Node:
    state: supervisor_records.State
    world: World
    trace: tuple[str, ...]
    deviations: int = 0
    """起こした出来事と、成功以外を選んだ外部の操作の数。  pyfltr: allow-comment"""


class Explorer:
    def __init__(self, directory: pathlib.Path) -> None:
        self.supervisor = Supervisor(directory, World())
        self.directory = directory
        self.violations: dict[str, tuple[str, ...]] = {}
        self.outcomes: dict[str, int] = {}
        self.steps = 0

    def step(self, node: Node) -> sv.Outcome:
        """`node`の状態と世界をその場で1回進める。  pyfltr: allow-comment"""
        self.steps += 1
        self.supervisor.state = node.state
        self.supervisor.ops = node.world
        node.world.supervisor_id = node.state.supervisor_id
        node.world.state = node.state
        node.world.draining = drain.read(self.directory) is not None
        # 点検の間隔を空けるための手元の記録は状態の外にあり、枝の間で混ざる。毎回確かめる側に寄せる。  # pyfltr: allow-comment
        self.supervisor._payg_checked_at = float("-inf")  # noqa: SLF001
        self.supervisor._recovery_checked_at = float("-inf")  # noqa: SLF001
        waits = node.world.claude_waits()
        outcome = self.supervisor.step(node.world.now, "gen")
        node.state = node.world.state = self.supervisor.state
        node.world.note_claude_wait(waits)
        return outcome

    def branches(
        self, node: Node, advance: float, event: str, *, limit: int | None = None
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
            outcome = self.step(child)
            child.world.choices = None
            results = ", ".join(label for label, _, _ in choices.taken) or "外部の操作なし"
            child.trace = (*node.trace, f"{advance:.0f}秒後、{event}: {results}")
            for label, _, _ in choices.taken:
                kind = label.split()[0].split(":")[0] + "=" + label.rpartition("=")[2]
                self.outcomes[kind] = self.outcomes.get(kind, 0) + 1
            child.deviations += (event != "なし") + sum(index > 0 for _, index, _ in choices.taken)
            if limit is None or child.deviations < limit:
                prefixes.extend(choices.alternatives())
            yield child, outcome, choices

    def violate(self, name: str, node: Node) -> None:
        current = self.violations.get(name)
        if current is None or len(node.trace) < len(current):
            self.violations[name] = node.trace

    def judge(self, node: Node) -> None:
        st, world = node.state, node.world
        if sv.STEP in st.failure_streaks:
            self.violate("性質1: 点検が想定外の例外を出した", node)
        unresolved = {world.keys.get(key) for key in (f"orchestrator:{st.launch_attempt}", f"audit:{st.audit_attempt}")}
        for session_id, session in world.sessions.items():
            if session.status is not None and session_id not in {st.orchestrator, st.audit_session} | unresolved:
                paused = session.role == "orchestrator" and st.failure_pause_until is not None
                if not paused:
                    self.violate(f"性質2: 誰も持たない{session.role}の会話が残った", node)
        # 起動の結果が未確定の会話は、確定した時に項目から除く。  # pyfltr: allow-comment
        if any(item.get("session") in world.sessions.keys() - unresolved for item in st.pending if "unconfirmed" not in item):
            self.violate("性質3: オーケストレーターか監査役の終了を担当の項目にした", node)
        ended = {entry["row"]["session_id"] for entry in world.entries if entry["seq"] <= st.ingested}
        if st.audit_session in ended and not st.audit_ended:
            self.violate("性質4: 監査役の終了を受け取らなかった", node)
        # 渡ったか確かめられない伝言の項目は、その知らせがオーケストレーターへ届くまで残る。  # pyfltr: allow-comment
        doubted = world.told("\n".join(item_line(item) for item in st.pending if "unconfirmed" in item))
        worker_ends = {f"end-{entry['seq']}" for entry in world.entries if entry["row"]["session_id"] == "worker"}
        if (
            "worker" in ended - world.delivered
            and not any(item.get("session") == "worker" for item in st.pending)
            and not worker_ends & doubted
        ):
            self.violate("性質5: 担当の終了が失われた", node)

        # 待つ上限（`usage_limit_until`）は、従量課金より解除の待ちを優先する仕様のため含めない。  # pyfltr: allow-comment
        if st.launch_wait_until is not None and st.launch_wait_until > world.now and supervisor_payg.usable(st, world.now):
            self.violate("性質8: 従量課金で起動できるのに、使える候補が無いとして待った", node)

        if st.launch_wait_until is not None and st.launch_wait_candidates == [] and world.other_candidate:
            self.violate("性質12: 他エンジンの候補が復帰しても起動を試さなかった", node)

        since = world.claude_unchecked_since
        unchecked = since is not None and world.now - since >= supervisor_payg.CHECK_SECONDS
        if (world.claude_back and unchecked) or world.kept_recovered_wait:
            self.violate("性質18: Claudeの枠が回復しても、除外と起動の待ちを終えなかった", node)

        if world.overlapping_wake or any(count > 1 for count in world.wake_deliveries.values()):
            self.violate("性質9: 同じ項目を2回渡した、又は前の伝言が渡る前に次の伝言を足した", node)
        if world.conflicting_launch:
            self.violate("性質10: 前任を破棄する前に、別の担当を後任として起動した", node)
        if world.replaced_resumed:
            self.violate("性質19: 利用上限の解除で再開した前任を、交代で止めた", node)
        if world.wrong_audit_payg:
            self.violate("性質11: 監査役の起動の従量課金の指定が、その時点の判定と一致しない", node)
        items = {item["id"] for item in st.pending} | doubted
        made = {f"periodic-{run}" for run in world.commands} & (items | world.received_items)
        if world.overlapping_command or made - world.owed_items() or world.owed_items() - made:
            self.violate("性質13: コマンドを重ねて動かした、渡すと決まった結果を失った、又は不要な結果を渡した", node)

    def _probe_stop(self, node: Node) -> None:
        """停止要求を置いて次の点検を行う。モデルのturnが進む間と、1回目の照会の失敗だけは続けてよい。  pyfltr: allow-comment"""
        stop = self.directory / "stop.json"
        prefixes: list[tuple[int, ...]] = [()]
        while prefixes:
            child = copy.deepcopy(node)
            child.world.now += ADVANCES[0]
            child.world.choices = choices = Choices(prefixes.pop())
            first_unreachable = sv.INFO not in child.state.failure_streaks
            stop.write_text("{}", encoding="utf-8")
            outcome = self.step(child)
            prefixes.extend(choices.alternatives())
            session = child.world.sessions.get(child.state.orchestrator or "")
            in_turn = session is not None and session.status == "running" and session.quota is None
            unreachable = any(label == "info=unreachable" for label, _, _ in choices.taken) and first_unreachable
            if outcome != "stop" and not in_turn and not unreachable:
                child.trace = (*node.trace, "停止要求: " + ", ".join(label for label, _, _ in choices.taken))
                self.violate("性質6: 停止要求に従わなかった", child)
        stop.unlink(missing_ok=True)

    def probe_recovery(self, node: Node) -> None:
        """以後の外部の操作が全て成功し、動く会話のturnが毎回終わる時、期限内に届け終えること。  pyfltr: allow-comment"""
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
        self.violate("性質7: 環境が回復しても、オーケストレーターへ項目が届かなかった", child)

    def _probe_handoff_recovery(self, node: Node) -> None:
        """渡るのを待つ伝言を抱えたまま交代した時、残る伝言を後任へ届け終えること。  pyfltr: allow-comment"""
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
        self.violate("性質7: 交代の後に、残る伝言の項目が後任へ届かなかった", child)

    def probe_all(self, node: Node) -> None:
        self._probe_stop(node)
        self.probe_recovery(node)
        self._probe_handoff_recovery(node)

    def explore(self, depth: int, deviations: int, probe: Callable[[Node], None] | None = None) -> int:
        """点検`depth`回までの列のうち、出来事と失敗が合わせて`deviations`個以内のものを全て調べる。

        到達した状態ごとに`probe`（既定は停止要求・回復・交代）を行う。  pyfltr: allow-comment
        """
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
                        for child, _outcome, _choices in self.branches(node, advance, event, limit=deviations):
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
    """同じ振る舞いをする状態を1つにまとめる鍵。時刻は今からの差にし、履歴の表示だけに使う値を除く。  pyfltr: allow-comment"""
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
    # 後の点検を変えるのは、今の待ちを記録し終えたかだけである。  # pyfltr: allow-comment
    session = node.world.sessions.get(node.state.orchestrator or "")
    quota = None if session is None else session.quota
    raw["usage_wait_seen"] = (
        session is not None
        and quota is not None
        and node.state.usage_wait_seen
        == [
            node.state.generation,
            f"{session.conversation}-{session.turn}",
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
    # 本文は時刻を含み、会話が受け取る内容は項目で決まる。  # pyfltr: allow-comment
    raw["wake_attempts"] = [
        ({**attempt, "text": attempt["text"] is None}, ident in world.rows)
        for ident, attempt in node.state.wake_attempts.items()
    ]
    doubted = sorted(world.told("\n".join(item_line(item) for item in node.state.pending if "unconfirmed" in item)))
    sessions = {
        key: (item.role, item.status, item.turn, item.payg, _resets(item, world.now)) for key, item in world.sessions.items()
    }
    rows = [(entry["seq"], entry["row"]) for entry in world.entries]
    undelivered = {
        run: end for run, end in world.commands.items() if end != "nothing" and f"periodic-{run}" not in world.received_items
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
            world.claude_back,
            relative(world.claude_unchecked_since),
            world.kept_recovered_wait,
            relative(world.periodic_done),
            undelivered,
            world.overlapping_command,
        ],
        sort_keys=True,
        default=str,
    )
    # 実行と項目の識別子は、起動の時刻を含む。  # pyfltr: allow-comment
    text = re.sub(r"unconfirmed-[0-9a-f]{12}", "unconfirmed", text)
    return re.sub(r"(?<=queue-)\d+", lambda found: str(int(found[0]) - round(world.now)), text)


def _resets(session: Session, now: float) -> tuple[bool, int] | None:
    if session.quota is None:
        return None
    return session.quota.waits, round((session.quota.resets() or now) - now)
