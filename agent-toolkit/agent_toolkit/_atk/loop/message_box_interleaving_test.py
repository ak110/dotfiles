"""`tell`の共有の受付で、並行する送り手と2つのスーパーバイザーの全ての順序を列挙して確かめる（有界の網羅検査）。

実際の`message_box.post`・`message_box.claim`と実Gitを、`git_sync_interleaving_test.py`と同じ枠組み（Gitの起動と
ロックの取得の直前で止め、1つずつ進める全ての組み合わせを列挙する）で動かす。
送り手Tと2つのスーパーバイザーS1・S2は別々のprivate-notesの複製を使い、共有の資源はremoteだけである。
各スーパーバイザーは1回だけ受付を取得して印をpushし、後続の取得は他の主体が動かない状態でS1・S2の順に2回ずつ行う。
届けた伝言は、製品の取り込み（`Inbox._claim_messages`）で項目にし、契約に残る指示（`kept`）まで反映する。
性質: 伝言は失われず（remoteにある）、印の順序は全ての複製で同じである。どの伝言も同じ場所へ2回届かない。
1回限りの伝言は1つのスーパーバイザーからだけ届き、宛先があればその場所に限る。
1回限りの伝言の取り消しの知らせは、伝言を受け取ったスーパーバイザーへ1回だけ届き、届く前に取り下げた伝言には出さない。
続けて守る指示は、取り消しと置き換えの後の有効な指示が、全部の場所の契約へ同じ形で残る。
範囲と実行コマンドは`.claude/skills/git-sync-interleavings/SKILL.md`の「tellの共有の受付」にある。

pyfltr: allow-comment
"""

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

from agent_toolkit._atk import git_sync_interleaving_test as frame
from agent_toolkit._atk import place
from agent_toolkit._atk.git_sync_interleaving_test import scheduled_git  # noqa: F401
from agent_toolkit._atk.loop import message_box, supervisor_inbox, supervisor_records
from agent_toolkit._testing import git_repository, interleaving_mutants
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS

_MESSAGE = "1800000000000000000-sender-1"
"""取り消しのシナリオで、先に受付へ置いておく伝言の名前。  pyfltr: allow-comment"""
_SUPERVISORS = ("S1", "S2")
_MUTANT = interleaving_mutants.selected(
    "AGENT_TOOLKIT_MESSAGE_BOX_INTERLEAVINGS_MUTANT", ("last-mark-wins", "kept-to-one-place", "follower-by-own-mark")
)
"""既知の誤りの版。内容は`.claude/skills/git-sync-interleavings/SKILL.md`「検査が働く証拠」にある。

pyfltr: allow-comment
"""


@dataclasses.dataclass(frozen=True)
class _Scenario:
    key: str
    name: str
    sent: dict[str, object]
    """送り手が書く伝言。  pyfltr: allow-comment"""
    kept: bool = False
    """先に置く伝言か、送る伝言が、続けて守る指示か。  pyfltr: allow-comment"""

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
    """製品の取り込みだけを動かし、届けた項目はその場で受理されたとする。  pyfltr: allow-comment"""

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
"""実行中のスレッドが演じるスーパーバイザーの場所。`place.current`の代わりに読ませる。  pyfltr: allow-comment"""


def _judge(repositories: _Repositories, scenario: _Scenario, run: frame._Run, receivers: dict[str, _Receiver]) -> _Verdict:  # noqa: SLF001
    for _ in range(2):
        for receiver in receivers.values():
            receiver.poll()
    remote = git_repository.run_git(repositories.remote, "ls-tree", "-r", "--name-only", "main").stdout.split()
    posted = sorted(pathlib.PurePosixPath(path).stem for path in remote if path.startswith(f"{message_box.MESSAGES}/"))
    violations = []
    expected = 1 if scenario.target is None else 2
    if len(posted) != expected:
        violations.append(f"remoteの伝言が{len(posted)}件（期待{expected}件）: 伝言を失った")
    marks = [message_box.read_marks(repositories.path(owner.lower())) for owner in _SUPERVISORS]
    if marks[0] != marks[1]:
        violations.append(f"2つの複製で印の順序が一致しない: {marks}")
    sent = next((stem for stem in posted if stem != _MESSAGE), "")
    ident = message_box.ident_of(sent, scenario.sent)
    violations += (
        _kept_violations(ident, scenario, receivers) if scenario.kept else _once_violations(ident, scenario, receivers)
    )
    delivered = {owner: [str(item["id"]) for item in receiver.delivered] for owner, receiver in receivers.items()}
    return _Verdict(list(run.trace), dict(run.outcomes), delivered, violations)


def _once_violations(ident: str, scenario: _Scenario, receivers: dict[str, _Receiver]) -> list[str]:
    counts = {owner: receiver.count(ident) for owner, receiver in receivers.items()}
    if scenario.target is None:
        wanted = {"S2"} if "to" in scenario.sent else set(receivers)
        reached = [owner for owner, count in counts.items() for _ in range(count)]
        if len(reached) == 1 and reached[0] in wanted:
            return []
        return [f"伝言{ident}が{len(reached)}回届いた（1回だけ届くべき）: {counts}"]
    originals = {owner: receiver.count(scenario.target) for owner, receiver in receivers.items()}
    if sum(originals.values()) <= 1 and counts == originals:
        return []
    return [f"取り消しの知らせが、伝言を受け取った場所だけへ1回届いていない: 伝言{originals}、取り消し{counts}"]


