"""公開の観測・起動・検収を、実際のGit（bare remoteと統合先worktree）とファイルで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import typing

import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import launches, observe, publications
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.wi import process_loop_observe
from agent_toolkit._testing import lane_agents_support
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git

NOW = 1_800_000_000.0


@pytest.fixture(name="two_branches")
def _two_branches(tmp_path: pathlib.Path) -> dict[str, pathlib.Path]:
    """developを主checkout、masterを別worktreeでcheckoutし、両方に未公開のcommitを1件ずつ持つ。  pyfltr: allow-comment"""
    remote = tmp_path / "remote.git"
    run_git(tmp_path, "init", "--quiet", "--bare", str(remote))
    main = init_repository(
        tmp_path / "main", initial_branch="develop", origin=str(remote), files={"a": "1"}, commit_message="init"
    )
    run_git(main, "push", "--quiet", "-u", "origin", "develop")
    run_git(main, "branch", "master")
    run_git(main, "push", "--quiet", "-u", "origin", "master")
    linked = tmp_path / "master-checkout"
    run_git(main, "worktree", "add", "--quiet", str(linked), "master")
    (main / "d").write_text("d", encoding="utf-8")
    commit_all(main, "develop\n\nWI: d.md")
    (linked / "m").write_text("m", encoding="utf-8")
    commit_all(linked, "master\n\nWI: m.md")
    return {"remote": remote, "main": main, "linked": linked}


def _repo(paths: dict[str, pathlib.Path], branch: str) -> config_settings.ConfiguredRepository:
    return config_settings.ConfiguredRepository("r", paths["main"], paths["main"] / ".git", branch, "develop")


def _goal(paths: dict[str, pathlib.Path], branch: str) -> m.PublishGoal:
    observation = observe._observe_repository(_repo(paths, branch))  # pylint: disable=protected-access
    item = process_loop_observe.Item(f"publish:r@{branch}:x:1", "publish", f"r@{branch}", "公開", "publish")
    goal = observe._item(item, observation).goal  # pylint: disable=protected-access
    assert goal is not None
    return goal


def test_each_branch_gets_the_checkout_that_has_it_and_only_its_ref_is_checked(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    master, develop = _goal(two_branches, "master"), _goal(two_branches, "develop")
    assert (master.checkout, master.ref) == (str(two_branches["linked"].resolve()), "refs/heads/master")
    assert master.oid == git_output(two_branches["linked"], "rev-parse", "HEAD")
    assert (develop.checkout, develop.ref) == (str(two_branches["main"].resolve()), "refs/heads/develop")
    assert publications.goal_problem(master) is None and publications.goal_problem(develop) is None
    assert "checkout" in (publications.goal_problem(master.model_copy(update={"checkout": develop.checkout})) or "")

    monkeypatch.setattr(publications, "ci_state", lambda worktree, remote, sha, branch: ("success", f"{branch}のCIが成功した"))
    before = git_output(two_branches["remote"], "rev-parse", "refs/heads/develop")
    # 担当が統合先checkoutの追跡先へpushした（公開の担当の操作の代わり）。  # pyfltr: allow-comment
    run_git(pathlib.Path(master.checkout), "push", "--quiet")

    assert git_output(two_branches["remote"], "rev-parse", "refs/heads/master") == master.oid
    assert git_output(two_branches["remote"], "rev-parse", "refs/heads/develop") == before
    accepted = publications._check_publish(master)  # pylint: disable=protected-access
    assert (accepted["verdict"], accepted["tip"]) == ("ok", master.oid) and "masterのCIが成功した" in accepted["detail"]
    rejected = publications._check_publish(develop)  # pylint: disable=protected-access
    assert (rejected["verdict"], rejected["stage"]) == ("failed", "push")


def test_start_runs_the_worker_in_the_goal_checkout_and_names_the_push_target(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    goal = _goal(two_branches, "master")
    pub = m.Publication(
        key="publish:r@master",
        uid="publish-1",
        kind="publish",
        target="r@master",
        trigger="t",
        phase="working",
        since=NOW,
        goal=goal,
    )
    agents = lane_agents_support.Agents(tmp_path / "agents")
    monkeypatch.setattr(publications, "repository", lambda target: _repo(two_branches, "master"))
    monkeypatch.setattr(publications.children, "atk", agents)
    monkeypatch.setattr(launches.children, "atk", agents)
    monkeypatch.setattr(publications.children, "ensure_service", lambda session: None)
    monkeypatch.setattr(publications.loop_store, "root", lambda: tmp_path / "state")

    outcome, session = publications._start(pub, "sched")  # pylint: disable=protected-access
    assert outcome == "ok" and agents.started == [session]
    (submit,) = [call for call in agents.calls if call[:2] == ["agents", "start-submit"]]
    arguments = json.loads(pathlib.Path(submit[-1]).read_text(encoding="utf-8"))["arguments"]
    assert arguments["cwd"] == goal.checkout
    assert "originのrefs/heads/master" in arguments["extra_params"]["プロジェクト固有の公開後の操作"]
    # 応答を失って同じ操作をやり直しても、同じ要求IDの記録から同じ担当を返し、2人目を起こさない。  # pyfltr: allow-comment
    assert publications._start(pub, "sched") == ("ok", session)  # pylint: disable=protected-access
    assert agents.started == [session]

    # 統合先checkoutが目標のブランチを外れていたら、担当を起こさない。  # pyfltr: allow-comment
    run_git(pathlib.Path(goal.checkout), "checkout", "--quiet", "--detach")
    outcome, detail = publications._start(pub.model_copy(update={"launches": 1}), "sched")  # pylint: disable=protected-access
    assert outcome == "refused" and "一致しない" in detail and agents.started == [session]


def _reflect(goal: m.PublishGoal) -> m.Publication:
    return m.Publication(
        key="reflect:r", uid="reflect-1", kind="reflect", target="r", trigger="t", phase="verifying", since=NOW, goal=goal
    )


def test_reflect_is_accepted_only_when_the_evidence_names_a_checkout_that_reaches_the_goal(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(publications.loop_store, "root", lambda: tmp_path / "state")
    goal = _goal(two_branches, "master")
    pub = _reflect(goal)
    assert publications.check_reflect(pub)["verdict"] == "failed"

    path = publications.evidence_path(pub)
    path.parent.mkdir(parents=True)

    def write(**evidence: typing.Any) -> dict[str, str]:
        path.write_text(json.dumps(evidence), encoding="utf-8")
        return publications.check_reflect(pub)

    base = {"result": "reflected", "exit_code": 0, "version": "2.0.0", "seconds": 3}
    behind = write(**base, checkout=str(two_branches["main"]), oid="0" * 40)
    assert behind["verdict"] == "failed" and "含まない" in behind["detail"]
    assert write(**{**base, "exit_code": 1}, checkout=goal.checkout)["verdict"] == "failed"
    reached = write(**base, checkout=goal.checkout, oid=goal.oid)
    assert (reached["verdict"], reached["tip"]) == ("ok", goal.oid) and "2.0.0" in reached["detail"]
    assert write(result="no_procedure")["verdict"] == "ok"


def _run(
    path: str,
    *,
    branch: str = "develop",
    event: str = "push",
    status: str = "completed",
    conclusion: str | None = "success",
    run_id: int = 1,
) -> dict[str, typing.Any]:
    return {
        "id": run_id,
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "head_sha": "s" * 40,
        "head_branch": branch,
        "event": event,
        "status": status,
        "conclusion": conclusion,
    }


CI = ".github/workflows/ci.yaml"
DOCS = ".github/workflows/docs.yaml"
WORKFLOWS = publications.PushWorkflows(required=frozenset({CI}), optional=frozenset({DOCS}))


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        pytest.param([], "pending", id="runが無い"),
        pytest.param(
            [_run(CI, branch="master"), _run(".github/workflows/release.yaml", event="workflow_run")],
            "pending",
            id="別ブランチと別イベントの成功だけでは合格しない",
        ),
        pytest.param(
            [_run(CI), _run(CI, branch="feature", event="pull_request", conclusion="failure")],
            "success",
            id="無関係な失敗は数えない",
        ),
        pytest.param([_run(CI, status="in_progress", conclusion=None)], "pending", id="実行中"),
        pytest.param([_run(CI, conclusion="failure")], "failure", id="必須の失敗"),
        pytest.param([_run(CI), _run(DOCS, conclusion="failure")], "failure", id="実行されたpaths条件付きの失敗"),
        pytest.param([_run(CI, conclusion="failure"), _run(CI, run_id=2)], "success", id="同じworkflowは新しいrunで決める"),
        pytest.param([_run(CI), _run(DOCS, conclusion="skipped")], "success", id="skippedは合格"),
    ],
)
def test_ci_counts_only_the_push_runs_of_the_target_branch_until_the_required_set_is_complete(
    runs: list[dict[str, typing.Any]], expected: str
) -> None:
    assert publications.ci_verdict(runs, sha="s" * 40, branch="develop", workflows=WORKFLOWS)[0] == expected


def test_push_workflows_are_read_from_the_commit(tmp_path: pathlib.Path) -> None:
    files = {
        f"{publications._WORKFLOWS}/ci.yaml": "on:\n  push:\n    branches: [develop, 'release/**']\n",  # pylint: disable=protected-access
        f"{publications._WORKFLOWS}/all.yml": "on: [push, pull_request]\n",  # pylint: disable=protected-access
        f"{publications._WORKFLOWS}/docs.yaml": "on:\n  push:\n    paths: ['docs/**']\n",  # pylint: disable=protected-access
        f"{publications._WORKFLOWS}/master.yaml": "on:\n  push:\n    branches: [master]\n",  # pylint: disable=protected-access
        f"{publications._WORKFLOWS}/tags.yaml": "on:\n  push:\n    tags: ['v*']\n",  # pylint: disable=protected-access
        f"{publications._WORKFLOWS}/pr.yaml": "on: pull_request\n",  # pylint: disable=protected-access
        f"{publications._WORKFLOWS}/not-develop.yaml": "on:\n  push:\n    branches: ['**', '!develop']\n",  # pylint: disable=protected-access
    }
    repo = init_repository(tmp_path / "r", files=files, commit_message="ci")
    sha = git_output(repo, "rev-parse", "HEAD")
    found = publications.push_workflows(repo, sha, "develop")
    assert found is not None
    prefix = publications._WORKFLOWS  # pylint: disable=protected-access
    assert found.required == {f"{prefix}/ci.yaml", f"{prefix}/all.yml"}
    assert found.optional == {f"{prefix}/docs.yaml"}
    assert publications.push_workflows(repo, sha, "release/1.0") == publications.PushWorkflows(
        frozenset({f"{prefix}/ci.yaml", f"{prefix}/all.yml", f"{prefix}/not-develop.yaml"}), frozenset({f"{prefix}/docs.yaml"})
    )
    bare = init_repository(tmp_path / "none", files={"a": "1"}, commit_message="init")
    assert publications.push_workflows(bare, git_output(bare, "rev-parse", "HEAD"), "develop") is None


def test_observation_reports_only_differences_and_checks_on_the_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    goal = m.PublishGoal(checkout="/w", branch="develop", oid="a" * 40, ref="refs/heads/develop")
    pub = m.Publication(
        key="publish:t",
        uid="u",
        kind="publish",
        target="t",
        trigger="x",
        phase="working",
        since=NOW,
        session_id="s-pub",
        goal=goal,
    )
    state = m.LoopState(scheduler_id="x", publications={pub.key: pub})
    statuses = {"s-pub": "running"}
    monkeypatch.setattr(publications.sessions, "status", lambda session_id, _scheduler: statuses.get(session_id))
    monkeypatch.setattr(publications, "repository", lambda target: target)
    monkeypatch.setattr(publications, "check", lambda pub, repo: {"verdict": "pending", "detail": f"{repo}のCIが実行中"})

    assert publications.observe(state, NOW) == []
    statuses["s-pub"] = "completed"
    ((_key, body),) = publications.observe(state, NOW)
    assert (body.session, body.session_id, body.check) == ("ended", "s-pub", None)

    verifying = state.model_copy(
        update={"publications": {pub.key: pub.model_copy(update={"phase": "verifying", "checked_at": NOW})}}
    )
    assert publications.observe(verifying, NOW + publications.publication_rules.VERIFY_INTERVAL_SECONDS - 1) == []
    ((_key, body),) = publications.observe(verifying, NOW + publications.publication_rules.VERIFY_INTERVAL_SECONDS)
    assert body.check is not None and body.check.detail == "tのCIが実行中"
    # 反映の証拠はローカルの事実なので、担当の終了の直後に確かめる。  # pyfltr: allow-comment
    reflect = pub.model_copy(update={"key": "reflect:t", "kind": "reflect", "phase": "verifying", "checked_at": NOW})
    assert len(publications.observe(m.LoopState(scheduler_id="x", publications={reflect.key: reflect}), NOW)) == 1
