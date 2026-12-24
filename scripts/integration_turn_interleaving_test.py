"""統合の順番の有界の網羅検査。

列の読み書きはファイルロックの内側で1回ずつ終わるため、3レーンの操作を1手順とし、列をメモリーに置いて、届く状態を全て調べ、
`.claude/skills/lane-allocation-interleavings/SKILL.md`の性質11から13を確かめる。 pyfltr: allow-comment
"""

import collections
import contextlib
import json
import pathlib
import time
from typing import Any, Literal

import integration_turn
import pytest
from agent_toolkit._testing import interleaving_mutants

_MUTANT = interleaving_mutants.selected(
    "INTEGRATION_TURN_INTERLEAVINGS_MUTANT", ("dead-worker-keeps-turn", "newcomer-goes-first", "fix-keeps-turn")
)
_Status = Literal["idle", "waiting", "holding", "integrated", "dead"]
_NAMES = ("lane-01", "lane-02", "lane-03")
_ACTIVE = ("idle", "waiting", "holding")
_REQUIRED = ("enter", "integrate", "fail", "block", "fix", "die", "waiting", "holding", "保持と待ちの同時")
"""性質を確かめるために必ず届くべき操作と状態。届かない検査は、実装が壊れても成功し続ける。  pyfltr: allow-comment"""


