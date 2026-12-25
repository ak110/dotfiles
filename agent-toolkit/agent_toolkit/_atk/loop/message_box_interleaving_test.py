from __future__ import annotations

import dataclasses
import json
import pathlib
import shutil
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import place
from agent_toolkit._atk.git_sync_interleaving_test import STEP_TIMEOUT_SECONDS, pytest_generate_tests  # noqa: F401
from agent_toolkit._atk.loop import message_box, supervisor_inbox, supervisor_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing import git_sync_world_support as frame
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.git_sync_world_support import scheduled_git  # noqa: F401
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property

_MESSAGE = "1800000000000000000-sender-1"
_SUPERVISORS = ("S1", "S2")


@dataclasses.dataclass(frozen=True)
class _Scenario:
    key: str
    name: str
    sent: dict[str, object]
    kept: bool = False

    @property
    def target(self) -> str | None:
        return message_box.target_of(self.sent)


_TARGET = f"msg-{_MESSAGE}"
_SCENARIOS = (
    _Scenario("tell-two-supervisors", "伝言1件と2つのスーパーバイザー", {"text": "lane-02を止める"}),
    _Scenario("release-two-supervisors", "未配達の伝言の取り消しと2つのスーパーバイザー", {"release": _TARGET}),
    _Scenario("addressed-two-supervisors", "宛先のある伝言と2つのスーパーバイザー", {"text": "S2だけ", "to": "user@s2"}),
    _Scenario("keep-two-supervisors", "続けて守る指示と2つのスーパーバイザー", {"text": "指示", "keep": True}, kept=True),
    _Scenario("release-kept-two-supervisors", "続けて守る指示の取り消し", {"release": _TARGET}, kept=True),
    _Scenario("replace-kept-two-supervisors", "続けて守る指示の置き換え", {"text": "指示B", "replaces": _TARGET}, kept=True),
)


class _Repositories:
    def __init__(self, root: pathlib.Path, scenario: _Scenario) -> None:
        self.work = root / "work"
        self._pristine = root / "pristine"
        self.remote = git_repository.init_bare_repository(self.work / "origin.git")
        files = {".gitignore": "plans/.agent-toolkit-plan-create.lock\n"}
        if scenario.target is not None:
            placed = {"text": "lane-01を止める", "at": 0, **({"keep": True} if scenario.kept else {})}
            files[f"{message_box.MESSAGES}/{_MESSAGE}.json"] = json.dumps(placed) + "\n"
        seed = git_repository.init_repository(
            self.work / "seed", initial_branch="main", origin=str(self.remote), files=files, commit_message="base"
        )
        git_repository.run_git(seed, "push", "-u", "origin", "main")
        for clone in ("t", "s1", "s2"):
            git_repository.run_git(self.work, "clone", "--quiet", "--branch", "main", str(self.remote), clone)
        shutil.rmtree(seed)
        shutil.copytree(self.work, self._pristine, symlinks=True)

    def path(self, clone: str) -> pathlib.Path:
        return self.work / clone

    def reset(self) -> None:
        shutil.rmtree(self.work)
        shutil.copytree(self._pristine, self.work, symlinks=True)


@dataclasses.dataclass
class _Verdict:
    trace: list[str]
    outcomes: dict[str, object]
    delivered: dict[str, list[str]]
    violations: list[str]


class _Receiver(supervisor_inbox.Inbox):
    def __init__(self, name: str, notes: pathlib.Path) -> None:  # pylint: disable=super-init-not-called
        self.state = supervisor_records.State(supervisor_id=name)
        self.box = notes
        self.directory = notes.parent
        self.delivered: list[supervisor_records.PendingItem] = []
        self._box_polled_at = None

    def _write_contract(self) -> pathlib.Path:
        return pathlib.Path()

    def poll(self) -> None:
        self._box_polled_at = None
        _HERE.place = place.Place(self.state.supervisor_id.lower(), "user", "Linux")
        self._claim_messages(time.time())
        items, self.state.pending = self.state.pending, []
        self.delivered += items
        self._apply_kept(items, 0)

    def count(self, ident: str) -> int:
        return sum(item["id"] == ident for item in self.delivered)


_HERE = threading.local()


_NOT_LOST = Property(
    "伝言を失わない",
    "送った伝言は、後続の取得の後にremoteにある",
    "`/intervene`の依頼がどのオーケストレーターにも届かない",
)
_SAME_ORDER = Property(
    "印の順序はどの複製でも同じ",
    "印の順序はすべての複製で同じ",
    "ホストごとに配達者の判定が分かれ、二重配達か未配達になる",
)


