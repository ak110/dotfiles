from __future__ import annotations

import json
import pathlib
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config, config_repositories, lane, lane_claims, lane_records
from agent_toolkit._atk.wi import assignments, lease, listing_candidates, sync
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._common import delegated_session, private_notes, session_launchers, session_registry
from agent_toolkit._testing import git_repository, lane_support
from agent_toolkit._testing.git_sync_support import reject_pushes
from agent_toolkit._testing.lane_support import _invoke
from agent_toolkit._testing.wi_entry_files import entry_path, write_awi, write_uwi

pytestmark = [
    pytest.mark.usefixtures("own_process_tree"),
    pytest.mark.usefixtures("leaf_git_commands"),
    pytest.mark.cpu_limit(3.0, reason="実Gitのレーンと実際のWIファイルで、割り当てと着手の組を確かめる。"),
]

_LANE = "lane-20261207-100000-001"
_FIRST = "20261207-100000-001.md"
_SECOND = "20261207-100000-002.md"
_THIRD = "20261207-100000-003.md"
_QUESTION = "20261207-100000-009.md"
_ELSEWHERE = (
    "owner:\n  id: 0123456789abcdef0123456789abcdef\n  host: elsewhere\n  user: other\n  system: Linux\n"
    "  kind: delegate\n  session: other-session\n  acquired: '2026-12-07T00:00:00+00:00'\n"
)


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="初期状態")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args, **_kwargs: notes)
    lane_support.allow_lanes(monkeypatch, 3)
    _converse(monkeypatch, "parent")
    return notes


@pytest.fixture(name="repo")
def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", commit_message="初期状態", origin="https://github.com/example/repo.git"
    )


def _converse(monkeypatch: pytest.MonkeyPatch, session: str, owner: str | None = None) -> None:
    for name in (*delegated_session.CURRENT_CONVERSATION_ENVS, delegated_session.OWNER_SESSION_ENV, lane.SESSION_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    monkeypatch.setenv("CLAUDECODE", "1")
    if owner is not None:
        monkeypatch.setenv(delegated_session.OWNER_SESSION_ENV, owner)


def _start_elsewhere(notes: pathlib.Path, name: str) -> None:
    path = entry_path(notes, name)
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("state: inbox\n", f"state: processing\n{_ELSEWHERE}"), encoding="utf-8")


def _data(notes: pathlib.Path, name: str) -> dict[str, Any]:
    parsed = parse_frontmatter(entry_path(notes, name).read_text(encoding="utf-8"))
    assert parsed is not None
    return dict(parsed[0])


def _states(notes: pathlib.Path, *names: str) -> list[str]:
    return [_data(notes, name)["state"] for name in names]


def _last_subject(notes: pathlib.Path) -> str:
    return git_repository.git_output(notes, "log", "-1", "--format=%s")


def _create(capsys: pytest.CaptureFixture[str], repo: pathlib.Path, *wis: str, extra: tuple[str, ...] = ()) -> Any:
    arguments = [argument for name in wis for argument in ("--wi", name)]
    return _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, *arguments, *extra)


def _record_path(repo: pathlib.Path) -> pathlib.Path:
    return lane_records.record_path(lane_records.common(repo), "main", _LANE)


def _assigned(repo: pathlib.Path) -> list[str]:
    return json.loads(_record_path(repo).read_text(encoding="utf-8"))["wis"]


def test_returned_wi_can_move_to_another_lane_before_cleanup(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in (_FIRST, _SECOND):
        write_awi(notes, name)
    git_repository.commit_all(notes, "WI")
    code, created, stderr = _create(capsys, repo, _FIRST, _SECOND)
    assert code == 0, stderr
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "return-to-inbox", _SECOND, "--target-repo=github.com/example/repo"])
    assert result.value.code == 0
    capsys.readouterr()
    lanes = assignments.lane_wis()
    assert lanes is not None
    assigned = frozenset().union(*lanes.values())
    assert assigned == assignments.remaining_wis() == {_FIRST}
    target = config.ConfiguredRepository("github.com/example/repo", repo, repo / ".git")
    (snapshot,) = listing_candidates.configured_repo_snapshot(notes, (target,))
    assert snapshot.divisions(assigned, None).of[_SECOND] == listing_candidates.UNASSIGNED
    code, moved, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-02", "--wi", _SECOND
    )
    assert code == 0 and moved["started_wis"] == [_SECOND], stderr
    code, _, stderr = _invoke(capsys, "delete", "--record", created["record_path"], "--discard")
    assert code == 0, stderr
    assert _states(notes, _FIRST, _SECOND) == ["inbox", "processing"]


