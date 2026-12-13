"""`tell`の共有の受付で、並行する送り手と2つのスーパーバイザーの全ての順序を列挙して確かめる（有界の網羅検査）。

実際の`message_box.post`・`message_box.claim`と実Gitを、`git_sync_interleaving_test.py`と同じ枠組み（Gitの起動と
ロックの取得の直前で止め、1つずつ進める全ての組み合わせを列挙する）で動かす。
送り手Tと2つのスーパーバイザーS1・S2は別々のprivate-notesの複製を使い、共有の資源はremoteだけである。
各スーパーバイザーは1回だけ受付を取得して印をpushし、後続の取得は他の主体が動かない状態でS1・S2の順に2回ずつ行う。
性質: 伝言は失われず（remoteにある）、最初の印は全ての複製で同じである。
取り下げの印が最初でない伝言は、1つのスーパーバイザーからだけ届く。
取り消しのシナリオでは、取り下げの印が最初の伝言はどこからも届かず、取り消しは1つのスーパーバイザーからだけ届く。
範囲と実行コマンドは`.claude/skills/git-sync-interleavings/SKILL.md`の「tellの共有の受付」にある。

pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import shutil
import sys
import time
from collections.abc import Callable
from typing import Any

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import git_sync_interleaving_test as frame
from agent_toolkit._atk.git_sync_interleaving_test import scheduled_git  # noqa: F401  # pylint: disable=unused-import
from agent_toolkit._atk.loop import message_box
from agent_toolkit._testing import git_repository, interleaving_mutants
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS

_MESSAGE = "1800000000000000000-sender-1"
"""取り消しのシナリオで、先に受付へ置いておく伝言の名前。  pyfltr: allow-comment"""
_SUPERVISORS = ("S1", "S2")
_MUTANT = interleaving_mutants.selected("AGENT_TOOLKIT_MESSAGE_BOX_INTERLEAVINGS_MUTANT", ("last-mark-wins",))
"""既知の誤りの版。内容は`.claude/skills/git-sync-interleavings/SKILL.md`「検査が働く証拠」にある。