def _judge(repositories: _Repositories, scenario: _Scenario, run: frame.Run, receivers: dict[str, _Receiver]) -> _Verdict:
    for _ in range(2):
        for receiver in receivers.values():
            receiver.poll()
    remote = git_repository.run_git(repositories.remote, "ls-tree", "-r", "--name-only", "main").stdout.split()
    posted = sorted(pathlib.PurePosixPath(path).stem for path in remote if path.startswith(f"{message_box.MESSAGES}/"))
    violations = []
    expected = 1 if scenario.target is None else 2
    if len(posted) != expected:
        violations.append(_NOT_LOST.violated(f"remoteの伝言が{len(posted)}件（期待{expected}件）"))
    marks = [message_box.read_marks(repositories.path(owner.lower())) for owner in _SUPERVISORS]
    if marks[0] != marks[1]:
        violations.append(_SAME_ORDER.violated(f"2つの複製で印の順序が一致しない: {marks}"))
    sent = next((stem for stem in posted if stem != _MESSAGE), "")
    ident = message_box.ident_of(sent, scenario.sent)
    violations += (
        _kept_violations(ident, scenario, receivers) if scenario.kept else _once_violations(ident, scenario, receivers)
    )
    delivered = {owner: [str(item["id"]) for item in receiver.delivered] for owner, receiver in receivers.items()}
    return _Verdict(list(run.trace), dict(run.outcomes), delivered, violations)


_ONCE = Property(
    "1回限りの伝言は1か所へ1回だけ届く",
    "1回限りの伝言は1つのスーパーバイザーからだけ届き、宛先があればその場所に限る",
    "同じ依頼が2つのオーケストレーターへ届くか、どこにも届かない",
)
_RELEASE_FOLLOWS = Property(
    "取り消しは受け取った場所へ1回届く",
    "1回限りの伝言の取り消しの知らせは、伝言を受け取ったスーパーバイザーへ1回だけ届く。届く前に取り下げた伝言には出さない",
    "依頼を進めている場所へ取り消しが伝わらない",
)


def _once_violations(ident: str, scenario: _Scenario, receivers: dict[str, _Receiver]) -> list[str]:
    counts = {owner: receiver.count(ident) for owner, receiver in receivers.items()}
    if scenario.target is None:
        wanted = {"S2"} if "to" in scenario.sent else set(receivers)
        reached = [owner for owner, count in counts.items() for _ in range(count)]
        if len(reached) == 1 and reached[0] in wanted:
            return []
        return [_ONCE.violated(f"届いた回数か場所が違う: 伝言{ident}が{len(reached)}回、{counts}")]
    originals = {owner: receiver.count(scenario.target) for owner, receiver in receivers.items()}
    if sum(originals.values()) <= 1 and counts == originals:
        return []
    return [
        _RELEASE_FOLLOWS.violated(
            f"取り消しの知らせが、伝言を受け取った場所だけへ1回届いていない: 伝言{originals}、取り消し{counts}"
        )
    ]


_KEPT_EVERYWHERE = Property(
    "続けて守る指示は全部の場所に残る",
    "続けて守る指示は、取り消しと置き換えの後の有効な指示だけが、全部の場所の契約に残る。同じ伝言は同じ場所へ2回届かない",
    "指示が片方の場所にしか効かないか、取り消した指示に従い続ける",
)


def _kept_violations(ident: str, scenario: _Scenario, receivers: dict[str, _Receiver]) -> list[str]:
    found = []
    expected = [] if "release" in scenario.sent else [ident]
    for owner, receiver in receivers.items():
        kept = [row["id"] for row in receiver.state.kept]
        if kept != expected:
            found.append(_KEPT_EVERYWHERE.violated(f"契約に残る指示が{kept}（{owner}、期待{expected}）"))
        if repeated := [item["id"] for item in receiver.delivered if receiver.count(item["id"]) > 1]:
            found.append(_KEPT_EVERYWHERE.violated(f"{owner}へ同じ伝言が2回届いた: {repeated}"))
        if (
            scenario.target is not None
            and "release" in scenario.sent
            and receiver.count(scenario.target) != receiver.count(ident)
        ):
            found.append(_KEPT_EVERYWHERE.violated(f"{owner}へ届いた指示と取り消しの知らせの数が違う"))
    return found


_STOPS = Property(
    "どの主体も止まらない",
    "送り手とスーパーバイザーが、ロック待ちで止まった状態に至らず、停止の上限内に終わる",
    "伝言が届かず、同じ複製を使う後続の操作も同じロックを待ち続ける",
)