def test_create_starts_assigned_wis_and_drops_those_held_elsewhere(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    waiting, dependent = "20261207-100000-004.md", "20261207-100000-005.md"
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    write_uwi(notes, _QUESTION)
    write_awi(notes, waiting, depends_on=(_QUESTION,))
    write_awi(notes, dependent, depends_on=(_FIRST,))
    git_repository.commit_all(notes, "WI")
    _start_elsewhere(notes, _SECOND)
    git_repository.commit_all(notes, "別の場所の着手")

    code, created, stderr = _create(capsys, repo, _FIRST, _SECOND, waiting, dependent)

    assert code == 0, stderr
    assert created["started_wis"] == [_FIRST, dependent]
    assert [row["wi"] for row in created["not_started_wis"]] == [waiting]
    assert [row["wi"] for row in created["dropped_wis"]] == [_SECOND]
    assert "elsewhere" in created["dropped_wis"][0]["reason"] and _SECOND in stderr
    assert _states(notes, _FIRST, dependent, waiting) == ["processing", "processing", "inbox"]
    assert _data(notes, _FIRST)["owner"]["session"] == "parent"
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "list", "--target-repo=github.com/example/repo", "--state=processing", "--jsonl", "--skip-pull"])
    assert result.value.code == 0
    listing = capsys.readouterr().out
    assert _FIRST in listing and dependent in listing and waiting not in listing
    assert _assigned(repo) == [_FIRST, waiting, dependent]


