import contextlib
import pathlib
from typing import Any

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import lane_merge_queue, lane_records, merge_queue_settings, publisher_gate
from agent_toolkit._atk.wi import entries
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property, completed

_BASE = "base"
_CHANGES = {"x": "X.md", "y": "Y.md"}


class _Killed(BaseException):
    pass


_VERIFIED_ONLY = Property(
    "検証に合格した変更だけを入れる",
    "検証に合格した候補だけが統合先へ入る",
    "壊れた変更が`develop`に入る",
)
_NOT_LOST = Property(
    "入った変更を消さない",
    "統合先に入った変更は、別の担当の「入れる」で消えない",
    "公開前の変更が失われる",
)
_CANCELED_OUT = Property(
    "取り消した変更を入れない",
    "検証の間に取り消した変更は入らない",
    "ユーザーが止めた変更が公開される",
)
_ADOPTED_ONCE = Property(
    "入った変更だけを1回採用する",
    "採用になるのは入った変更のWIだけで、1回だけである。担当がプッシュの直後に止まっても、次の担当が採用を終える",
    "入っていない変更が採用済みと記録されるか、入った変更のWIが残り続ける",
)


class _World:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.contents = {_BASE: frozenset[str]()}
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
            self.violations.append(_VERIFIED_ONLY.violated(f"検証に合格していない候補{target}が入った"))
        if self.contents[self.develop] - self.contents[target]:
            self.violations.append(_NOT_LOST.violated("入っていた変更が統合先から消えた"))
        if self.canceled_unverified and "x" in self.contents[target]:
            self.violations.append(_CANCELED_OUT.violated("検証の間に取り消した変更が入った"))
        self.develop = target

    def queue(self, _tree: pathlib.Path, branch: str) -> lane_merge_queue.Queue:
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
        return {"target_branch": branch, "base": base, "entries": rows, "unfit": [], "waiting": []}

    def verify(self, tree: pathlib.Path, _argv: list[str], candidate: str, **_options: Any) -> None:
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
                    self.violations.append(_ADOPTED_ONCE.violated(f"入っていない{name}を採用した"))
                self.wis[name] = "adopted"

    def cancel(self) -> None:
        """検証を終えた後のマージキューの読み直しより後の取り消しは、間に合わなくてよい。 pyfltr: allow-comment(判断の理由)"""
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
    monkeypatch.setattr(lane_merge_queue, "_read", lambda *_values: dict.fromkeys(_CHANGES))
    monkeypatch.setattr(lane_merge_queue, "verify", world.verify)
    monkeypatch.setattr(lane_merge_queue, "transition_entries", world.adopt)
    monkeypatch.setattr(lane_merge_queue, "_repository", lambda _tree: "repo")
    monkeypatch.setattr(
        lane_merge_queue, "settings", lambda _tree, _commit: merge_queue_settings.Settings(["check"], "guide.md")
    )
    for name in ("_verify_merges", "_verify_wis"):
        monkeypatch.setattr(lane_merge_queue, name, lambda *_values: None)
    for name in ("_delete_branch", "_advance_checkout"):
        monkeypatch.setattr(lane_merge_queue, name, lambda *_values: None)
    monkeypatch.setattr(publisher_gate, "require_publisher", lambda _repository: None)
    monkeypatch.setattr(entries, "entry_path", lambda _notes, _name: pathlib.Path(__file__))
    if kill:
        settle = lane_merge_queue._settle

        def stopped(tree: pathlib.Path, *values: Any) -> dict[str, Any]:
            if tree.name == "A" and not world.killed:
                world.killed = True
                raise _Killed
            return settle(tree, *values)

        monkeypatch.setattr(lane_merge_queue, "_settle", stopped)


def _without_lease(git: Any) -> Any:
    def run(tree: pathlib.Path, *argv: str) -> str:
        if argv[0] == "push":
            modelcheck.step("develop", write=True, label="push")
            git.__self__._move(argv[4].partition(":")[0])
            return ""
        return git(tree, *argv)

    return run


def _adopt_first(verify: Any) -> Any:
    def run(tree: pathlib.Path, argv: list[str], candidate: str, **options: Any) -> None:
        world = verify.__self__
        world.adopt(tree, filenames=[_CHANGES[name] for name in world.contents[candidate]])
        verify(tree, argv, candidate, **options)

    return run


def _all_entries() -> list[lane_merge_queue.Entry]:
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