def _kept_violations(ident: str, scenario: _Scenario, receivers: dict[str, _Receiver]) -> list[str]:
    found = []
    expected = [] if "release" in scenario.sent else [ident]
    for owner, receiver in receivers.items():
        kept = [row["id"] for row in receiver.state.kept]
        if kept != expected:
            found.append(f"{owner}の契約に残る指示が{kept}（期待{expected}）")
        if repeated := [item["id"] for item in receiver.delivered if receiver.count(item["id"]) > 1]:
            found.append(f"{owner}へ同じ伝言が2回届いた: {repeated}")
        if (
            scenario.target is not None
            and "release" in scenario.sent
            and receiver.count(scenario.target) != receiver.count(ident)
        ):
            found.append(f"{owner}へ届いた指示と取り消しの知らせの数が違う")
    return found


def _explore(root: pathlib.Path, scenario: _Scenario) -> tuple[list[_Verdict], float]:
    started = time.monotonic()
    repositories = _Repositories(root, scenario)
    run = frame._Run(frozenset({frame._REMOTE}), repositories.remote)  # noqa: SLF001
    receivers: dict[str, _Receiver] = {}

    def setup() -> None:
        nonlocal run, receivers
        repositories.reset()
        run = frame._Run(frozenset({frame._REMOTE}), repositories.remote)  # noqa: SLF001
        receivers = {owner: _Receiver(owner, repositories.path(owner.lower())) for owner in _SUPERVISORS}
        frame._CURRENT[0] = run  # noqa: SLF001

    def sender() -> str:
        frame._ACTOR.name = "T"  # noqa: SLF001
        posted = message_box.post(repositories.path("t"), {**scenario.sent, "at": 0}, target=scenario.target)
        return "pushed" if posted.pushed else "local"

    def supervisor(owner: str) -> Callable[[], str]:
        def act() -> str:
            frame._ACTOR.name = owner  # noqa: SLF001
            receivers[owner].poll()
            return f"delivered={receivers[owner].delivered}"

        return act

    explorer = modelcheck.ThreadExplorer(
        {"T": sender, "S1": supervisor("S1"), "S2": supervisor("S2")},
        setup,
        step_timeout=frame._STEP_TIMEOUT_SECONDS,  # noqa: SLF001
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
        finally:
            frame._CURRENT[0] = None  # noqa: SLF001
        assert not result.deadlock, f"全ての主体がロック待ちで止まった: {result.blocked}"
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
        lines.append(f"- 最初の反例: {bad[0].violations}")
        lines.append(f"  結果: {bad[0].outcomes}")
        lines.extend(f"  {step}" for step in bad[0].trace)
    return "\n".join(lines)


def _mutate(monkeypatch: pytest.MonkeyPatch) -> None:
    """既知の誤りの版を当てる。  pyfltr: allow-comment"""
    if _MUTANT == "kept-to-one-place":
        interleaving_mutants.replace(
            monkeypatch, message_box.View, "broadcast", _MUTANT, lambda _real: lambda _view, _stem: False
        )
    if _MUTANT == "follower-by-own-mark":
        interleaving_mutants.replace(
            monkeypatch, message_box.View, "settled", _MUTANT, lambda _real: lambda view, stem: view.first(stem)
        )
    if _MUTANT != "last-mark-wins":
        return

    def make(real: Any) -> Any:
        interleaving_mutants.require(real, ("output",), _MUTANT)

        class _NewestFirst:
            def __getattr__(self, name: str) -> Any:
                return getattr(real, name)

            @staticmethod
            def output(args: list[str], *rest: Any, **kwargs: Any) -> str:
                if message_box.MARKS in args:
                    args = [arg for arg in args if arg != "--reverse"]
                return real.output(args, *rest, **kwargs)

        return _NewestFirst()

    interleaving_mutants.replace(monkeypatch, message_box, "git_command", _MUTANT, make)


pytestmark = [
    pytest.mark.skipif(
        frame._MODE not in ("all", "first"),  # noqa: SLF001
        reason="全ての順序を実Gitで実行する重い検査のため通常の試験から外す。実行方法は.claude/skills/git-sync-interleavings/SKILL.md",
    ),
    *HEAVY_SCENARIO_MARKS,
]


@pytest.mark.usefixtures("scheduled_git")
@pytest.mark.parametrize("scenario", _SCENARIOS, ids=lambda s: s.key)
def test_every_interleaving_delivers_each_message_to_its_places(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: _Scenario
) -> None:
    monkeypatch.setattr(place, "current", lambda: getattr(_HERE, "place", place.Place("sender", "user", "Linux")))
    _mutate(monkeypatch)
    verdicts, seconds = _explore(tmp_path, scenario)
    summary = _summary(scenario, verdicts, seconds)
    print(summary)
    assert verdicts and not any(verdict.violations for verdict in verdicts), summary
