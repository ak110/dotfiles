"""列の担当が2人に重なった時の、「入れる」（`lane_merge_queue.land`）の有界の網羅検査。

実際の`land`を、統合先・WI・検証をメモリーに置いて動かし、読み書きの直前で止めて全ての順序を列挙する。
2人の担当AとBが同じ列の別々の候補を入れ、ユーザーUがWIを取り消し、Aは統合先を進めた直後に止まることがある。
最後に、次の担当が残った変更の採用を終える。
性質と範囲は`.claude/skills/lane-allocation-interleavings/SKILL.md`「マージキュー」にある。  pyfltr: allow-comment
"""

import contextlib
import pathlib
from typing import Any

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import lane_merge_queue, lane_records, merge_queue_settings, publisher_gate
from agent_toolkit._atk.wi import deferred_merge, entries
from agent_toolkit._testing import interleaving_mutants

_MUTANT = interleaving_mutants.selected(
    "AGENT_TOOLKIT_MERGE_QUEUE_INTERLEAVINGS_MUTANT", ("push-without-lease", "skip-reread", "adopt-before-check")
)
_BASE = "base"
_CHANGES = {"x": "X.md", "y": "Y.md"}
"""枝（先端も同じ名前で表す）と、そのWI。  pyfltr: allow-comment"""


class _Killed(BaseException):
    """担当のプロセスが止まったことを表す。  pyfltr: allow-comment"""


class _World:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.contents = {_BASE: frozenset[str]()}
        """commitと、それが含む変更。  pyfltr: allow-comment"""
        self.develop = _BASE
        self.wis = dict.fromkeys(_CHANGES.values(), "inbox")
        self.fetched: dict[str, str] = {}
        self.passed: set[str] = set()
        self.canceled_unverified = False
        self.killed = False
        self.violations: list[str] = []

    def git(self, tree: pathlib.Path, *argv: str) -> str:
        actor = tree.name
        if argv[0] == "fetch":
            modelcheck.step("develop", write=False, label="fetch")
            self.fetched[actor] = self.develop
        elif argv == ("rev-parse", "FETCH_HEAD"):
            return self.fetched[actor]
        elif argv == ("rev-parse", "HEAD"):
            return actor
        elif argv[0] == "push":
            modelcheck.step("develop", write=True, label="push")
            lease, target = argv[2].rpartition(":")[2], argv[4].partition(":")[0]
            if self.develop != lease:
                raise ValueError("統合先が進んだため断られた")
            self._move(target)
        return ""

    def _move(self, target: str) -> None:
        if target not in self.passed:
            self.violations.append(f"性質11: 検証に合格していない候補{target}が入った")
        if self.contents[self.develop] - self.contents[target]:
            self.violations.append("性質12: 入っていた変更が統合先から消えた")
        if self.canceled_unverified and "x" in self.contents[target]:
            self.violations.append("性質13: 検証の間に取り消した変更が入った")
        self.develop = target

    def queue(self, _tree: pathlib.Path, _branch: str) -> lane_merge_queue.Queue:
        modelcheck.step("develop", write=False, label="queue:develop")
        base = self.develop
        modelcheck.step("wis", write=False, label="queue:wis")
        rows: list[lane_merge_queue.Entry] = [
            {
                "branch": name,
                "head": name,
                "wis": [wi],
                "priority": "normal",
                "revert": False,
                "since": wi,
                "returns": 0,
                "landed": name in self.contents[base],
            }
            for name, wi in _CHANGES.items()
            if self.wis[wi] == "inbox"
        ]
        return {"base": base, "entries": rows, "unfit": [], "waiting": []}

    def verify(self, tree: pathlib.Path, _argv: list[str], candidate: str) -> None:
        if tree.name == "bad":
            raise ValueError("不合格")
        modelcheck.step("wis", write=False, label="verify:end")
        self.passed.add(candidate)

    def adopt(self, _notes: pathlib.Path, *, filenames: list[str], **_values: Any) -> None:
        modelcheck.step("wis", write=True, label="adopt")
        if any(self.wis[name] != "inbox" for name in filenames):
            raise ValueError("WIの状態が変わった")
        for branch, name in _CHANGES.items():
            if name in filenames:
                if branch not in self.contents[self.develop]:
                    self.violations.append(f"性質14: 入っていない{name}を採用した")
                self.wis[name] = "adopted"

    def cancel(self) -> None:
        """検証の間に取り消す。検証を終えた後の列の読み直しより後の取り消しは、間に合わなくてよい。  pyfltr: allow-comment"""
        modelcheck.step("wis", write=True, label="cancel")
        if self.wis["X.md"] == "inbox" and "x" not in self.contents[self.develop]:
            self.wis["X.md"] = "hold"
            self.canceled_unverified = "A" not in self.passed

    def land(self, tree: pathlib.Path, chosen: list[str]) -> None:
        with contextlib.suppress(ValueError, RuntimeError):
            lane_merge_queue.land(tree, "main", base=_BASE, chosen=chosen)


