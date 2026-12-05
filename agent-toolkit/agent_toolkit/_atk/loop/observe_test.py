"""常駐スケジューラーの登録リポジトリの観測（`observe_repository`）と通知の判定（`evaluate`）の試験。  pyfltr: allow-comment"""

import pathlib
import subprocess
import time
import types

import pytest

from agent_toolkit._atk.config_settings import ConfiguredRepository
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import observe
from agent_toolkit._testing import git_repository

_START = 1_000_000.0


def _kinds(items: list[observe.Notice]) -> list[str]:
    return [item.kind for item in items]


def test_service_observation_keeps_only_shared_service_problems(monkeypatch):
    rows = (
        "公開バージョン: 1.2.3",
        "atk serve: 公開バージョンと不一致（未反映）",
        "agents_server: バージョンを取得できません",
        "CLIが選ぶ隔離領域: 公開バージョンと不一致",
    )
    monkeypatch.setattr(
        observe.process_tree,
        "run_with_timeout",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, stdout="\n".join(rows)),
    )
    assert observe.service_versions() == rows[1:3]


def _repo(count: int, oldest_at: float, oid: str = "a" * 40) -> observe.RepositoryObservation:
    return observe.RepositoryObservation("repo", count, oid, oldest_at)


@pytest.mark.parametrize(
    ("count", "age", "due"),
    [(1, 0, False), (9, 8999, False), (10, 0, True), (1, 9000, True)],
)
def test_publish_reports_unpublished_integrations_and_whether_the_generic_deadline_passed(count, age, due):
    now = _START + 9500
    items = observe.evaluate(now, (_repo(count, now - age),), ())
    assert _kinds(items) == ["publish"]
    assert ("未達" in items[0].text) == (not due)
    assert items[0].id.endswith(f":{int(due)}")


def test_publish_id_changes_only_when_the_state_changes():
    now = _START + 60
    first = observe.evaluate(now, (_repo(2, now - 100),), ())
    later = observe.evaluate(now + 60, (_repo(3, now - 100),), ())
    due = observe.evaluate(now + 9000, (_repo(3, now - 100),), ())
    assert first[0].id == later[0].id != due[0].id
    assert not observe.evaluate(now, (_repo(0, now),), ())