MUTANTS = Mutants(
    "AGENT_TOOLKIT_MERGE_QUEUE_INTERLEAVINGS_MUTANT",
    (
        Mutant(
            "push-without-lease",
            "統合先が候補を作った時のままかを確かめずにプッシュする。",
            _NOT_LOST,
            (Swap(lane_records, "git", _without_lease),),
            ("test_two_workers_never_lose_or_repeat_a_change[other-change]",),
            detail="入っていた変更が統合先から消えた",
        ),
        Mutant(
            "skip-reread",
            "検証の後にマージキューを読み直した結果を使わない。",
            _CANCELED_OUT,
            (
                Swap(
                    lane_merge_queue,
                    "_chosen",
                    lambda _real: lambda _current, chosen: [item for item in _all_entries() if item["branch"] in chosen],
                ),
            ),
            ("test_two_workers_never_lose_or_repeat_a_change[canceled]",),
            detail="検証の間に取り消した変更が入った",
        ),
        Mutant(
            "adopt-before-check",
            "検証の前に採用する。",
            _ADOPTED_ONCE,
            (Swap(lane_merge_queue, "verify", _adopt_first),),
            ("test_two_workers_never_lose_or_repeat_a_change[same-changes]",),
            detail="入っていないX.mdを採用した",
        ),
    ),
)


_PROGRESSES = Property(
    "取り込める変更を入れる",
    "取り込める変更があれば、どれかは入る",
    "マージキューが進まなくなる",
)
_STOPS = Property(
    "どの担当も止まらない",
    "どの順序でも、すべての担当とユーザーの取り消しが、想定外の例外も待ち続けもなく終わる",
    "マージキューが進まなくなる",
)


@pytest.mark.parametrize(
    "second, cancel, kill",
    [(("x", "y"), False, False), (("y",), False, False), (("y",), True, False), (("x", "y"), False, True)],
    ids=["same-changes", "other-change", "canceled", "killed-after-push"],
)
def test_two_workers_never_lose_or_repeat_a_change(
    request: pytest.FixtureRequest,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    second: tuple[str, ...],
    *,
    cancel: bool,
    kill: bool,
) -> None:
    world = _World()
    _install(monkeypatch, world, kill=kill)
    MUTANTS.apply(request)

    def setup() -> None:
        world.reset()
        world.contents |= {"A": frozenset({"x"}), "B": frozenset(second)}

    actors = {"A": lambda: world.land(tmp_path / "A", ["x"]), "B": lambda: world.land(tmp_path / "B", list(second))}
    if cancel:
        actors["U"] = world.cancel
    explorer = modelcheck.ThreadExplorer(actors, setup, count_equivalent=False)
    violations: dict[str, str] = {}
    results: dict[tuple[str, ...], int] = {}
    for run in completed(explorer, _STOPS):
        if run.equivalent:
            continue
        errors = [
            _STOPS.violated(f"例外で終わった: {error!r}") for error in run.exceptions.values() if not isinstance(error, _Killed)
        ]
        found = [*world.violations, *errors, *([_STOPS.violated(f"待ち続けた: {run.blocked}")] if run.deadlock else [])]
        world.violations = []
        landed = sorted(world.contents[world.develop])
        if left := [name for name in landed if world.wis[_CHANGES[name]] == "inbox"]:
            world.land(tmp_path / "next", left)
        states = tuple(f"{name}={state}{'+' if name[0].lower() in landed else ''}" for name, state in world.wis.items())
        results[states] = results.get(states, 0) + 1
        # プッシュの直前の読み直しより後の取り消しは間に合わず、変更だけが入る。取り消したWIは採用しない。
        # pyfltr: allow-comment(判断の理由)
        if any((world.wis[wi] == "adopted") != (name in landed and world.wis[wi] != "hold") for name, wi in _CHANGES.items()):
            found.append(_ADOPTED_ONCE.violated("入った変更とWIの採用が一致しない"))
        if not landed:
            found.append(_PROGRESSES.violated("取り込める変更があるのに、誰も取り込まなかった"))
        for violation in [*found, *world.violations]:
            violations.setdefault(violation, " → ".join(f"{step.actor}:{step.label}" for step in run.steps))
    print(f"マージキュー: 順序{explorer.runs - explorer.equivalent_runs}、結果{results}、違反{len(violations)}件")
    assert explorer.outcome is modelcheck.Outcome.EXHAUSTIVE
    assert not violations, "\n".join(f"{name}。順序: {path}" for name, path in violations.items())