pyfltr: allow-comment
"""


@dataclasses.dataclass(frozen=True)
class _Scenario:
    key: str
    name: str
    release: bool


_SCENARIOS = (
    _Scenario("tell-two-supervisors", "伝言1件と2つのスーパーバイザー", release=False),
    _Scenario("release-two-supervisors", "未配達の伝言の取り消しと2つのスーパーバイザー", release=True),
)


class _Repositories:
    def __init__(self, root: pathlib.Path, scenario: _Scenario) -> None:
        self.work = root / "work"
        self._pristine = root / "pristine"
        self.remote = git_repository.init_bare_repository(self.work / "origin.git")
        files = {".gitignore": "plans/.agent-toolkit-plan-create.lock\n"}
        if scenario.release:
            files[f"{message_box.MESSAGES}/{_MESSAGE}.json"] = json.dumps({"text": "lane-01を止める", "at": 0}) + "\n"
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


def _decide(notes: pathlib.Path, owner: str, done: set[str], delivered: list[str]) -> None:
    """スーパーバイザーの取り込みと同じ規則で、自分の配達の印が最初の伝言を届けた伝言として数える。  pyfltr: allow-comment"""
    view = message_box.claim(notes, owner, now=time.time())
    if view is None:
        return
    for stem in sorted(view.messages):
        mark = view.first.get(stem)
        if stem in done or mark is None:
            continue
        done.add(stem)
        if mark.kind == message_box.DELIVERED and mark.owner == owner:
            delivered.append(stem)


def _judge(
    repositories: _Repositories, scenario: _Scenario, run: frame._Run, state: dict[str, tuple[set[str], list[str]]]
) -> _Verdict:  # noqa: SLF001  # pylint: disable=protected-access
    for _ in range(2):
        for owner in _SUPERVISORS:
            try:
                _decide(repositories.path(owner.lower()), owner, *state[owner])
            except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                run.outcomes[f"{owner}の後続"] = repr(error)
    delivered = {owner: list(state[owner][1]) for owner in _SUPERVISORS}
    remote = git_repository.run_git(repositories.remote, "ls-tree", "-r", "--name-only", "main").stdout.split()
    posted = sorted(pathlib.PurePosixPath(path).stem for path in remote if path.startswith(f"{message_box.MESSAGES}/"))
    violations = []
    counts = {stem: sum(stem in stems for stems in delivered.values()) for stem in posted}
    expected = 2 if scenario.release else 1
    if len(posted) != expected:
        violations.append(f"remoteの伝言が{len(posted)}件（期待{expected}件）: 伝言を失った")
    first = [message_box.first_marks(repositories.path(owner.lower())) for owner in _SUPERVISORS]
    if first[0] != first[1]:
        violations.append(f"2つの複製で最初の印が一致しない: {first}")
    for stem, count in counts.items():
        mark = first[0].get(stem)
        if mark is not None and mark.kind == message_box.WITHDRAWN:
            if count:
                violations.append(f"取り下げた伝言{stem}が{count}回届いた")
        elif count != 1:
            violations.append(f"伝言{stem}が{count}回届いた（1回だけ届くべき）")
    return _Verdict(list(run.trace), dict(run.outcomes), delivered, violations)


def _explore(root: pathlib.Path, scenario: _Scenario) -> tuple[list[_Verdict], float]:
    started = time.monotonic()
    repositories = _Repositories(root, scenario)
    run = frame._Run(frozenset({frame._REMOTE}), repositories.remote)  # noqa: SLF001  # pylint: disable=protected-access
    state: dict[str, tuple[set[str], list[str]]] = {}

    def setup() -> None:
        nonlocal run, state
        repositories.reset()
        run = frame._Run(frozenset({frame._REMOTE}), repositories.remote)  # noqa: SLF001  # pylint: disable=protected-access
        state = {owner: (set(), []) for owner in _SUPERVISORS}
        frame._CURRENT[0] = run  # noqa: SLF001  # pylint: disable=protected-access

    def sender() -> str:
        frame._ACTOR.name = "T"  # noqa: SLF001  # pylint: disable=protected-access
        record: dict[str, object] = {"release": f"msg-{_MESSAGE}"} if scenario.release else {"text": "lane-02を止める"}
        posted = message_box.post(
            repositories.path("t"), {**record, "at": 0}, target=f"msg-{_MESSAGE}" if scenario.release else None
        )
        return "pushed" if posted.pushed else "local"

    def supervisor(owner: str) -> Callable[[], str]:
        def act() -> str:
            frame._ACTOR.name = owner  # noqa: SLF001  # pylint: disable=protected-access
            _decide(repositories.path(owner.lower()), owner, *state[owner])
            return f"delivered={state[owner][1]}"

        return act

    explorer = modelcheck.ThreadExplorer(
        {"T": sender, "S1": supervisor("S1"), "S2": supervisor("S2")},
        setup,
        step_timeout=frame._STEP_TIMEOUT_SECONDS,  # noqa: SLF001  # pylint: disable=protected-access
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
            frame._CURRENT[0] = None  # noqa: SLF001  # pylint: disable=protected-access
        assert not result.deadlock, f"全ての主体がロック待ちで止まった: {result.blocked}"
        run.trace = [f"{step.actor}: {step.label}" for step in result.steps]
        run.outcomes = {**result.returns, **result.exceptions}
        verdicts.append(_judge(repositories, scenario, run, state))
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
    """既知の誤り（`first_marks`の`git log`から`--reverse`を外し、最後に現れた印を有効とする版）を当てる。

    pyfltr: allow-comment
    """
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
        frame._MODE not in ("all", "first"),  # noqa: SLF001  # pylint: disable=protected-access
        reason="全ての順序を実Gitで実行する重い検査のため通常の試験から外す。実行方法は.claude/skills/git-sync-interleavings/SKILL.md",
    ),
    *HEAVY_SCENARIO_MARKS,
]


@pytest.mark.usefixtures("scheduled_git")
@pytest.mark.parametrize("scenario", _SCENARIOS, ids=lambda s: s.key)
def test_every_interleaving_delivers_each_message_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: _Scenario
) -> None:
    _mutate(monkeypatch)
    verdicts, seconds = _explore(tmp_path, scenario)
    summary = _summary(scenario, verdicts, seconds)
    print(summary)
    assert verdicts and not any(verdict.violations for verdict in verdicts), summary