class _World:
    """1つの状態から1手順を進める。担当・統合先・報告の状態は、実装が読む判定の結果で表す。  pyfltr: allow-comment"""

    def __init__(self, root: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.statuses: dict[str, _Status] = {}
        self.retried: frozenset[str] = frozenset()
        self.blocked: frozenset[str] = frozenset()
        self.fixed: frozenset[str] = frozenset()
        self.order: tuple[str, ...] = ()
        self.lanes = {}
        for name in _NAMES:
            (root / name).mkdir()
            record = root / f"{name}.json"
            record.write_text(json.dumps({"lane_started_at": "t", "worktree": str(root / name)}), encoding="utf-8")
            self.lanes[name] = integration_turn.Lane(record, root / "repo", "main", "t")
        self.state: dict[str, list[dict[str, Any]]] = {}
        monkeypatch.setattr(integration_turn, "_state", lambda _lane: contextlib.nullcontext(self.state))
        monkeypatch.setattr(
            integration_turn.lane_records, "is_ancestor", lambda _tree, head, _target: self.statuses[head] == "integrated"
        )
        monkeypatch.setattr(integration_turn, "_blocked_after", lambda path, _joined: path.stem in self.blocked)
        monkeypatch.setattr(integration_turn, "_fixed_after", lambda worktree, _head: worktree.name in self.fixed)
        monkeypatch.setattr(integration_turn, "recorded_processes", lambda _ticket: ())
        monkeypatch.setattr(
            integration_turn.lane_workers, "is_working", lambda lane: self.statuses[lane.record_path.stem] in _ACTIVE
        )

    def restore(self, state: tuple[Any, ...]) -> None:
        queue, statuses, self.retried, self.blocked, self.fixed, self.order = state
        self.statuses = dict(statuses)
        self.state = {"history": []}
        self.state["queue"] = [
            {"record": str(self.lanes[name].record_path), "started": "t", "head": name, "joined_at": 0.0, "turn_at": None}
            for name in queue
        ]

    def snapshot(self) -> tuple[Any, ...]:
        names = tuple(pathlib.Path(ticket["record"]).stem for ticket in self.state["queue"])
        return names, tuple(sorted(self.statuses.items())), self.retried, self.blocked, self.fixed, self.order

    def operations(self) -> list[tuple[str, str]]:
        found = []
        for name, status in self.statuses.items():
            if status in ("idle", "waiting"):
                found.append(("enter", name))
            if status == "holding":
                found.append(("integrate", name))
                if name not in self.retried:
                    found += [("fail", name), ("block", name), ("fix", name)]
            if status in _ACTIVE:
                found.append(("die", name))
        return found

    def apply(self, operation: str, name: str) -> list[str]:
        if operation == "enter":
            return self._enter(name)
        if operation == "integrate":
            self.statuses[name] = "integrated"
        elif operation == "die":
            self.statuses[name] = "dead"
        else:
            # 直した後に並び直すのは1回までとし、状態の数を有限にする。  pyfltr: allow-comment
            self.retried |= {name}
            self.statuses[name] = "idle"
            if operation == "fail":
                integration_turn.leave(self.lanes[name], "CIの失敗")
            elif operation == "block":
                self.blocked |= {name}
            else:
                self.fixed |= {name}
        self.order = tuple(other for other in self.order if other != name)
        return []

    def _enter(self, name: str) -> list[str]:
        ahead = integration_turn.enter(self.lanes[name], name)
        # 並び直した後の順番待ちは、前の`blocked`の報告と直しより新しい。  pyfltr: allow-comment
        self.blocked -= {name}
        self.fixed -= {name}
        if name not in self.order:
            self.order += (name,)
        if ahead:
            self.statuses[name] = "waiting"
            return []
        holders = [other for other in _NAMES if other != name and self.statuses[other] == "holding"]
        self.statuses[name] = "holding"
        found = [f"性質11: {holders[0]}が順番を持つ間に、別のレーンが順番を得た"] if holders else []
        if self.order[0] != name:
            found.append("性質12: 先に並んだレーンより前に順番を得た")
        return found

    def stuck(self) -> bool:
        """順番を持つレーンがないのに、先頭の待ちが順番を得られないかを返す。  pyfltr: allow-comment"""
        waiting = [name for name in self.order if self.statuses[name] == "waiting"]
        if not waiting or "holding" in self.statuses.values():
            return False
        return integration_turn.enter(self.lanes[waiting[0]], waiting[0]) != 0


def _mutate(monkeypatch: pytest.MonkeyPatch) -> None:
    if _MUTANT == "dead-worker-keeps-turn":
        interleaving_mutants.replace(
            monkeypatch, integration_turn.lane_workers, "is_working", _MUTANT, lambda _real: lambda _lane: True
        )
    elif _MUTANT == "fix-keeps-turn":
        interleaving_mutants.replace(
            monkeypatch, integration_turn, "_fixed_after", _MUTANT, lambda _real: lambda _worktree, _head: False
        )
    elif _MUTANT == "newcomer-goes-first":
        interleaving_mutants.replace(monkeypatch, integration_turn, "enter", _MUTANT, lambda real: lambda *a: real(*a) and 0)


@pytest.mark.cpu_limit(6.0, reason="3レーンの全ての状態で、順番の判定を実行する")
def test_every_order_keeps_one_lane_at_a_time(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(tmp_path, monkeypatch)
    _mutate(monkeypatch)
    initial: tuple[Any, ...] = ((), tuple((name, "idle") for name in _NAMES), frozenset(), frozenset(), frozenset(), ())
    started = time.perf_counter()
    seen = {initial}
    pending: collections.deque[tuple[tuple[Any, ...], tuple[str, ...]]] = collections.deque([(initial, ())])
    violations: dict[str, tuple[str, ...]] = {}
    steps = 0
    reached: collections.Counter[str] = collections.Counter()
    while pending:
        state, path = pending.popleft()
        statuses = set(dict(state[1]).values())
        reached.update(statuses & {"waiting", "holding"})
        reached["保持と待ちの同時"] += {"waiting", "holding"} <= statuses
        world.restore(state)
        if world.stuck():
            violations.setdefault("性質13: 順番を持つレーンがないのに、待つレーンが順番を得られない", path)
        world.restore(state)
        for operation, name in world.operations():
            world.restore(state)
            steps += 1
            reached[operation] += 1
            trace = (*path, f"{name}:{operation}")
            for violation in world.apply(operation, name):
                violations.setdefault(violation, trace)
            if (following := world.snapshot()) not in seen:
                seen.add(following)
                pending.append((following, trace))
    print(f"統合の順番: 状態{len(seen)}、手順{steps}、{time.perf_counter() - started:.1f}秒、違反: {violations or 'なし'}")
    print("到達: " + "、".join(f"{name} {reached[name]}" for name in _REQUIRED))
    assert not violations, "\n".join(f"{name}: {' → '.join(path)}" for name, path in violations.items())
    assert all(reached[name] for name in _REQUIRED), f"届かなかった操作か状態がある: {dict(reached)}"
