from __future__ import annotations

import dataclasses
import functools
import os
import pathlib
import sys
import time
from collections.abc import Callable, Iterator
from typing import Any, cast

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import notes_merge
from agent_toolkit._atk.wi import archive_merge, attachments, background_sync, entry_merge, filenames
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_sync_judgment_support
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.git_sync_judgment_support import (
    AT_END,
    BOTH_COPIES,
    LOCKED,
    MERGED_BOTH,
    NAMED,
    NO_EXTRA_COPY,
    REOPENED_ONCE,
    STOPS,
    UNSEEN_NOT_ADOPTED,
    Verdict,
    judge,
)
from agent_toolkit._testing.git_sync_world_support import (
    ACTING,
    CURRENT,
    LAUNCHES,
    REMOTE,
    Op,
    Repositories,
    Run,
    Scenario,
    Update,
    atk_update,
    merged_contents,
    remote_commit,
    scheduled_git,  # noqa: F401
    shared_resources,
)
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property

STEP_TIMEOUT_SECONDS = 60.0
_SEPARATE_CLONES = Scenario(
    "separate-clones",
    "別々のクローン",
    (Update("A", "x", 1), Update("B", "y", 2), Update("C", "z", 3, via_atk=False)),
    conflict=False,
)
_SHARED_CLONE = Scenario(
    "shared-clone",
    "同じクローン",
    (Update("A", "x", 1), Update("B", "x", 2), Update("C", "z", 3, via_atk=False)),
    conflict=False,
)
_CONFLICT = Scenario(
    "conflict",
    "同じ項目の競合",
    (Update("A", "x", 1), Update("B", "y", 1), Update("C", "z", 3, via_atk=False)),
    conflict=True,
)
_CONFLICT_WITH_SHARED_CLONE = Scenario(
    "conflict-shared-clone",
    "同じ項目の競合と同じクローンの別の更新",
    (Update("A", "x", 1), Update("B", "y", 1), Update("D", "x", 4)),
    conflict=True,
)
_ATTACH = Scenario(
    "attach-separate-clones",
    "別々のクローンが別々のWIへ添付",
    (Update("A", "x", 1, kind="attach"), Update("B", "y", 2, kind="attach")),
    conflict=False,
)
_MERGE = Scenario(
    "merge",
    "同じ項目の状態の変更と、期限の設定と追記",
    (Update("A", "x", 1), Update("B", "y", 1, kind="append")),
    conflict=False,
)
_WORKER_MERGE = Scenario(
    "worker-merge",
    "同じ項目の状態の変更と、裏の同期で送る期限の設定と追記",
    (Update("A", "x", 1, local_only=True, kind="append"), Update("B", "y", 1)),
    conflict=False,
    worker_clone="x",
)
_WORKER_EXTERNAL = Scenario(
    "worker-external",
    "同じクローンのCLIと裏の同期、別クローンの外部更新",
    (Update("A", "x", 1, local_only=True), Update("C", "z", 2, via_atk=False)),
    conflict=False,
    worker_clone="x",
)
_WORKER_CONFLICT = Scenario(
    "worker-conflict",
    "同じ項目を別のクローンで更新し、片方は裏の同期で送信する",
    (Update("A", "x", 1, local_only=True), Update("B", "y", 1)),
    conflict=True,
    worker_clone="x",
)
_SAME_SECOND_ADD = Scenario(
    "same-second-add",
    "別々のクローンで同じ秒に新しいWIを追加し、片方は裏の同期で送信する",
    (Update("A", "x", 1, local_only=True, first_seq=137), Update("B", "y", 2, first_seq=642)),
    conflict=False,
    worker_clone="x",
)
_ARCHIVE_REOPEN = Scenario(
    "archive-reopen",
    "Gitの履歴への移動と、同じ項目を再開して裏の同期で送る操作",
    (Update("A", "x", 1, local_only=True, kind="reopen"), Update("B", "y", 2, kind="archive")),
    conflict=False,
    worker_clone="x",
)
_REOPEN_TWO = Scenario(
    "reopen-two-archived",
    "同じ月の、Gitの履歴へ移した別々の項目を、別々のクローンで再開し、片方は裏の同期で送信する",
    (Update("A", "x", 1, local_only=True, kind="reopen"), Update("B", "y", 2, kind="reopen")),
    conflict=False,
    worker_clone="x",
    archived=True,
)
_ADOPT_APPEND = Scenario(
    "adopt-append",
    "同じ項目の採用と、裏の同期で送る追記",
    (Update("A", "x", 1, local_only=True, kind="append"), Update("B", "y", 1, kind="adopt")),
    conflict=True,
    worker_clone="x",
)
_ADOPT_ATTACH = Scenario(
    "adopt-attach",
    "同じ項目の採用と添付",
    (Update("A", "x", 1, kind="attach"), Update("B", "y", 1, kind="adopt")),
    conflict=True,
)
_ATTACH_REOPEN = Scenario(
    "attach-reopen",
    "Gitの履歴へ移した同じ項目の添付と再開",
    (Update("A", "x", 1, kind="attach"), Update("B", "y", 1, kind="reopen")),
    conflict=False,
    archived=True,
)