def _explore(root: pathlib.Path, scenario: _Scenario) -> tuple[list[_Verdict], float]:
    started = time.monotonic()
    repositories = _Repositories(root, scenario)
    run = frame.Run(frozenset({frame.REMOTE}), repositories.remote)
    receivers: dict[str, _Receiver] = {}

    def setup() -> None:
        nonlocal run, receivers
        repositories.reset()
        run = frame.Run(frozenset({frame.REMOTE}), repositories.remote)
        receivers = {owner: _Receiver(owner, repositories.path(owner.lower())) for owner in _SUPERVISORS}
        frame.CURRENT[0] = run

    def sender() -> str:
        frame.ACTING.name = "T"
        posted = message_box.post(repositories.path("t"), {**scenario.sent, "at": 0}, target=scenario.target)
        return "pushed" if posted.pushed else "local"

    def supervisor(owner: str) -> Callable[[], str]:
        def act() -> str:
            frame.ACTING.name = owner
            receivers[owner].poll()
            return f"delivered={receivers[owner].delivered}"

        return act

    explorer = modelcheck.ThreadExplorer(
        {"T": sender, "S1": supervisor("S1"), "S2": supervisor("S2")},
        setup,
        step_timeout=STEP_TIMEOUT_SECONDS,
        count_equivalent=True,
        backtrack_by="planned",
        independent=lambda a, b: a.resource != b.resource or not (a.effective_write or b.effective_write),
    )
    verdicts: list[_Verdict] = []
    results = iter(explorer)
    while True:
        try:
            result = next(results)
        except StopIteration:
            break
        except modelcheck.StepTimeoutError as error:
            raise AssertionError(_STOPS.violated(str(error))) from error
        finally:
            frame.CURRENT[0] = None
        assert not result.deadlock, _STOPS.violated(f"全ての主体がロック待ちで止まった: {result.blocked}")
        run.trace = [f"{step.actor}: {step.label}" for step in result.steps]
        run.outcomes = {**result.returns, **result.exceptions}
        verdicts.append(_judge(repositories, scenario, run, receivers))
        if len(verdicts) % 20 == 0:
            print(f"{scenario.key}: {len(verdicts)}通り、{time.monotonic() - started:.0f}秒", file=sys.stderr, flush=True)
    return verdicts, time.monotonic() - started


def _summary(scenario: _Scenario, verdicts: list[_Verdict], seconds: float) -> str:
    bad = [verdict for verdict in verdicts if verdict.violations]
    lines = [f"{scenario.name}: 順序{len(verdicts)}通り、{seconds:.1f}秒、違反{len(bad)}通り"]
    outcomes: dict[str, int] = {}
    for verdict in verdicts:
        key = json.dumps({owner: len(stems) for owner, stems in verdict.delivered.items()}, ensure_ascii=False)
        outcomes[key] = outcomes.get(key, 0) + 1
    lines.extend(f"  配達の分布 {count}通り: {key}" for key, count in sorted(outcomes.items()))
    if bad:
        lines.append("- 最初の反例:")
        lines.extend(f"  {violation}" for violation in bad[0].violations)
        lines.append(f"  結果: {bad[0].outcomes}")
        lines.extend(f"  {step}" for step in bad[0].trace)
    return "\n".join(lines)


def _newest_first(real: Any) -> Any:
    def output(args: list[str], *rest: Any, **kwargs: Any) -> str:
        if message_box.MARKS in args:
            args = [arg for arg in args if arg != "--reverse"]
        return real(args, *rest, **kwargs)

    return output


MUTANTS = Mutants(
    "AGENT_TOOLKIT_MESSAGE_BOX_INTERLEAVINGS_MUTANT",
    (
        Mutant(
            "last-mark-wins",
            "印を逆の順に読み、最後に付いた印を有効とする（1回限りの伝言が2回届く）。",
            _ONCE,
            (Swap(message_box.git_command, "output", _newest_first),),
            ("test_every_interleaving_delivers_each_message_to_its_places[tell-two-supervisors]",),
            detail="届いた回数か場所が違う",
        ),
        Mutant(
            "kept-to-one-place",
            "続けて守る指示も、最初の印の1か所だけへ届ける。",
            _KEPT_EVERYWHERE,
            (Swap(message_box.View, "broadcast", lambda _real: lambda _view, _stem: False),),
            ("test_every_interleaving_delivers_each_message_to_its_places[keep-two-supervisors]",),
            detail="契約に残る指示が[]",
        ),
        Mutant(
            "follower-by-own-mark",
            "取り消しの対象を受け取った場所を見ずに、取り消し自身の最初の印で届ける場所を決める。",
            _RELEASE_FOLLOWS,
            (Swap(message_box.View, "settled", lambda _real: lambda view, stem: view.first(stem)),),
            ("test_every_interleaving_delivers_each_message_to_its_places[release-two-supervisors]",),
            detail="取り消しの知らせが、伝言を受け取った場所だけへ1回届いていない",
        ),
    ),
    {"AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS": "first"},
)
pytestmark = list(HEAVY_SCENARIO_MARKS)


@pytest.mark.usefixtures("scheduled_git")
@pytest.mark.parametrize("scenario", _SCENARIOS, ids=lambda s: s.key)
def test_every_interleaving_delivers_each_message_to_its_places(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: _Scenario
) -> None:
    monkeypatch.setattr(place, "current", lambda: getattr(_HERE, "place", place.Place("sender", "user", "Linux")))
    MUTANTS.apply(request)
    verdicts, seconds = _explore(tmp_path, scenario)
    summary = _summary(scenario, verdicts, seconds)
    print(summary)
    assert verdicts and not any(verdict.violations for verdict in verdicts), summary