def test_create_leaves_nothing_when_every_wi_is_held_elsewhere(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    _start_elsewhere(notes, _FIRST)
    git_repository.commit_all(notes, "別の場所の着手")

    code, _created, stderr = _create(capsys, repo, _FIRST)
    assert code == 2 and "別の会話か場所が処理中" in stderr
    assert not _record_path(repo).exists()

    code, _created, stderr = _create(capsys, repo, _SECOND)
    assert code == 0, stderr
    code, _created, stderr = _create(capsys, repo, _FIRST, _SECOND)
    assert code == 2 and _assigned(repo) == [_SECOND]


def test_prepare_failure_returns_wis_and_retry_starts_them(
    tmp_path: pathlib.Path, notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_awi(notes, _FIRST)
    git_repository.commit_all(notes, "WI")
    commands = tmp_path / "commands.json"
    commands.write_text(json.dumps({"prepare": ["false"]}), encoding="utf-8")

    code, _created, _stderr = _create(capsys, repo, _FIRST, extra=("--commands-file", str(commands)))
    assert code == 2
    assert _states(notes, _FIRST) == ["inbox"] and _assigned(repo) == [_FIRST]
    assert _last_subject(notes) == "chore: unassign 1 entry"

    commands.write_text(json.dumps({"prepare": ["true"]}), encoding="utf-8")
    code, created, stderr = _create(capsys, repo, _FIRST, extra=("--commands-file", str(commands)))
    assert code == 0, stderr
    assert created["started_wis"] == [_FIRST] and _states(notes, _FIRST) == ["processing"]


def test_adding_narrowing_and_discarding_move_wis_with_the_allocation(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in (_FIRST, _SECOND, _THIRD):
        write_awi(notes, name)
    git_repository.commit_all(notes, "WI")
    code, _created, stderr = _create(capsys, repo, _FIRST, _SECOND)
    assert code == 0, stderr

    code, added, stderr = _create(capsys, repo, _FIRST, _SECOND, _THIRD)
    assert code == 0, stderr
    assert added["started_wis"] == [_THIRD]

    code, narrowed, stderr = _create(capsys, repo, _FIRST, _THIRD)
    assert code == 0, stderr
    assert narrowed["returned_wis"] == [_SECOND]
    assert _last_subject(notes) == "chore: unassign 1 entry"
    assert _states(notes, _FIRST, _SECOND, _THIRD) == ["processing", "inbox", "processing"]

    code, kept, _stderr = _invoke(capsys, "delete", "--lane", _LANE)
    assert code == 1 and "--discard" in kept["retained"][0]["reason"]
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", _LANE, "--discard")
    assert code == 0, stderr
    assert deleted["returned_wis"] == [_FIRST, _THIRD]
    assert _last_subject(notes) == "chore: unassign 2 entries"
    assert _states(notes, _FIRST, _SECOND, _THIRD) == ["inbox", "inbox", "inbox"]


def test_delegate_takes_over_and_keeps_its_wis(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    code, _created, stderr = _create(capsys, repo, _FIRST)
    assert code == 0, stderr

    _converse(monkeypatch, "worker", owner="parent")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "start-processing", _FIRST, "--target-repo=github.com/example/repo"])
    assert result.value.code == 0
    capsys.readouterr()
    taken = _data(notes, _FIRST)["owner"]
    assert taken["session"] == "worker"

    _converse(monkeypatch, "parent")
    code, added, stderr = _create(capsys, repo, _FIRST, _SECOND)
    assert code == 0, stderr
    assert added["started_wis"] == [_SECOND] and "dropped_wis" not in added
    assert _data(notes, _FIRST)["owner"] == taken

    code, narrowed, stderr = _create(capsys, repo, _SECOND)
    assert code == 0, stderr
    assert narrowed["returned_wis"] == [_FIRST]
    assert _last_subject(notes) == "chore: return 1 entry to inbox"


def test_wi_left_by_an_ended_delegate_is_assigned_and_operated(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_awi(notes, _FIRST)
    git_repository.commit_all(notes, "WI")
    _converse(monkeypatch, "ended")
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "start-processing", _FIRST, "--target-repo=github.com/example/repo"])
    assert result.value.code == 0
    capsys.readouterr()
    assert _data(notes, _FIRST)["owner"]["kind"] == "delegate"

    monkeypatch.delenv(delegated_session.DELEGATED_SESSION_ENV)
    _converse(monkeypatch, "sup")
    monkeypatch.setattr(lease, "_supervisor_state", lambda: ("sup", True))
    monkeypatch.setattr(session_launchers, "read_launcher", lambda _path: "sup")
    phase = session_registry.Resolution.RUNNING
    monkeypatch.setattr(session_registry, "resolve", lambda *_a, **_k: session_registry.SessionResolution(phase))
    code, _created, stderr = _create(capsys, repo, _FIRST)
    assert code == 2 and "別の会話か場所が処理中" in stderr

    phase = session_registry.Resolution.TERMINAL
    code, _created, stderr = _create(capsys, repo, _FIRST)
    assert code == 0, stderr
    assert _assigned(repo) == [_FIRST]

    _converse(monkeypatch, "worker", owner="sup")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "start-processing", _FIRST, "--target-repo=github.com/example/repo"])
    assert result.value.code == 0, capsys.readouterr().err
    assert _data(notes, _FIRST)["owner"]["session"] == "worker"


@pytest.mark.parametrize("refusals", [1, 3])
def test_refused_push_is_reported_only_when_every_attempt_fails(
    tmp_path: pathlib.Path, notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str], refusals: int
) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    git_repository.run_git(notes, "remote", "add", "origin", str(remote))
    write_awi(notes, _FIRST)
    git_repository.commit_all(notes, "WI")
    git_repository.run_git(notes, "push", "--quiet", "-u", "origin", "main")
    reject_pushes(remote, "cannot lock ref 'refs/heads/main'", times=refusals)

    code, created, stderr = _create(capsys, repo, _FIRST)

    if refusals == 1:
        assert code == 0 and created["started_wis"] == [_FIRST], stderr
        assert "失敗:" not in stderr and "再実行" not in stderr and "rejected" not in stderr
    else:
        assert code == 2 and stderr.count("失敗:") == 1, stderr
        assert "リモートが拒否したため" in stderr and "次の操作: 同じ操作を再実行する" in stderr
        assert _states(notes, _FIRST) == ["inbox"]