def _independent(first: Op, second: Op) -> bool:
    return first.resource != second.resource or not (first.writes or second.writes)


@dataclasses.dataclass
class _Exploration:
    scenario: Scenario
    schedules: int = 0
    seconds: float = 0.0
    truncated: bool = False
    verdicts: list[Verdict] = dataclasses.field(default_factory=list)

    def counterexamples(self, prop: Property) -> list[Verdict]:
        return [verdict for verdict in self.verdicts if prop in verdict.violations]

    def violated(self) -> set[Property]:
        return {prop for verdict in self.verdicts for prop in verdict.violations}


def _schedules(
    repositories: Repositories,
    scenario: Scenario,
    *,
    update_fn: Callable[[Repositories, Run, Update], str] | None = None,
) -> Iterator[Run]:
    shared = shared_resources(repositories, scenario)
    run = Run(shared, repositories.remote)

    def setup() -> None:
        nonlocal run
        repositories.reset()
        run = Run(shared, repositories.remote)
        CURRENT[0] = run

    def actor(update: Update) -> str:
        ACTING.name = update.actor
        perform = update_fn or (atk_update if update.via_atk else remote_commit)
        return perform(repositories, run, update)

    def worker() -> str:
        ACTING.name = "W"
        assert scenario.worker_clone is not None
        notes = repositories.path(scenario.worker_clone)
        if background_sync.run(notes):
            return "synced"
        return str(background_sync.read_status(notes).get("state") or "unknown")

    def as_op(step: modelcheck.Step) -> Op:
        if step.kind == "acquire":
            resource, _ = cast("tuple[tuple[str, str], str]", step.resource)
        else:
            resource = cast("tuple[str, str]", step.resource)
        return Op(resource, step.effective_write, step.label or "")

    actors: dict[str, Callable[[], str]] = {update.actor: functools.partial(actor, update) for update in scenario.updates}
    if scenario.worker_clone is not None:
        actors["W"] = worker
    explorer = modelcheck.ThreadExplorer(
        actors,
        setup,
        step_timeout=STEP_TIMEOUT_SECONDS,
        count_equivalent=True,
        backtrack_by="planned",
        independent=lambda a, b: (
            _independent(as_op(a), as_op(b))
            and not (
                scenario.worker_clone is not None
                and a.actor != b.actor
                and ((as_op(a).resource == REMOTE) != (as_op(b).resource == REMOTE))
            )
        ),
    )
    results = iter(explorer)
    while True:
        try:
            result = next(results)
        except StopIteration:
            return
        except modelcheck.StepTimeoutError as error:
            if error.unfinished_actors:
                pytest.exit(STOPS.violated(str(error)), returncode=1)
            raise AssertionError(STOPS.violated(str(error))) from error
        finally:
            CURRENT[0] = None
        assert not result.deadlock, STOPS.violated(f"全ての主体がロック待ちで止まった: {result.blocked}")
        run.trace = [f"{step.actor}: {step.label}" for step in result.steps]
        run.remote_writes = [step.resource == REMOTE and step.effective_write for step in result.steps]
        run.outcomes = {**result.returns, **result.exceptions}
        yield run


