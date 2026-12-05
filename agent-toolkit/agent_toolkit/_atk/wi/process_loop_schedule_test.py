import json
import pathlib
import subprocess
import sys
import time
import types
from collections.abc import Iterator
from typing import Any

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import lane
from agent_toolkit._atk.config_settings import ConfiguredRepository
from agent_toolkit._atk.wi import process_loop_checks, process_loop_log, process_loop_observe, process_loop_schedule
from agent_toolkit._common import process_loop_session, state_paths
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke, _selection

_START = 1_000_000.0
_SESSION = "circuit-session"


def test_service_observation_keeps_only_shared_service_problems(monkeypatch):
    rows = (
        "公開バージョン: 1.2.3",
        "atk serve: 公開バージョンと不一致（未反映）",
        "agents_server: バージョンを取得できません",
        "CLIが選ぶ隔離領域: 公開バージョンと不一致",
    )
    monkeypatch.setattr(
        process_loop_observe.process_tree,
        "run_with_timeout",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, stdout="\n".join(rows)),
    )
    assert process_loop_observe.observe_service_versions() == rows[1:3]


def test_background_check_is_reaped_without_waiting_for_next_check(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(process_loop_observe, "atk_command", lambda *_: [sys.executable, "-c", "raise SystemExit(7)"])
    child = process_loop_checks._spawn([], tmp_path, "check.log")  # pylint: disable=protected-access
    try:
        deadline = time.monotonic() + 5
        while child.returncode is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert child.returncode == 7
        assert (tmp_path / "check.log").is_file()
    finally:
        child.wait(timeout=3)


def _context(
    *,
    repositories: tuple[process_loop_observe.RepositoryObservation, ...] = (),
    version_mismatches: tuple[str, ...] = (),
    new_work: tuple[tuple[str, str], ...] = (),
) -> process_loop_observe.Context:
    return process_loop_observe.Context(_START, True, repositories, version_mismatches, new_work)


def _kinds(items: list[process_loop_observe.Item]) -> list[str]:
    return [item.kind for item in items]


@pytest.mark.parametrize(
    ("elapsed", "supported", "expected"),
    [
        (10799, True, 0),
        (10800, True, 1),
        (71999, True, 1),
        (72000, True, 2),
        (72000, False, 0),
    ],
)
def test_rotate_after_three_and_twenty_hours_only_when_rotation_is_supported(elapsed, supported, expected):
    context = process_loop_observe.Context(segment_started_at=_START, supports_rotation=supported)
    items = process_loop_observe.evaluate(_START + elapsed, context)
    assert _kinds(items) == ["rotate"] * expected
    assert len({item.id for item in items}) == expected


def _repo(count: int, oldest_at: float, oid: str = "a" * 40) -> process_loop_observe.RepositoryObservation:
    return process_loop_observe.RepositoryObservation("repo", count, oid, oldest_at)


@pytest.mark.parametrize(
    ("count", "age", "due"),
    [(1, 0, False), (9, 8999, False), (10, 0, True), (1, 9000, True)],
)
def test_publish_reports_unpublished_integrations_and_whether_the_generic_deadline_passed(count, age, due):
    now = _START + 9500
    items = process_loop_observe.evaluate(now, _context(repositories=(_repo(count, now - age),)))
    assert _kinds(items) == ["publish"]
    assert ("未達" in items[0].text) == (not due)
    assert items[0].id.endswith(f":{int(due)}")


def test_publish_id_changes_only_when_the_state_changes():
    now = _START + 60
    first = process_loop_observe.evaluate(now, _context(repositories=(_repo(2, now - 100),)))
    later = process_loop_observe.evaluate(now + 60, _context(repositories=(_repo(3, now - 100),)))
    due = process_loop_observe.evaluate(now + 9000, _context(repositories=(_repo(3, now - 100),)))
    assert first[0].id == later[0].id != due[0].id
    assert not process_loop_observe.evaluate(now, _context(repositories=(_repo(0, now),)))


@pytest.fixture
def tokyo_time(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    yield lambda day, hour, minute=0: time.mktime((2026, 12, day, hour, minute, 0, 0, 0, -1))
    monkeypatch.undo()
    time.tzset()


def test_release_check_follows_wall_clock_slots(tokyo_time):
    observation = process_loop_observe.RepositoryObservation("repo", unreleased_at=tokyo_time(4, 9))

    def release_ids(now: float) -> list[str]:
        items = process_loop_observe.evaluate(now, _context(repositories=(observation,)))
        return [item.id for item in items if item.kind == "release_check"]

    assert release_ids(tokyo_time(5, 6, 59)) == ["release:repo:20261204-17"]
    assert release_ids(tokyo_time(5, 7)) == release_ids(tokyo_time(5, 10, 59)) == ["release:repo:20261205-08"]
    assert release_ids(tokyo_time(5, 11)) == ["release:repo:20261205-12"]
    assert release_ids(tokyo_time(5, 16)) == release_ids(tokyo_time(6, 6)) == ["release:repo:20261205-17"]


def test_release_slot_waits_for_changes_after_cutoff_but_urgent_does_not(tokyo_time):
    late = process_loop_observe.RepositoryObservation("repo", unreleased_at=tokyo_time(5, 7, 30))
    slot = process_loop_observe.evaluate(tokyo_time(5, 8), _context(repositories=(late,)))
    assert [item.kind for item in slot if item.kind == "release_check"] == []
    urgent = process_loop_observe.RepositoryObservation(
        "repo", unreleased_at=tokyo_time(5, 7, 30), unreleased_urgent=("20261205-073000-001.md",)
    )
    items = process_loop_observe.evaluate(tokyo_time(5, 8), _context(repositories=(urgent,)))
    items = [item for item in items if item.kind == "release_check"]
    assert len(items) == 1
    assert items[0].id.startswith("release:repo:urgent:") and "20261205-073000-001.md" in items[0].text

    def urgent_ids(now: float) -> list[str]:
        later = process_loop_observe.evaluate(now, _context(repositories=(urgent,)))
        return [item.id for item in later if item.kind == "release_check" and ":urgent:" in item.id]

    assert urgent_ids(tokyo_time(5, 8, 29)) == [items[0].id]
    assert urgent_ids(tokyo_time(5, 8, 30)) != [items[0].id]


def test_version_mismatch_and_new_work_items_are_stable():
    context = _context(version_mismatches=("agents_server: 不一致",), new_work=(("awi:x.md", "処理可能な新着AWI x.md"),))
    items = process_loop_observe.evaluate(_START, context)
    assert _kinds(items) == ["version_mismatch", "new_work"]
    assert items == process_loop_observe.evaluate(_START + 600, context)
    assert items[1].id == "new_work:awi:x.md"


def test_merge_awis_repeat_without_ordering_other_work():
    context = process_loop_observe.Context(
        _START,
        True,
        version_mismatches=("atk serve: 不一致",),
        new_work=(("awi:m.md", "処理可能な新着AWI m.md"), ("awi:x.md", "処理可能な新着AWI x.md")),
        merges=(("m.md", "github.com/o/r"),),
    )
    first = process_loop_observe.evaluate(_START + 60, context)
    assert _kinds(first) == ["version_mismatch", "new_work", "merge"]
    assert "m.md" in first[-1].text and "一時停止の対象外" in first[-1].text
    assert "通常の着手順" in first[-1].text
    assert [item.id for item in first if item.kind == "new_work"] == ["new_work:awi:x.md"]
    same = process_loop_observe.evaluate(_START + process_loop_observe.INSPECTION_INTERVAL_SECONDS - 1, context)
    later = process_loop_observe.evaluate(_START + process_loop_observe.INSPECTION_INTERVAL_SECONDS, context)
    assert same[-1].id == first[-1].id
    assert later[-1].id != first[-1].id


def test_observe_merges_selects_inbox_merge_awis_of_loop_targets(monkeypatch, tmp_path):
    from agent_toolkit._atk.wi import entries, uwi_scan, wait  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    def body(source: str, merge: bool) -> str:
        branch = "merge_branch: implement/x\n" if merge else ""
        return f"---\ntarget_repo: github.com/o/r\ntype: awi\nsource: {source}\n{branch}---\n\n# 題\n"

    rows = [
        (tmp_path / "a.md", "github.com/o/r", body("implement", True), "inbox", "awi"),
        (tmp_path / "b.md", "github.com/o/r", body("implement", False), "inbox", "awi"),
        (tmp_path / "c.md", "github.com/o/r", body("add-awi-by-user", True), "inbox", "awi"),
    ]
    calls: list[tuple[Any, ...]] = []

    def iter_entries(notes, states, targets, entry_type, **kwargs):
        calls.append((notes, tuple(states), tuple(targets), entry_type, kwargs))
        return iter(rows)

    monkeypatch.setattr(uwi_scan, "private_notes_root", lambda: tmp_path)
    monkeypatch.setattr(entries, "iter_entries", iter_entries)
    monkeypatch.setattr(wait, "index_path", lambda notes: notes / "index")
    monkeypatch.setattr(wait, "index_stamp", lambda _path: "stamp-1")
    monkeypatch.setattr(
        process_loop_observe, "configured_repositories", lambda: (types.SimpleNamespace(repo_id="github.com/o/r"),)
    )
    state: dict[str, Any] = {}
    assert process_loop_schedule._observe_merges(state) == (("a.md", "github.com/o/r"),)  # pylint: disable=protected-access
    assert calls[0][1:4] == (("inbox",), ("github.com/o/r",), "awi")
    assert process_loop_schedule._observe_merges(state) == (("a.md", "github.com/o/r"),)  # pylint: disable=protected-access
    assert len(calls) == 1


@pytest.fixture(name="observed")
def _observed(monkeypatch):
    """外部の照会を差し替え、判定の状態ファイルを実際に読み書きする。  pyfltr: allow-comment"""
    observation = {"repos": (), "versions": ()}
    monkeypatch.setattr(process_loop_observe, "host_version", lambda _engine: "1.0.0")
    monkeypatch.setattr(process_loop_schedule, "_record_baseline", dict)
    monkeypatch.setattr(process_loop_observe, "configured_repositories", lambda: observation["repos"])
    monkeypatch.setattr(process_loop_observe, "observe_service_versions", lambda: observation["versions"])
    return observation


def _begin(observed, now: float = _START, *, supported: bool = True) -> None:
    del observed
    process_loop_schedule.begin_segment(now, supports_rotation=supported, engine="claude")


def test_first_observation_is_deferred_and_delivered_once_per_session(observed):
    observed["versions"] = ("atk serve: 公開バージョンと不一致（未反映）",)
    _begin(observed)
    assert not process_loop_schedule.take_for_launch()
    assert not process_loop_schedule.pending(_SESSION)
    process_loop_schedule.refresh(_START + 1)
    signal = process_loop_schedule.take_signal(_SESSION) or ""
    assert process_loop_schedule.HEADING in signal and "不一致" in signal
    assert process_loop_schedule.take_signal(_SESSION) is None
    process_loop_schedule.refresh(_START + 10800)
    signal = process_loop_schedule.take_signal(_SESSION) or ""
    assert "区切りの時機" in signal and "不一致" not in signal
    assert process_loop_schedule.take_signal(_SESSION) is None
    assert _kinds(process_loop_schedule.pending("other-session")) == ["rotate", "version_mismatch"]


def test_old_observation_cannot_publish_into_new_segment(observed):
    _begin(observed)

    def observed_after_rotation():
        _begin(observed, _START + 2)
        return ("古い区間の不一致",)

    process_loop_schedule.refresh(_START + 1, observe_versions=observed_after_rotation)
    assert not process_loop_schedule.pending(_SESSION)
    process_loop_schedule.refresh(_START + 3)
    assert not process_loop_schedule.pending(_SESSION)


def test_connection_rotation_is_delivered_once_and_probes_are_spaced_across_segments(observed):
    _begin(observed)
    assert process_loop_schedule.claim_payg_probe(_START, 10)
    assert process_loop_schedule.record_connection_switch(_START, "imminent")
    assert "新たな作業は始めず" in (process_loop_schedule.take_signal(_SESSION) or "")
    process_loop_schedule.refresh(_START + 1)
    assert process_loop_schedule.take_signal(_SESSION) is None
    process_loop_schedule.begin_segment(_START + 2, supports_rotation=True, engine="claude", preserve_integrations=True)
    assert not process_loop_schedule.record_connection_switch(_START, "payg_budget")
    assert not process_loop_schedule.claim_payg_probe(_START, 310)
    assert not process_loop_schedule.claim_payg_probe(_START + 2, 309)
    assert process_loop_schedule.claim_payg_probe(_START + 2, 310)
    assert process_loop_schedule.record_connection_switch(_START + 2, "imminent")
    process_loop_schedule.begin_segment(_START + 3, supports_rotation=True, engine="claude", preserve_integrations=True)
    assert process_loop_schedule.record_connection_switch(_START + 3, "payg_budget")
    assert "週予算" in (process_loop_schedule.take_signal(_SESSION) or "")


def test_new_segment_starts_a_new_rotation_interval(observed):
    _begin(observed)
    process_loop_schedule.refresh(_START + 10800)
    assert process_loop_schedule.take_signal(_SESSION)
    _begin(observed, _START + 10900)
    process_loop_schedule.refresh(_START + 10960)
    assert process_loop_schedule.take_signal(_SESSION) is None


def test_unsupported_rotation_still_delivers_other_items(observed):
    observed["versions"] = ("agents_server: 公開バージョンと不一致（未反映）",)
    _begin(observed, supported=False)
    process_loop_schedule.refresh(_START + 72000)
    signal = process_loop_schedule.take_for_launch()
    assert "不一致" in signal and "区切り" not in signal


def test_delivered_ids_are_kept_for_three_sessions():
    for index in range(5):
        process_loop_schedule.mark_delivered(f"s{index}", [f"id-{index}"])
    state = process_loop_schedule._read()  # pylint: disable=protected-access
    assert list(state["delivered"]) == ["s2", "s3", "s4"]


def test_render_stays_within_limit_and_counts_the_rest():
    items = [process_loop_observe.Item(f"id{index}", "new_work", "", "長" * 400) for index in range(20)]
    text = process_loop_schedule.render(items)
    assert len(text) <= process_loop_schedule.RENDER_LIMIT
    assert "ほか" in text and "件は次の配送で示す" in text


def _push_branch(repository: pathlib.Path, branch: str) -> None:
    git_repository.run_git(repository, "push", "--quiet", "origin", f"{branch}:{branch}")


def test_observe_repository_counts_unpublished_wis_and_unreleased_commits(tmp_path, monkeypatch):
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    work = git_repository.init_repository(tmp_path / "work", initial_branch="main", origin=str(origin), commit_message="init")
    _push_branch(work, "main")
    git_repository.run_git(work, "checkout", "--quiet", "-b", "develop")
    (work / "published.txt").write_text("公開済み\n", encoding="utf-8")
    git_repository.commit_all(work, "feat: 公開済み\n\nWI: published.md")
    _push_branch(work, "develop")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    git_repository.run_git(work, "remote", "set-head", "origin", "main")
    git_repository.commit_all(work, "feat: 1\n\nWI: a.md")
    git_repository.commit_all(work, "fix: 2\n\nWI: a.md")
    git_repository.commit_all(work, "chore: 3")
    git_repository.commit_all(work, "feat: 4\n\nWI: b.md")
    repo = types.SimpleNamespace(worktree=work, branch="develop", key="repo")
    observed = process_loop_observe.observe_repository(repo)
    assert observed is not None
    assert observed.unpublished_wis == 2
    assert observed.oldest_unpublished == git_repository.git_output(work, "rev-parse", "HEAD~3")
    assert observed.unreleased_at is not None
    released = process_loop_observe.observe_repository(types.SimpleNamespace(worktree=work, branch="main", key="repo"))
    assert released is not None and released.unreleased_at is None and released.unpublished_wis == 0

    notes = tmp_path / "notes"
    month = notes / "2026" / "12"
    month.mkdir(parents=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    urgent = "20261202-193800-001.md"
    urgent_path = month / urgent
    urgent_path.write_text("---\ntype: awi\ntarget_repo: repo\npriority: urgent\n---\n", encoding="utf-8")
    before = process_loop_observe.observe_repository(repo)
    assert before is not None and before.unpublished_urgent == ()
    git_repository.commit_all(work, f"fix: 優先\n\nWI: {urgent}")
    current = process_loop_observe.observe_repository(repo)
    assert current is not None and current.oldest_unpublished == observed.oldest_unpublished
    assert current.unpublished_urgent == (urgent,)
    assert observed.oldest_unpublished_at is not None
    now = observed.oldest_unpublished_at + 60
    previous = process_loop_observe.Context(now, False, (observed,))
    active = process_loop_observe.Context(now, False, (current,))
    previous_notice = process_loop_observe.evaluate(now, previous)[0]
    current_notice = process_loop_observe.evaluate(now, active)[0]
    repeat_notice = process_loop_observe.evaluate(now + 60, active)[0]
    assert previous_notice.id != current_notice.id == repeat_notice.id
    assert urgent in current_notice.text and "未達" in current_notice.text
    assert "優先の根拠と解除条件を確認する" in current_notice.text
    assert "期限を待たず" not in current_notice.text
    urgent_path.write_text(
        "---\ntype: awi\ntarget_repo: repo\npriority: urgent\n---\n## 優先の根拠\n\n公開が止まっている。復旧時に解除する。\n",
        encoding="utf-8",
    )
    same_priority = process_loop_observe.observe_repository(repo)
    assert same_priority is not None
    updated = process_loop_observe.evaluate(now, process_loop_observe.Context(now, False, (same_priority,)))[0]
    assert updated == current_notice
    urgent_path.write_text("---\ntype: awi\ntarget_repo: other\npriority: urgent\n---\n", encoding="utf-8")
    different_target = process_loop_observe.observe_repository(repo)
    assert different_target is not None and different_target.unpublished_urgent == ()
    assert current.unreleased_urgent == ()
    urgent_path.write_text("---\ntype: awi\ntarget_repo: repo\npriority: urgent\n---\n", encoding="utf-8")
    _push_branch(work, "develop")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    pushed = process_loop_observe.observe_repository(repo)
    assert pushed is not None and pushed.unreleased_urgent == (urgent,)


def test_observe_repository_ignores_release_merged_back_into_develop(tmp_path):
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    work = git_repository.init_repository(tmp_path / "work", initial_branch="main", origin=str(origin), commit_message="init")
    git_repository.run_git(work, "branch", "develop")
    git_repository.commit_all(work, "chore(release): 採番")
    _push_branch(work, "main")
    git_repository.run_git(work, "checkout", "--quiet", "develop")
    git_repository.run_git(work, "merge", "--quiet", "--no-ff", "--no-edit", "main")
    _push_branch(work, "develop")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    git_repository.run_git(work, "remote", "set-head", "origin", "main")
    observed = process_loop_observe.observe_repository(types.SimpleNamespace(worktree=work, branch="develop", key="repo"))
    assert observed is not None and observed.unreleased_at is None


def test_unleased_processing_asks_the_orchestrator_once_per_set():
    now = _START + 60
    first = process_loop_observe.evaluate(now, process_loop_observe.Context(_START, False, unleased=("a.md",)))
    (item,) = [item for item in first if item.kind == "unleased_processing"]
    assert "a.md" in item.text and "atk wi return-to-inbox" in item.text
    again = process_loop_observe.evaluate(now + 600, process_loop_observe.Context(_START, False, unleased=("a.md",)))
    assert [entry.id for entry in again if entry.kind == "unleased_processing"] == [item.id]
    grown = process_loop_observe.evaluate(now, process_loop_observe.Context(_START, False, unleased=("a.md", "b.md")))
    assert [entry.id for entry in grown if entry.kind == "unleased_processing"] != [item.id]


def test_observe_repository_counts_content_only_in_a_merge_resolution(tmp_path):
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    work = git_repository.init_repository(tmp_path / "work", initial_branch="main", origin=str(origin), commit_message="init")
    released, candidate = git_repository.diverging_resolutions(work)
    git_repository.run_git(work, "push", "--quiet", "origin", f"{released}:refs/heads/main", f"{candidate}:refs/heads/develop")
    git_repository.run_git(work, "checkout", "--quiet", "-b", "develop", candidate)
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    git_repository.run_git(work, "remote", "set-head", "origin", "main")
    observed = process_loop_observe.observe_repository(types.SimpleNamespace(worktree=work, branch="develop", key="repo"))
    assert observed is not None and observed.unreleased_at is not None


def test_release_merged_into_develop_is_published_without_waiting_for_wis(tmp_path):
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    work = git_repository.init_repository(tmp_path / "work", initial_branch="main", origin=str(origin), commit_message="init")
    git_repository.run_git(work, "branch", "develop")
    _push_branch(work, "develop")
    git_repository.commit_all(work, "chore(release): 採番")
    _push_branch(work, "main")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    git_repository.run_git(work, "remote", "set-head", "origin", "main")
    git_repository.run_git(work, "checkout", "--quiet", "develop")
    repo = types.SimpleNamespace(worktree=work, branch="develop", key="repo")
    before = process_loop_observe.observe_repository(repo)
    assert before is not None and before.unpublished_release is None
    git_repository.run_git(work, "merge", "--quiet", "--no-ff", "--no-edit", "origin/main")

    observed = process_loop_observe.observe_repository(repo)

    release = git_repository.git_output(work, "rev-parse", "origin/main")
    assert observed is not None and observed.unpublished_wis == 0 and observed.unpublished_release == release
    assert observed.oldest_unpublished_at is not None
    now = observed.oldest_unpublished_at + 60
    publish = [
        item
        for item in process_loop_observe.evaluate(now, process_loop_observe.Context(now, False, (observed,)))
        if item.kind == "publish"
    ]
    assert len(publish) == 1 and release in publish[0].id and "期限を待たず" in publish[0].text and "達した" in publish[0].text
    _push_branch(work, "develop")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    published = process_loop_observe.observe_repository(repo)
    assert published is not None and published.unpublished_release is None


def test_inspection_and_publication_keep_the_integrated_branch_after_lane_cleanup(
    tmp_path, observed, orchestrator, monkeypatch, capsys
):
    del orchestrator
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    work = git_repository.init_repository(
        tmp_path / "work", initial_branch="develop", origin=str(origin), commit_message="init"
    )
    _push_branch(work, "develop")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    git_repository.run_git(work, "remote", "set-head", "origin", "develop")
    upstream_head = git_repository.git_output(work, "rev-parse", "origin/develop")
    integration = tmp_path / "integration"
    git_repository.run_git(work, "worktree", "add", "--no-track", "-b", "integration", str(integration), "origin/develop")
    integrated_head = git_repository.commit_all(integration, "fix: ready\n\nWI: 20261203-100634-001.md")
    repo = ConfiguredRepository("demo", work, work / ".git", "develop")
    observed["repos"] = (repo,)
    selection = tmp_path / "selection.yaml"
    _selection(selection)
    document = yaml.safe_load(selection.read_text(encoding="utf-8"))
    document["初回配分"] = {"候補WI": ["20261203-100634-001.md"], "レーン割当": {}, "不可分成分": []}
    selection.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    _begin(observed)
    assert process_loop_schedule.inspection_evidence() == ({}, [])

    monkeypatch.setenv(lane.SESSION_ENV, _SESSION)
    code, record, stderr = _invoke(
        capsys, "create", "--integration-worktree", str(integration), "--selection-file", str(selection), "--lane", "lane-01"
    )
    assert code == 0 and record["integration_worktree"] == str(integration), stderr
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not pathlib.Path(record["record_path"]).exists()
    process_loop_schedule.refresh(_START + 30)
    selections, [unconfirmed] = process_loop_schedule.inspection_evidence()
    assert selections == {"demo@develop": selection}
    assert unconfirmed.kind == "publication_check" and "追跡先" in unconfirmed.text
    assert str(integration) in unconfirmed.text
    git_repository.run_git(integration, "branch", "--set-upstream-to", "origin/develop")
    process_loop_schedule.refresh(_START + 45)
    _, [recovered] = process_loop_schedule.inspection_evidence()
    assert recovered.kind == "publish" and integrated_head in recovered.text

    other_selection = tmp_path / "one-shot-selection.yaml"
    other_selection.write_text(selection.read_text(encoding="utf-8"), encoding="utf-8")
    other_checkout = tmp_path / "one-shot-checkout"
    git_repository.run_git(work, "worktree", "add", "--track", "-b", "one-shot", str(other_checkout), "origin/develop")
    with monkeypatch.context() as once:
        once.setenv(process_loop_session.ONCE_ENV, "1")
        code, _, stderr = _invoke(
            capsys,
            "create",
            "--integration-worktree",
            str(other_checkout),
            "--selection-file",
            str(other_selection),
            "--lane",
            "lane-01",
        )
        assert code == 0, stderr
        code, _, stderr = _invoke(capsys, "delete", "--lane", "lane-01")
        assert code == 0, stderr
    assert process_loop_schedule.inspection_evidence()[0] == selections
    process_loop_schedule.begin_segment(_START + 60, supports_rotation=True, engine="claude", preserve_integrations=True)
    assert process_loop_schedule.inspection_evidence() == (selections, [])
    process_loop_schedule.refresh(_START + 61)
    selections, [publish] = process_loop_schedule.inspection_evidence()
    assert selections == {"demo@develop": selection}
    assert str(integration) in publish.text and integrated_head in publish.text and upstream_head in publish.text
    assert "履歴が分岐" not in publish.text
    with pytest.raises(SystemExit) as ended:
        atk.main(["wi", "process-loop", "status"])
    assert ended.value.code == 0
    status = dict(line.split(": ", 1) for line in capsys.readouterr().out.splitlines() if ": " in line)
    assert json.loads(status["巡回の選定原本"]) == {"demo@develop": str(selection)}
    assert integrated_head in status["直近の公開観測"] and upstream_head in status["直近の公開観測"]

    git_repository.run_git(integration, "branch", "--unset-upstream")
    process_loop_schedule.refresh(_START + 90)
    with pytest.raises(SystemExit) as ended:
        atk.main(["wi", "process-loop", "status"])
    assert ended.value.code == 0
    status = dict(line.split(": ", 1) for line in capsys.readouterr().out.splitlines() if ": " in line)
    [unconfirmed] = json.loads(status["直近の公開観測"])
    assert unconfirmed["kind"] == "publication_check" and unconfirmed["target"] == "demo@develop"
    assert str(integration) in unconfirmed["text"] and "追跡先" in unconfirmed["text"]
    git_repository.run_git(integration, "branch", "--set-upstream-to", "origin/develop")

    new_upstream = git_repository.commit_all(work, "fix: already published elsewhere")
    _push_branch(work, "develop")
    process_loop_schedule.refresh(_START + 120)
    _, [diverged] = process_loop_schedule.inspection_evidence()
    assert diverged.id != publish.id and "履歴が分岐" in diverged.text and new_upstream in diverged.text

    git_repository.run_git(integration, "merge", "--no-edit", "origin/develop")
    process_loop_schedule.refresh(_START + 180)
    _, [adjusted] = process_loop_schedule.inspection_evidence()
    assert adjusted.id != diverged.id and "履歴が分岐" not in adjusted.text
    git_repository.run_git(integration, "push", "origin", "integration:develop")
    process_loop_schedule.refresh(_START + 240)
    assert process_loop_schedule.inspection_evidence() == (selections, [])

    _begin(observed, _START + 300)
    assert process_loop_schedule.inspection_evidence() == ({}, [])


@pytest.mark.parametrize("failure", ["checkout", "upstream", "worktree", "remote_ref", "history"])
def test_publication_observation_failure_does_not_create_candidate(tmp_path, monkeypatch, failure):
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    work = git_repository.init_repository(
        tmp_path / "work", initial_branch="develop", origin=str(origin), commit_message="init"
    )
    _push_branch(work, "develop")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    integration = tmp_path / "integration"
    git_repository.run_git(work, "worktree", "add", "--track", "-b", "integration", str(integration), "origin/develop")
    git_repository.commit_all(integration, "fix: waiting\n\nWI: 20261203-100634-001.md")
    repo = ConfiguredRepository("demo", work, work / ".git", "develop")
    checkout = process_loop_observe.IntegrationCheckout(integration, "integration", tmp_path / "selection.yaml")
    if failure == "checkout":
        git_repository.run_git(integration, "checkout", "--detach")
    elif failure == "upstream":
        git_repository.run_git(integration, "branch", "--unset-upstream")
    elif failure == "worktree":
        git_repository.run_git(work, "worktree", "remove", str(integration))
    elif failure == "remote_ref":
        git_repository.run_git(work, "update-ref", "-d", "refs/remotes/origin/develop")
    else:
        original_git = process_loop_observe.run_git
        monkeypatch.setattr(
            process_loop_observe, "run_git", lambda cwd, *args: None if args[0] == "log" else original_git(cwd, *args)
        )
    observed = process_loop_observe.observe_repository(repo, checkout)
    assert observed.publication is None and not observed.unpublished_wis
    reason = {
        "checkout": "checkout",
        "upstream": "追跡先",
        "worktree": "worktree",
        "remote_ref": "refs/remotes/origin/develop",
        "history": "履歴を取得できない",
    }
    assert observed.publication_problem is not None and reason[failure] in observed.publication_problem
    [notice] = process_loop_observe.evaluate(_START, process_loop_observe.Context(_START, False, (observed,)))
    assert notice.kind == "publication_check" and "公開状況は未確認" in notice.text


@pytest.fixture(name="orchestrator")
def _orchestrator(monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", _SESSION)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SESSION)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.usefixtures("orchestrator")
def test_wait_returns_on_instruction_and_times_out_otherwise(capsys):
    clock = _Clock()
    assert process_loop_schedule.wait_for_signal(30, clock=clock, sleep=clock.sleep) == 3
    assert clock.now >= 30
    body = "公開を急ぐ"
    process_loop_log.append_instruction(body, origin="user")
    process_loop_log.append_instruction(body, origin="agent", session_id="inspect-session", sender_action="inspect")
    process_loop_log.instruction_path().write_text(body, encoding="utf-8")
    assert process_loop_schedule.wait_for_signal(30, clock=clock, sleep=clock.sleep) == 0
    output = capsys.readouterr().out
    assert output.count(body) == 3
    assert all(output.count(f'origin="{origin}"') == 1 for origin in ("user", "agent", "unknown"))
    assert 'sender-session="inspect-session"' in output and 'sender-action="inspect"' in output
    assert output.count("<forwarded-user-input ") == 1
    assert not process_loop_log.read_instructions()


@pytest.mark.usefixtures("orchestrator")
def test_wait_returns_when_items_appear(observed, capsys):
    _begin(observed)
    process_loop_schedule.take_for_launch()
    clock = _Clock()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        process_loop_schedule.refresh(_START + 10800)

    assert process_loop_schedule.wait_for_signal(1800, clock=clock, sleep=sleep) == 0
    assert "区切りの時機" in capsys.readouterr().out


@pytest.mark.parametrize("excluded", ["delegated", "once", "unidentified"])
@pytest.mark.usefixtures("orchestrator")
def test_wait_rejects_conversations_other_than_the_orchestrator(monkeypatch, excluded):
    if excluded == "delegated":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    elif excluded == "once":
        monkeypatch.setenv(process_loop_session.ONCE_ENV, "1")
    else:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "another")
    process_loop_log.append_instruction("届けない")
    assert process_loop_schedule.wait_for_signal(1) == 1
    assert process_loop_log.read_instructions() == [process_loop_log.Instruction("届けない")]


class _Process:
    pid = 4242

    def __init__(self) -> None:
        self.running = True

    def poll(self) -> int | None:
        return None if self.running else 0

    def wait(self) -> int:
        while self.running:
            time.sleep(0.01)
        return 0


@pytest.fixture(name="popen")
def _popen(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> Iterator[list[tuple[list[str], pathlib.Path, _Process]]]:
    """起動の外部境界であるsubprocess.Popenだけを差し替え、起動した子を記録する。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(process_loop_checks, "_inspection", None)
    monkeypatch.setattr(process_loop_checks, "_alert_checks", {})
    spawned: list[tuple[list[str], pathlib.Path, _Process]] = []

    def popen(command, **kwargs):
        spawned.append((list(command), kwargs["cwd"], _Process()))
        return spawned[-1][2]

    monkeypatch.setattr(subprocess, "Popen", popen)
    yield spawned
    for _, _, process in spawned:
        process.running = False


def test_inspection_launches_one_process_at_a_time(popen, tmp_path):
    assert process_loop_checks.launch_inspection(tmp_path)
    assert not process_loop_checks.launch_inspection(tmp_path)
    popen[0][2].running = False
    assert process_loop_checks.launch_inspection(tmp_path)
    assert len(popen) == 2
    assert all(
        command[-5:] == ["--args", "inspect", "--work-dir", str(tmp_path), "agent-toolkit:process-loop"]
        for command, *_ in popen
    )


def test_alert_checks_launch_once_per_worktree_without_overlap(monkeypatch, popen, tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    repos = [
        types.SimpleNamespace(worktree=first, branch="develop"),
        types.SimpleNamespace(worktree=first, branch="master"),
        types.SimpleNamespace(worktree=second, branch=None),
    ]
    monkeypatch.setattr(process_loop_observe, "configured_repositories", lambda: repos)
    assert process_loop_checks.launch_alert_checks() == 2
    assert [(command[-4:], cwd) for command, cwd, _ in popen] == [
        (["check-alerts", "--periodic", "--target-repo", str(first)], first),
        (["check-alerts", "--periodic", "--target-repo", str(second)], second),
    ]
    popen[0][2].running = False
    assert process_loop_checks.launch_alert_checks() == 1
    assert popen[-1][1] == first


def test_alert_checks_survive_configuration_error(monkeypatch, popen):
    def broken():
        raise ValueError("登録先のGit作業ツリーを解決できない")

    monkeypatch.setattr(process_loop_observe, "configured_repositories", broken)
    assert process_loop_checks.launch_alert_checks() == 0
    assert not popen


def test_review_batch_launch_failure_is_logged_not_raised(monkeypatch, popen, tmp_path):
    def refuse(*_args, **_kwargs):
        raise OSError("起動できない")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert not process_loop_checks.launch_review_batch(tmp_path)
    assert not popen


def test_spawned_children_do_not_inherit_the_orchestrator_identity(monkeypatch, popen, tmp_path):
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", _SESSION)
    captured: dict[str, Any] = {}
    popen_fake = subprocess.Popen

    def capture(command, **kwargs):
        captured.update(kwargs, command=command)
        return popen_fake(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", capture)
    process_loop_checks.launch_review_batch(tmp_path)
    assert captured["command"][-4:] == ["run-skill", "--args", "batch", "agent-toolkit:review-session"]
    assert "AGENT_TOOLKIT_PROCESS_LOOP_SESSION" not in captured["env"]
    assert "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID" not in captured["env"]


@pytest.mark.usefixtures("orchestrator")
def test_public_wait_and_instruct_body_file(tmp_path, capsys):
    from agent_toolkit import atk  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    with pytest.raises(SystemExit, match="3"):
        atk.main(["wi", "process-loop", "wait", "--timeout", "0"], home=tmp_path)
    body = tmp_path / "指示.md"
    body.write_text("点検で見つけた異常: レーンの返却が未検収\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "process-loop", "instruct", "--body-file", str(body)], home=tmp_path)
    capsys.readouterr()
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "process-loop", "wait"], home=tmp_path)
    assert "レーンの返却が未検収" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="1"):
        atk.main(["wi", "process-loop", "instruct", "本文", "--body-file", str(body)], home=tmp_path)


def test_publication_check_identity_follows_the_reason_and_not_the_clock() -> None:
    def notice(problem: str, now: float) -> str:
        observation = process_loop_observe.RepositoryObservation("repo", publication_problem=problem)
        [item] = process_loop_observe.evaluate(now, process_loop_observe.Context(_START, False, (observation,)))
        return item.id

    assert notice("追跡先が無い", _START) == notice("追跡先が無い", _START + 3600)
    assert notice("追跡先が無い", _START) != notice("履歴を取得できない", _START)