def _install(monkeypatch: pytest.MonkeyPatch, world: _World, *, kill: bool) -> None:
    monkeypatch.setattr(lane_records, "git", world.git)
    monkeypatch.setattr(
        lane_records, "is_ancestor", lambda _tree, head, tip: world.contents.get(head, {head}) <= world.contents[tip]
    )
    monkeypatch.setattr(lane_merge_queue, "queue", world.queue)
    monkeypatch.setattr(lane_merge_queue, "verify", world.verify)
    monkeypatch.setattr(lane_merge_queue, "transition_entries", world.adopt)
    monkeypatch.setattr(lane_merge_queue, "_repository", lambda _tree: "repo")
    monkeypatch.setattr(
        lane_merge_queue, "settings", lambda _tree, _commit: merge_queue_settings.Settings(["check"], "guide.md")
    )
    # 候補の形と中身の検査は、実Gitを使う`lane_merge_queue_test.py`で確かめる。  # pyfltr: allow-comment
    for name in ("_verify_merges", "_verify_wis"):
        monkeypatch.setattr(lane_merge_queue, name, lambda *_values: None)
    for name in ("_delete_branch", "_advance_checkout"):
        monkeypatch.setattr(lane_merge_queue, name, lambda *_values: None)
    monkeypatch.setattr(publisher_gate, "require_publisher", lambda _repository: None)
    monkeypatch.setattr(entries, "entry_path", lambda _notes, _name: pathlib.Path(__file__))
    monkeypatch.setattr(deferred_merge, "observation_only", lambda _text: False)
    if kill:
        settle = lane_merge_queue._settle

        def stopped(tree: pathlib.Path, *values: Any) -> dict[str, Any]:
            if tree.name == "A" and not world.killed:
                world.killed = True
                raise _Killed
            return settle(tree, *values)

        monkeypatch.setattr(lane_merge_queue, "_settle", stopped)


def _mutate(monkeypatch: pytest.MonkeyPatch, world: _World) -> None:
    if _MUTANT == "push-without-lease":

        def without_lease(git: Any) -> Any:
            def run(tree: pathlib.Path, *argv: str) -> str:
                if argv[0] == "push":
                    modelcheck.step("develop", write=True, label="push")
                    world._move(argv[4].partition(":")[0])
                    return ""
                return git(tree, *argv)

            return run

        interleaving_mutants.replace(monkeypatch, lane_records, "git", _MUTANT, without_lease)
    elif _MUTANT == "skip-reread":
        interleaving_mutants.replace(
            monkeypatch,
            lane_merge_queue,
            "_chosen",
            _MUTANT,
            lambda _real: (
                lambda current, chosen: [{**item, "landed": False} for item in _all_entries(world) if item["branch"] in chosen]
            ),
        )
    elif _MUTANT == "adopt-before-check":
        interleaving_mutants.replace(
            monkeypatch,
            lane_merge_queue,
            "verify",
            _MUTANT,
            lambda real: (
                lambda tree, argv, candidate: (
                    world.adopt(tree, filenames=[_CHANGES[name] for name in world.contents[candidate]]),
                    real(tree, argv, candidate),
                )
            ),
        )


def _all_entries(_world: _World) -> list[lane_merge_queue.Entry]:
    return [
        {
            "branch": name,
            "head": name,
            "wis": [wi],
            "priority": "normal",
            "revert": False,
            "since": wi,
            "returns": 0,
            "landed": False,
        }
        for name, wi in _CHANGES.items()
    ]


@pytest.mark.parametrize(
    "second, cancel, kill",
    [(("x", "y"), False, False), (("y",), False, False), (("y",), True, False), (("x", "y"), False, True)],
    ids=["same-changes", "other-change", "canceled", "killed-after-push"],
)
def test_two_workers_never_lose_or_repeat_a_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, second: tuple[str, ...], *, cancel: bool, kill: bool
) -> None:
    world = _World()
    _install(monkeypatch, world, kill=kill)
    _mutate(monkeypatch, world)

    def setup() -> None:
        world.reset()
        world.contents |= {"A": frozenset({"x"}), "B": frozenset(second)}

    actors = {"A": lambda: world.land(tmp_path / "A", ["x"]), "B": lambda: world.land(tmp_path / "B", list(second))}
    if cancel:
        actors["U"] = world.cancel
    explorer = modelcheck.ThreadExplorer(actors, setup, count_equivalent=False)
    violations: dict[str, str] = {}
    results: dict[tuple[str, ...], int] = {}
    for run in explorer:
        if run.equivalent:
            continue
        errors = [repr(error) for error in run.exceptions.values() if not isinstance(error, _Killed)]
        found = [*world.violations, *errors, *(["停止: 待ち続けた"] if run.deadlock else [])]
        world.violations = []
        landed = sorted(world.contents[world.develop])
        if left := [name for name in landed if world.wis[_CHANGES[name]] == "inbox"]:
            world.land(tmp_path / "next", left)
        states = tuple(f"{name}={state}{'+' if name[0].lower() in landed else ''}" for name, state in world.wis.items())
        results[states] = results.get(states, 0) + 1
        # pushの直前の読み直しより後の取り消しは間に合わず、変更だけが入る。取り消したWIは採用しない。  # pyfltr: allow-comment
        if any((world.wis[wi] == "adopted") != (name in landed and world.wis[wi] != "hold") for name, wi in _CHANGES.items()):
            found.append("性質14: 入った変更とWIの採用が一致しない")
        if not landed:
            found.append("性質15: 入れられる変更があるのに、誰も入れなかった")
        for violation in [*found, *world.violations]:
            violations.setdefault(violation, " → ".join(f"{step.actor}:{step.label}" for step in run.steps))
    print(f"マージキュー: 順序{explorer.runs - explorer.equivalent_runs}、結果{results}、違反: {violations or 'なし'}")
    assert explorer.outcome is modelcheck.Outcome.EXHAUSTIVE
    assert not violations, "\n".join(f"{name}: {path}" for name, path in violations.items())