def _explore(root: pathlib.Path, scenario: Scenario, *, stop_on_violation: bool = False) -> _Exploration:
    started = time.monotonic()
    LAUNCHES[:] = [0, 0.0]
    repositories = Repositories(root, scenario)
    exploration = _Exploration(scenario)
    for run in _schedules(repositories, scenario):
        exploration.schedules += 1
        verdict = judge(repositories, scenario, run)
        exploration.verdicts.append(verdict)
        if exploration.schedules % 20 == 0:
            print(
                f"{scenario.key}: {exploration.schedules}通り、{time.monotonic() - started:.0f}秒", file=sys.stderr, flush=True
            )
        if stop_on_violation and set(verdict.violations) - _KNOWN_FINDINGS.get(scenario.key, set()):
            exploration.truncated = True
            break
    exploration.seconds = time.monotonic() - started
    return exploration


def _summary(exploration: _Exploration) -> str:
    lines = [
        f"{exploration.scenario.name}: 順序{exploration.schedules}通り"
        f"{'（違反で打ち切り）' if exploration.truncated else ''}、{exploration.seconds:.1f}秒"
        f"（製品コードのGit起動{LAUNCHES[0]:.0f}回・{LAUNCHES[1]:.1f}秒）、"
        f"内容が衝突した順序{sum(verdict.content_conflict for verdict in exploration.verdicts)}通り、"
        f"違反した性質{len(exploration.violated())}件"
    ]
    states: dict[str, int] = {}
    for verdict in exploration.verdicts:
        states[verdict.end_state] = states.get(verdict.end_state, 0) + 1
    lines.extend(f"  終了状態 {count}通り: {state}" for state, count in sorted(states.items(), key=lambda item: -item[1]))
    for prop in sorted(exploration.violated(), key=lambda item: item.name):
        groups: dict[str, list[Verdict]] = {}
        for verdict in exploration.counterexamples(prop):
            groups.setdefault("; ".join(verdict.violations[prop]), []).append(verdict)
        for message, verdicts in groups.items():
            lines.append(f"- {prop.violated(message)}（{len(verdicts)}通り）")
            lines.append(f"  結果: {verdicts[0].outcomes}")
            lines.extend(f"  {step}" for step in verdicts[0].trace)
    return "\n".join(lines)