@pytest.fixture
def tokyo_time(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    yield lambda day, hour, minute=0: time.mktime((2026, 12, day, hour, minute, 0, 0, 0, -1))
    monkeypatch.undo()
    time.tzset()


def test_release_check_follows_wall_clock_slots(tokyo_time):
    observation = observe.RepositoryObservation("repo", unreleased_at=tokyo_time(4, 9))

    def release_ids(now: float) -> list[str]:
        items = observe.evaluate(now, (observation,), ())
        return [item.id for item in items if item.kind == "release_check"]

    assert release_ids(tokyo_time(5, 6, 59)) == ["release:repo:20261204-17"]
    assert release_ids(tokyo_time(5, 7)) == release_ids(tokyo_time(5, 10, 59)) == ["release:repo:20261205-08"]
    assert release_ids(tokyo_time(5, 11)) == ["release:repo:20261205-12"]
    assert release_ids(tokyo_time(5, 16)) == release_ids(tokyo_time(6, 6)) == ["release:repo:20261205-17"]


def test_release_slot_waits_for_changes_after_cutoff_but_urgent_does_not(tokyo_time):
    late = observe.RepositoryObservation("repo", unreleased_at=tokyo_time(5, 7, 30))
    slot = observe.evaluate(tokyo_time(5, 8), (late,), ())
    assert [item.kind for item in slot if item.kind == "release_check"] == []
    urgent = observe.RepositoryObservation(
        "repo", unreleased_at=tokyo_time(5, 7, 30), unreleased_urgent=("20261205-073000-001.md",)
    )
    items = observe.evaluate(tokyo_time(5, 8), (urgent,), ())
    items = [item for item in items if item.kind == "release_check"]
    assert len(items) == 1
    assert items[0].id.startswith("release:repo:urgent:") and "20261205-073000-001.md" in items[0].text

    def urgent_ids(now: float) -> list[str]:
        later = observe.evaluate(now, (urgent,), ())
        return [item.id for item in later if item.kind == "release_check" and ":urgent:" in item.id]

    assert urgent_ids(tokyo_time(5, 8, 29)) == [items[0].id]
    assert urgent_ids(tokyo_time(5, 8, 30)) != [items[0].id]


def test_version_mismatch_items_are_stable():
    items = observe.evaluate(_START, (), ("agents_server: 不一致",))
    assert _kinds(items) == ["version_mismatch"]
    assert items == observe.evaluate(_START + 600, (), ("agents_server: 不一致",))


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
    observed = observe.observe_repository(repo)
    assert observed is not None
    assert observed.unpublished_wis == 2
    assert observed.oldest_unpublished == git_repository.git_output(work, "rev-parse", "HEAD~3")
    assert observed.unreleased_at is not None
    released = observe.observe_repository(types.SimpleNamespace(worktree=work, branch="main", key="repo"))
    assert released is not None and released.unreleased_at is None and released.unpublished_wis == 0

    notes = tmp_path / "notes"
    month = notes / "2026" / "12"
    month.mkdir(parents=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    urgent = "20261202-193800-001.md"
    urgent_path = month / urgent
    urgent_path.write_text("---\ntype: awi\ntarget_repo: repo\npriority: urgent\n---\n", encoding="utf-8")
    before = observe.observe_repository(repo)
    assert before is not None and before.unpublished_urgent == ()
    git_repository.commit_all(work, f"fix: 優先\n\nWI: {urgent}")
    current = observe.observe_repository(repo)
    assert current is not None and current.oldest_unpublished == observed.oldest_unpublished
    assert current.unpublished_urgent == (urgent,)
    assert observed.oldest_unpublished_at is not None
    now = observed.oldest_unpublished_at + 60
    previous = (observed,)
    active = (current,)
    previous_notice = observe.evaluate(now, previous, ())[0]
    current_notice = observe.evaluate(now, active, ())[0]
    repeat_notice = observe.evaluate(now + 60, active, ())[0]
    assert previous_notice.id != current_notice.id == repeat_notice.id
    assert urgent in current_notice.text and "未達" in current_notice.text
    assert "優先の根拠と解除条件を確認する" in current_notice.text
    assert "期限を待たず" not in current_notice.text
    urgent_path.write_text(
        "---\ntype: awi\ntarget_repo: repo\npriority: urgent\n---\n## 優先の根拠\n\n公開が止まっている。復旧時に解除する。\n",
        encoding="utf-8",
    )
    same_priority = observe.observe_repository(repo)
    assert same_priority is not None
    updated = observe.evaluate(now, (same_priority,), ())[0]
    assert updated == current_notice
    urgent_path.write_text("---\ntype: awi\ntarget_repo: other\npriority: urgent\n---\n", encoding="utf-8")
    different_target = observe.observe_repository(repo)
    assert different_target is not None and different_target.unpublished_urgent == ()
    assert current.unreleased_urgent == ()
    urgent_path.write_text("---\ntype: awi\ntarget_repo: repo\npriority: urgent\n---\n", encoding="utf-8")
    _push_branch(work, "develop")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    pushed = observe.observe_repository(repo)
    assert pushed is not None and pushed.unreleased_urgent == (urgent,)


def test_release_notice_carries_the_branch_candidate_and_the_default_branch_as_its_destination(tmp_path):
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    work = git_repository.init_repository(tmp_path / "work", initial_branch="main", origin=str(origin), commit_message="init")
    _push_branch(work, "main")
    git_repository.run_git(work, "checkout", "--quiet", "-b", "develop")
    (work / "x.txt").write_text("x\n", encoding="utf-8")
    git_repository.commit_all(work, "feat: x\n\nWI: x.md")
    _push_branch(work, "develop")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    git_repository.run_git(work, "remote", "set-head", "origin", "main")
    candidate = git_repository.git_output(work, "rev-parse", "HEAD")
    # 観測の後に系統へ入ったcommitは、この便の候補に含めない。  # pyfltr: allow-comment
    observed = observe.observe_repository(types.SimpleNamespace(worktree=work, branch="develop", key="repo@develop"))
    git_repository.commit_all(work, "feat: y\n\nWI: y.md")
    _push_branch(work, "develop")
    assert observed.unreleased_at is not None
    (notice,) = [n for n in observe.evaluate(observed.unreleased_at + 2 * 86400, (observed,), ()) if n.action == "release"]
    goal = observe._item(notice, observed).goal  # pylint: disable=protected-access
    assert goal == m.PublishGoal(checkout=str(work), branch="develop", oid=candidate, remote="origin", ref="refs/heads/main")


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
    observed = observe.observe_repository(types.SimpleNamespace(worktree=work, branch="develop", key="repo"))
    assert observed is not None and observed.unreleased_at is None


def test_observe_repository_counts_content_only_in_a_merge_resolution(tmp_path):
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    work = git_repository.init_repository(tmp_path / "work", initial_branch="main", origin=str(origin), commit_message="init")
    released, candidate = git_repository.diverging_resolutions(work)
    git_repository.run_git(work, "push", "--quiet", "origin", f"{released}:refs/heads/main", f"{candidate}:refs/heads/develop")
    git_repository.run_git(work, "checkout", "--quiet", "-b", "develop", candidate)
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    git_repository.run_git(work, "remote", "set-head", "origin", "main")
    observed = observe.observe_repository(types.SimpleNamespace(worktree=work, branch="develop", key="repo"))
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
    before = observe.observe_repository(repo)
    assert before is not None and before.unpublished_release is None
    git_repository.run_git(work, "merge", "--quiet", "--no-ff", "--no-edit", "origin/main")

    observed = observe.observe_repository(repo)

    release = git_repository.git_output(work, "rev-parse", "origin/main")
    assert observed is not None and observed.unpublished_wis == 0 and observed.unpublished_release == release
    assert observed.oldest_unpublished_at is not None
    now = observed.oldest_unpublished_at + 60
    publish = [item for item in observe.evaluate(now, (observed,), ()) if item.kind == "publish"]
    assert len(publish) == 1 and release in publish[0].id and "期限を待たず" in publish[0].text and "達した" in publish[0].text
    _push_branch(work, "develop")
    git_repository.run_git(work, "fetch", "--quiet", "origin")
    published = observe.observe_repository(repo)
    assert published is not None and published.unpublished_release is None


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
    checkout = observe.IntegrationCheckout(integration, "integration")
    if failure == "checkout":
        git_repository.run_git(integration, "checkout", "--detach")
    elif failure == "upstream":
        git_repository.run_git(integration, "branch", "--unset-upstream")
    elif failure == "worktree":
        git_repository.run_git(work, "worktree", "remove", str(integration))
    elif failure == "remote_ref":
        git_repository.run_git(work, "update-ref", "-d", "refs/remotes/origin/develop")
    else:
        original_git = observe.run_git
        monkeypatch.setattr(observe, "run_git", lambda cwd, *args: None if args[0] == "log" else original_git(cwd, *args))
    observed = observe.observe_repository(repo, checkout)
    assert observed.publication is None and not observed.unpublished_wis
    reason = {
        "checkout": "checkout",
        "upstream": "追跡先",
        "worktree": "worktree",
        "remote_ref": "refs/remotes/origin/develop",
        "history": "履歴を取得できない",
    }
    assert observed.publication_problem is not None and reason[failure] in observed.publication_problem
    [notice] = observe.evaluate(_START, (observed,), ())
    assert notice.kind == "publication_check" and "公開状況は未確認" in notice.text


def test_publication_check_identity_follows_the_reason_and_not_the_clock() -> None:
    def notice(problem: str, now: float) -> str:
        observation = observe.RepositoryObservation("repo", publication_problem=problem)
        [item] = observe.evaluate(now, (observation,), ())
        return item.id

    assert notice("追跡先が無い", _START) == notice("追跡先が無い", _START + 3600)
    assert notice("追跡先が無い", _START) != notice("履歴を取得できない", _START)