def _share(tmp_path: pathlib.Path, notes: pathlib.Path) -> pathlib.Path:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    git_repository.run_git(notes, "remote", "add", "origin", str(remote))
    git_repository.run_git(notes, "push", "--quiet", "-u", "origin", "main")
    elsewhere = tmp_path / "elsewhere"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(elsewhere))
    return elsewhere


def _count_plans(
    monkeypatch: pytest.MonkeyPatch, after_first: Callable[[], None] = lambda: None
) -> tuple[list[lane_claims.Claims], list[None]]:
    snapshot, pull = lane_claims._snapshot, sync.pull
    plans: list[lane_claims.Claims] = []
    pulls: list[None] = []

    def planned(*args: Any, **kwargs: Any) -> lane_claims.Claims:
        plans.append(snapshot(*args, **kwargs))
        if len(plans) == 1:
            after_first()
        return plans[-1]

    def pulled(*args: Any, **kwargs: Any) -> None:
        pulls.append(None)
        pull(*args, **kwargs)

    monkeypatch.setattr(lane_claims, "_snapshot", planned)
    monkeypatch.setattr(sync, "pull", pulled)
    return plans, pulls


def test_claim_synchronizes_and_plans_once(
    tmp_path: pathlib.Path, notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_awi(notes, _FIRST)
    git_repository.commit_all(notes, "WI")
    elsewhere = _share(tmp_path, notes)
    plans, pulls = _count_plans(monkeypatch)

    claims = lane_claims.claim([_FIRST], frozenset({"parent"}))

    assert claims.started == (_FIRST,) and (len(plans), len(pulls)) == (1, 1)
    git_repository.run_git(elsewhere, "pull", "--quiet")
    assert _states(elsewhere, _FIRST) == ["processing"]


@pytest.mark.parametrize("change", ["started", "question"])
def test_claim_replans_when_another_place_pushes_after_planning(
    tmp_path: pathlib.Path, notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    elsewhere = _share(tmp_path, notes)

    def push_elsewhere() -> None:
        if change == "started":
            _start_elsewhere(elsewhere, _SECOND)
        else:
            write_uwi(elsewhere, _QUESTION)
            write_awi(elsewhere, _SECOND, depends_on=(_QUESTION,))
        git_repository.commit_all(elsewhere, "別の場所の更新")
        git_repository.run_git(elsewhere, "push", "--quiet")

    plans, pulls = _count_plans(monkeypatch, push_elsewhere)
    claims = lane_claims.claim([_FIRST, _SECOND], frozenset({"parent"}))

    assert [plan.started for plan in plans] == [(_FIRST, _SECOND), (_FIRST,)] and len(pulls) == 2
    assert claims.started == (_FIRST,)
    if change == "started":
        assert [name for name, _reason in claims.taken] == [_SECOND]
    else:
        assert claims.not_started == ((_SECOND, "dependency-unmet-external"),)
    assert set(lease.held("parent", notes)) == {_FIRST}
    git_repository.run_git(elsewhere, "pull", "--quiet")
    assert _states(elsewhere, _FIRST, _SECOND) == ["processing", "processing" if change == "started" else "inbox"]


def test_claim_whose_push_keeps_failing_stays_owned_instead_of_failing(tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    write_awi(notes, _FIRST)
    git_repository.commit_all(notes, "WI")
    _share(tmp_path, notes)
    git_repository.run_git(notes, "config", "remote.origin.pushurl", str(tmp_path / "unreachable.git"))

    claims = lane_claims.claim([_FIRST], frozenset({"parent"}))

    assert claims.taken == () and claims.not_started == ()
    assert _states(notes, _FIRST) == ["processing"]
    assert set(lease.current_leases(notes, [_FIRST])) == {_FIRST}


def test_claim_refuses_wi_of_unregistered_branch(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_awi(notes, _FIRST)
    path.write_text(path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ntarget_branch: removed\n"))
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    settings = config_repositories.BranchSettings(branches=("main",), default_branch="main", merge_from={})
    monkeypatch.setattr(config, "repository_branch_settings", lambda: {"github.com/example/repo": settings})
    claims = lane_claims.claim([_FIRST, _SECOND], frozenset({"parent"}))
    assert claims.started == (_SECOND,)
    assert claims.not_started == ((_FIRST, "branch-unregistered"),)
    assert _states(notes, _FIRST, _SECOND) == ["inbox", "processing"]


def _group(notes: pathlib.Path, name: str, *, state: str) -> None:
    path = write_awi(notes, name, state=state)
    text = path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\nmerge_branch: handoff/group\n", 1)
    path.write_text(text, encoding="utf-8")


def test_adding_wi_beside_unfinished_group_member_is_rejected(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _group(notes, _FIRST, state="adopted")
    _group(notes, _SECOND, state="inbox")
    write_awi(notes, _THIRD)
    git_repository.commit_all(notes, "WI")
    _start_elsewhere(notes, _SECOND)
    git_repository.commit_all(notes, "別の担当の所有")

    code, _, stderr = _create(capsys, repo, _FIRST, _THIRD)

    assert code == 2 and f"同じmerge_branchの未終了のWIが不足（handoff/group: {_SECOND}）" in stderr
    assert not _record_path(repo).exists()


def test_lane_does_not_retry_over_an_edit_staged_during_push(
    tmp_path: pathlib.Path, notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    git_repository.run_git(notes, "remote", "add", "origin", str(remote))
    target = write_awi(notes, _FIRST)
    git_repository.commit_all(notes, "WI")
    git_repository.run_git(notes, "push", "--quiet", "-u", "origin", "main")
    hook = remote / "hooks" / "pre-receive"
    relative = target.relative_to(notes).as_posix()
    hook.write_text(
        "#!/bin/sh\nset -e\ntest ! -f first || exit 0\ntouch first\nunset $(git rev-parse --local-env-vars)\n"
        f'cd "{notes.as_posix()}"\necho draft >> {relative}\ngit add -- {relative}\necho final >> {relative}\nexit 1\n',
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)

    code, _created, stderr = _create(capsys, repo, _FIRST)

    assert code != 0, stderr
    assert _states(notes, _FIRST) == ["inbox"]
    assert git_repository.git_output(notes, "show", f":{relative}").endswith("draft")
    assert target.read_text(encoding="utf-8").endswith("draft\nfinal\n")


@pytest.mark.parametrize("session", ["parent", "integrator"], ids=["same-conversation", "another-conversation"])
@pytest.mark.parametrize("queued", [True, False], ids=["waiting-in-queue", "returned-by-queue"])
def test_a_wi_handed_to_the_queue_is_not_returned_by_reassignment(
    notes: pathlib.Path,
    repo: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    session: str,
    queued: bool,
) -> None:
    for name in (_FIRST, _SECOND, _THIRD):
        write_awi(notes, name)
    git_repository.commit_all(notes, "WI")
    code, created, stderr = _create(capsys, repo, _FIRST, _SECOND)
    assert code == 0, stderr
    path = pathlib.Path(created["record_path"])
    handoff = {"merge_branch": "handoff/lane", "head": "0" * 40, "finished": [_FIRST], "unfinished": [_SECOND]}
    path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | {"handoff": handoff}), encoding="utf-8")
    entry = entry_path(notes, _FIRST)
    text = entry.read_text(encoding="utf-8")
    if queued:
        text = text.replace("type: awi\n", "type: awi\nmerge_branch: handoff/lane\n", 1)
    entry.write_text(text.replace("session: parent", f"session: {session}"), encoding="utf-8")
    git_repository.commit_all(notes, "取り込み担当が処理する")
    if session == "integrator":
        monkeypatch.setattr(lease, "held", lambda _session, _notes: {})

    if queued:
        code, kept, stderr = _create(capsys, repo, _FIRST, _SECOND, _THIRD)
        assert code == 0 and "dropped_wis" not in kept, stderr
    elif session == "integrator":
        code, _, stderr = _create(capsys, repo, _FIRST, _SECOND, _THIRD)
        assert code == 2 and "別の会話が所有して処理中" in stderr
        return
    code, narrowed, stderr = _create(capsys, repo, _SECOND)
    assert code == 0, stderr
    assert (_FIRST in narrowed.get("returned_wis", [])) is not queued
    assert _states(notes, _FIRST, _SECOND) == ["processing" if queued else "inbox", "processing"]