_SCENARIOS = (
    _SEPARATE_CLONES,
    _SHARED_CLONE,
    _CONFLICT,
    _CONFLICT_WITH_SHARED_CLONE,
    _ATTACH,
    _MERGE,
    _WORKER_EXTERNAL,
    _WORKER_CONFLICT,
    _WORKER_MERGE,
    _SAME_SECOND_ADD,
    _ARCHIVE_REOPEN,
    _REOPEN_TWO,
    _ADOPT_APPEND,
    _ADOPT_ATTACH,
    _ATTACH_REOPEN,
)
_KNOWN_FINDINGS: dict[str, set[Property]] = {}
_MODE = os.environ.get("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "")
_EXPLORATIONS: dict[str, _Exploration] = {}
pytestmark = list(HEAVY_SCENARIO_MARKS)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    # 試験ごとのスキップにすると、変数を忘れてこのファイルだけを起動した時に、1件も確かめずに終了0になる。
    # 読み込みの時に飛ばすと、変異の定義を集められない。 pyfltr: allow-comment(判断の理由)
    del metafunc
    if _MODE not in ("all", "first"):
        pytest.skip(
            "全ての順序を実Gitで実行する重い検査のため通常の試験から外す。"
            "実行方法は.claude/skills/git-sync-interleavings/SKILL.md"
        )


def _unlocked_tracking(real: Callable[..., None]) -> Callable[..., None]:
    def fetch(transfer: background_sync._Transfer) -> None:
        git_command.output(["rev-parse", "@{u}"], transfer.notes)
        real(transfer)

    return fetch


def _shared_total(
    real: Callable[..., tuple[dict[pathlib.Path, bytes], list[str]]],
) -> Callable[..., tuple[dict[pathlib.Path, bytes], list[str]]]:
    def checked(folder: pathlib.Path, *args: Any, **kwargs: Any) -> tuple[dict[pathlib.Path, bytes], list[str]]:
        pending, masked = real(folder, *args, **kwargs)
        return {**pending, folder.parent / "cumulative-bytes": f"{getattr(ACTING, 'name', '')}\n".encode()}, masked

    return checked


MUTANTS = Mutants(
    "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT",
    (
        Mutant(
            "overlap-drops-copy",
            "重なったWIの写しを残さない。",
            BOTH_COPIES,
            (Swap(notes_merge._Merge, "_keep_copy", lambda _real: lambda *_args: None),),
            ("test_every_interleaving_keeps_sync_contract[adopt-append]",),
        ),
        Mutant(
            "settle-ignores-attachment",
            "採用と添付の重なりを見ない。",
            UNSEEN_NOT_ADOPTED,
            (Swap(notes_merge._Merge, "_settles", lambda _real: lambda *_args: False),),
            ("test_every_interleaving_keeps_sync_contract[adopt-attach]",),
        ),
        Mutant(
            "unlocked-worker-tracking",
            "裏の同期の受信の時に、排他の外で追跡refを読む。",
            LOCKED,
            (Swap(background_sync._Transfer, "fetch", _unlocked_tracking),),
            ("test_every_interleaving_keeps_sync_contract[worker-external]",),
        ),
        Mutant(
            "merge-takes-local",
            "競合したWIの合成で、手元の内容をそのまま返す。",
            MERGED_BOTH,
            (Swap(entry_merge, "merge", lambda _real: lambda _path, _base, _upstream, local: local),),
            ("test_every_interleaving_keeps_sync_contract[merge]",),
        ),
        Mutant(
            "shared-attachment-total",
            "添付の保存のたびに、全WIで1つのファイルも書き換える。",
            NO_EXTRA_COPY,
            (Swap(attachments, "_checked_additions", _shared_total),),
            ("test_every_interleaving_keeps_sync_contract[attach-separate-clones]",),
        ),
        Mutant(
            "first-seq-always-one",
            "新しいWIの最初の連番を、常に1にする。",
            NAMED,
            (Swap(filenames, "_first_seq", lambda _real: lambda: 1),),
            ("test_every_interleaving_keeps_sync_contract[same-second-add]",),
        ),
        Mutant(
            "archive-ignored",
            "台帳の変更を見ずに合成する。",
            REOPENED_ONCE,
            (Swap(notes_merge._Merge, "_archived_months", lambda _real: lambda _merge: set()),),
            ("test_every_interleaving_keeps_sync_contract[archive-reopen]",),
        ),
        Mutant(
            "reopened-stays-archived",
            "再開とGitの履歴への移動を合成した後も、共有先の台帳をそのまま残す。",
            REOPENED_ONCE,
            (Swap(archive_merge, "merge_month", lambda real: lambda *args: (real(*args)[0], None)),),
            ("test_every_interleaving_keeps_sync_contract[archive-reopen]",),
        ),
    ),
    {"AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS": "first"},
    judged_in=(git_sync_judgment_support,),
)


@pytest.fixture(name="mutant")
def _mutant(request: pytest.FixtureRequest) -> None:
    MUTANTS.apply(request)


def _explored(tmp_path: pathlib.Path, scenario: Scenario) -> _Exploration:
    if scenario.key not in _EXPLORATIONS:
        exploration = _explore(tmp_path, scenario, stop_on_violation=_MODE == "first")
        print(_summary(exploration))
        _EXPLORATIONS[scenario.key] = exploration
    return _EXPLORATIONS[scenario.key]


@pytest.mark.usefixtures("scheduled_git", "mutant")
@pytest.mark.parametrize("scenario", _SCENARIOS, ids=lambda s: s.key)
def test_every_interleaving_keeps_sync_contract(tmp_path: pathlib.Path, scenario: Scenario) -> None:
    exploration = _explored(tmp_path, scenario)
    unexpected = exploration.violated() - _KNOWN_FINDINGS.get(scenario.key, set())
    assert not unexpected, _summary(exploration)
    if scenario.conflict or merged_contents(scenario.updates):
        assert any(verdict.content_conflict for verdict in exploration.verdicts), (
            "内容が衝突する順序を1つも実行しなかったため、同じ項目を変えた時の性質を確かめていない\n" + _summary(exploration)
        )


@pytest.mark.usefixtures("scheduled_git", "mutant")
def test_separate_clones_publish_every_update_by_operation_end(tmp_path: pathlib.Path) -> None:
    exploration = _explored(tmp_path, _SEPARATE_CLONES)
    assert AT_END not in exploration.violated(), _summary(exploration)
