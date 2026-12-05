"""公開の観測・起動・検収を、実際のGit（bare remoteと統合先worktree）とファイルで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import subprocess
import typing

import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import launches, machine, observe, publication_rules, publications
from agent_toolkit._atk.loop import model as m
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
    item = observe.Notice(f"publish:r@{branch}:x:1", "publish", f"r@{branch}", "公開", "publish")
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
    accepted = publications._check_publish(master, _repo(two_branches, "master"))  # pylint: disable=protected-access
    assert (accepted["verdict"], accepted["tip"]) == ("ok", master.oid) and "masterのCIが成功した" in accepted["detail"]
    rejected = publications._check_publish(develop, _repo(two_branches, "develop"))  # pylint: disable=protected-access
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


def test_reflect_is_checked_on_the_registered_checkout_and_the_running_versions_not_on_the_evidence(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(publications.loop_store, "root", lambda: tmp_path / "state")
    running: list[str | None] = [None]
    monkeypatch.setattr(publications, "running_versions_problem", lambda goal: running[0])
    main, linked = two_branches["main"], two_branches["linked"]
    # 反映先は登録のcheckout（main）。目標は別のworktree（linked）にしか無いcommitである。  # pyfltr: allow-comment
    elsewhere = m.PublishGoal(
        checkout=str(main), branch="develop", oid=git_output(linked, "rev-parse", "HEAD"), ref="refs/heads/develop"
    )
    pub = _reflect(elsewhere)
    assert publications.check_reflect(pub)["verdict"] == "failed"

    path = publications.evidence_path(pub)
    path.parent.mkdir(parents=True)

    def write(target: m.Publication, **evidence: typing.Any) -> dict[str, str]:
        path.write_text(json.dumps(evidence), encoding="utf-8")
        return publications.check_reflect(target)

    reflected = {"result": "reflected", "exit_code": 0, "version": "2.0.0", "seconds": 3}
    # 担当が目標を含む別のcheckoutを名乗っても、手順が無いと申告しても、  # pyfltr: allow-comment
    # 登録のcheckoutが目標に届かなければ閉じない。  # pyfltr: allow-comment
    assert write(pub, **reflected, checkout=str(linked))["verdict"] == "failed"
    assert write(pub, result="no_procedure")["verdict"] == "failed"

    reached = _reflect(elsewhere.model_copy(update={"oid": git_output(main, "rev-parse", "HEAD")}))
    assert write(reached, **{**reflected, "exit_code": 1})["verdict"] == "failed"
    accepted = write(reached, **reflected)
    assert (accepted["verdict"], accepted["tip"]) == ("ok", reached.goal.oid if reached.goal else "")
    assert write(reached, result="no_procedure")["verdict"] == "ok"
    running[0] = "agents_server: 公開バージョンと不一致（未反映）"
    stale = write(reached, **reflected)
    assert stale["verdict"] == "pending" and "不一致" in stale["detail"]


@pytest.mark.parametrize("hung", ["ls-remote", "fetch"])
def test_timed_out_remote_query_reaches_the_machine_as_an_unconfirmed_push_and_escalates_after_the_limit(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch, hung: str
) -> None:
    goal = _goal(two_branches, "develop")
    repo = _repo(two_branches, "develop")
    monkeypatch.setattr(publications, "repository", lambda target: repo)
    real = publications.git_command.run

    def hanging(args: list[str], *rest: typing.Any, **options: typing.Any) -> typing.Any:
        if args[0] == hung:
            raise subprocess.TimeoutExpired(["git", *args], options.get("timeout") or 0)
        if args[0] == "ls-remote":
            # 公開先が統合先の知らないcommitまで進んでいて、取得（fetch）が要る。  # pyfltr: allow-comment
            return subprocess.CompletedProcess(args, 0, f"{'f' * 40}\t{goal.ref}\n", "")
        return real(args, *rest, **options)

    monkeypatch.setattr(publications.git_command, "run", hanging)
    pub = m.Publication(
        key="publish:r@develop",
        uid="p",
        kind="publish",
        target="r@develop",
        trigger="t",
        phase="verifying",
        since=NOW,
        goal=goal,
    )
    state = m.LoopState(scheduler_id="x", last_seq=1, last_report_at=NOW, publications={pub.key: pub})
    late = NOW + publication_rules.VERIFY_LIMIT_SECONDS + 1
    ((key, body),) = publications.observe(state, late, reflects=False)
    assert body.check is not None and (body.check.verdict, body.check.stage) == ("pending", "push")
    assert hung in body.check.detail

    after = machine.step(state, m.Event(seq=2, at=late, key=key, body=body)).state
    assert (after.publications[pub.key].phase, after.publications[pub.key].stage) == ("escalated", "push_unconfirmed")


def test_reflect_is_checked_against_a_later_accepted_publication_that_the_worker_already_reached(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(publications.loop_store, "root", lambda: tmp_path / "state")
    main, linked = two_branches["main"], two_branches["linked"]
    a = m.PublishGoal(
        checkout=str(main), branch="develop", oid=git_output(main, "rev-parse", "HEAD^"), ref="refs/heads/develop"
    )
    b = a.model_copy(update={"oid": git_output(main, "rev-parse", "HEAD")})
    elsewhere = a.model_copy(update={"oid": git_output(linked, "rev-parse", "HEAD")})
    # 稼働版はBまで切り替わっている（反映の担当のupdate-dotfilesがBまでpullした）。  # pyfltr: allow-comment
    monkeypatch.setattr(publications, "running_versions_problem", lambda goal: None if goal.oid == b.oid else "不一致")
    pub = _reflect(a)
    path = publications.evidence_path(pub)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"result": "reflected", "exit_code": 0, "seconds": 3}), encoding="utf-8")

    promoted = publications.check(pub, _repo(two_branches, "develop"), b)
    assert promoted["verdict"] == "ok" and m.PublishGoal.model_validate(promoted["reflect"]) == b
    # 反映先がまだ届いていない後続は目標にしない。  # pyfltr: allow-comment
    kept = publications.check(pub, _repo(two_branches, "develop"), elsewhere)
    assert kept["verdict"] == "pending" and kept.get("reflect") is None


def test_reflect_is_observed_after_the_same_cycle_accepts_the_later_publication_it_already_reached(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(publications.loop_store, "root", lambda: tmp_path / "state")
    main = two_branches["main"]
    run_git(main, "push", "--quiet")
    repo = _repo(two_branches, "develop")
    monkeypatch.setattr(publications, "repository", lambda target: repo)
    monkeypatch.setattr(publications, "ci_state", lambda *args: ("success", "CIが成功した"))
    reflected = publications.reflect_goal(repo, "origin", "refs/heads/develop", git_output(main, "rev-parse", "HEAD"))
    b = m.PublishGoal.model_validate(reflected)
    a = b.model_copy(update={"oid": git_output(main, "rev-parse", "HEAD^")})
    # 稼働版はBまで切り替わっている（Aの反映の担当のupdate-dotfilesがBまでpullした）。  # pyfltr: allow-comment
    monkeypatch.setattr(publications, "running_versions_problem", lambda goal: None if goal == b else "不一致")
    reflect = m.Publication(
        key="reflect:r@develop",
        uid="ra",
        kind="reflect",
        trigger=f"reflect:{a.oid}",
        goal=a,
        target="r@develop",
        phase="verifying",
        since=NOW,
    )
    publish = m.Publication(
        key="publish:r@develop", uid="pb", kind="publish", trigger="t", goal=b, target="r@develop", phase="verifying", since=NOW
    )
    path = publications.evidence_path(reflect)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"result": "reflected", "exit_code": 0, "seconds": 3}), encoding="utf-8")
    store = publications.loop_store.Store(tmp_path / "loop")
    store.state = m.LoopState(
        scheduler_id="x",
        last_seq=1,
        last_report_at=NOW,
        publications={reflect.key: reflect, publish.key: publish},
        reflect_goals={"r@develop": a},
    )

    # Aの反映の期限切れと、Bの公開の検収の合格が続く観測で届く。runnerは公開と反映を交互に観測し、  # pyfltr: allow-comment
    # 反映は公開の観測を畳み込んだ後の状態で観測する。  # pyfltr: allow-comment
    late = NOW + publication_rules.REFLECT_LIMIT_SECONDS + 1
    for reflects in (False, True):
        for key, body in publications.observe(store.state, late, reflects=reflects):
            store.record(key, body, at=late)
    state = store.state
    assert state.publications == {} and state.reflect_goals == {} and state.judgments == {}
    assert [(c.kind, c.outcome, c.trigger) for c in state.closed_publications] == [
        ("publish", "accepted", "t"),
        ("reflect", "accepted", f"reflect:{b.oid}"),
    ]
    assert not [op for op in publication_rules.ops(state) if isinstance(op, m.StartPublication)]


def _activity(before: str, after: str, kind: str = "push") -> dict[str, str]:
    return {"before": before, "after": after, "ref": "refs/heads/develop", "activity_type": kind}


def test_conditional_workflow_is_judged_on_the_push_that_made_the_tip_not_on_the_observed_base(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = publications._WORKFLOWS  # pylint: disable=protected-access
    ci, docs = f"{prefix}/ci.yaml", f"{prefix}/docs.yaml"
    files = {ci: "on: push\n", docs: "on:\n  push:\n    paths: ['docs/**']\n", "docs/a.md": "a\n"}
    repo = init_repository(tmp_path / "r", files=files, commit_message="base")
    observed = git_output(repo, "rev-parse", "HEAD")
    # 観測の後に別のpushがdocs/a.mdを変え、今回のpushがそれを戻した。  # pyfltr: allow-comment
    (repo / "docs/a.md").write_text("x\n", encoding="utf-8")
    commit_all(repo, "other push")
    other = git_output(repo, "rev-parse", "HEAD")
    (repo / "docs/a.md").write_text("a\n", encoding="utf-8")
    commit_all(repo, "revert")
    tip = git_output(repo, "rev-parse", "HEAD")
    run_git(repo, "remote", "add", "origin", "git@github.com:o/r.git")
    runs = {"workflow_runs": [{**_run(ci), "head_sha": tip}]}
    activity: list[dict[str, str]] = []

    def gh_api(path: str) -> tuple[typing.Any, str | None]:
        return (activity if "/activity" in path else runs), None

    monkeypatch.setattr(publications, "gh_api", gh_api)
    activity[:] = [_activity(other, tip), _activity(observed, other)]
    state, detail = publications.github_ci_state(repo, "origin", tip, "develop")
    assert state == "pending" and "docs.yaml" in detail
    # pushを対応づけられなければ、条件付きworkflowを対象外と断定しない。  # pyfltr: allow-comment
    for unmatched in ([_activity(observed, other)], [_activity(observed, tip, "force_push")]):
        activity[:] = unmatched
        state, detail = publications.github_ci_state(repo, "origin", tip, "develop")
        assert state == "pending" and "未判定" in detail
    # 今回のpushがdocsに触れなければ対象外である。  # pyfltr: allow-comment
    activity[:] = [_activity(tip, tip)]
    assert publications.github_ci_state(repo, "origin", tip, "develop")[0] == "success"


def _release(goal: m.PublishGoal, kind: typing.Any = "release", cutoff: float | None = None) -> m.Publication:
    return m.Publication(
        key="release:r@master",
        uid="r-1",
        kind=kind,
        target="r@develop",
        trigger="t",
        phase="verifying",
        since=NOW,
        goal=goal,
        cutoff=cutoff,
    )


def _release_goal(paths: dict[str, pathlib.Path]) -> m.PublishGoal:
    """系統developの観測時の公開先の先端を候補に、既定ブランチmasterへリリースする目標。  pyfltr: allow-comment"""
    candidate = git_output(paths["main"], "rev-parse", "refs/remotes/origin/develop")
    return m.PublishGoal(checkout=str(paths["main"]), branch="develop", oid=candidate, remote="origin", ref="refs/heads/master")


def test_release_check_gives_a_reflect_goal_only_to_a_registered_checkout_that_tracks_the_released_branch(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, linked = two_branches["main"], two_branches["linked"]
    run_git(main, "remote", "set-head", "origin", "master")
    run_git(linked, "push", "--quiet")
    tip = git_output(linked, "rev-parse", "HEAD")
    monkeypatch.setattr(publications, "ci_state", lambda *args: ("success", "CIが成功した"))
    tracking = config_settings.ConfiguredRepository("r", linked, main / ".git", "develop", "master")
    goal = _release_goal(two_branches)
    result = publications.check(_release(goal, "urgent_release"), tracking)
    assert (result["verdict"], result["tip"]) == ("ok", tip)
    assert m.PublishGoal.model_validate(result["reflect"]) == m.PublishGoal(
        checkout=str(linked), branch="master", oid=tip, remote="origin", ref="refs/heads/master"
    )
    other = publications.check(_release(goal), _repo(two_branches, "develop"))
    assert other["verdict"] == "ok" and other.get("reflect") is None


def test_release_check_judges_the_content_the_ci_and_the_reflect_goal_on_one_tip_and_retries_when_it_moves(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, linked = two_branches["main"], two_branches["linked"]
    run_git(main, "remote", "set-head", "origin", "master")
    run_git(main, "push", "--quiet")
    run_git(main, "fetch", "--quiet", "origin")
    run_git(linked, "push", "--quiet")
    unreleased = git_output(linked, "rev-parse", "HEAD")
    goal = _release_goal(two_branches)
    pub = _release(goal, cutoff=NOW * 2)
    tracking = config_settings.ConfiguredRepository("r", linked, main / ".git", "develop", "master")
    judged: list[str] = []

    def ci_state(worktree: pathlib.Path, remote: str, sha: str, branch: str) -> tuple[str, str]:
        judged.append(sha)
        return "success", "CIが成功した"

    monkeypatch.setattr(publications, "ci_state", ci_state)
    lacking = publications.check(pub, tracking)
    assert (lacking["verdict"], lacking["stage"]) == ("failed", "release")

    # 公開先の先端を照会した直後に、リリース（developの取り込み）がmasterへ入った。  # pyfltr: allow-comment
    real_tip = publications._remote_tip  # pylint: disable=protected-access
    calls: list[str | None] = []

    def racing_tip(worktree: pathlib.Path, remote: str, ref: str) -> tuple[str | None, str | None]:
        found = real_tip(worktree, remote, ref)
        if not calls:
            run_git(linked, "merge", "--quiet", "--no-edit", goal.oid)
            run_git(linked, "push", "--quiet")
        calls.append(found[0])
        return found

    monkeypatch.setattr(publications, "_remote_tip", racing_tip)
    judged.clear()
    moved = publications.check(pub, tracking)
    assert calls[0] == unreleased and moved["verdict"] == "pending" and "reflect" not in moved
    released = git_output(linked, "rev-parse", "HEAD")
    judged.clear()
    accepted = publications.check(pub, tracking)
    assert (accepted["verdict"], accepted["tip"]) == ("ok", released)
    assert judged == [released] and m.PublishGoal.model_validate(accepted["reflect"]).oid == released


def test_publish_check_reflects_the_tip_whose_ci_passed_and_tells_an_unreached_push_from_an_unknown_one(
    two_branches: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main = two_branches["main"]
    goal = _goal(two_branches, "develop")
    monkeypatch.setattr(publications, "ci_state", lambda *args: ("success", "CIが成功した"))
    pub = m.Publication(
        key="publish:r@develop",
        uid="p",
        kind="publish",
        target="r@develop",
        trigger="t",
        phase="verifying",
        since=NOW,
        goal=goal,
    )
    repo = _repo(two_branches, "develop")
    unreached = publications.check(pub, repo)
    assert (unreached["verdict"], unreached["stage"]) == ("failed", "push")

    (main / "b").write_text("b", encoding="utf-8")
    commit_all(main, "B")
    run_git(main, "push", "--quiet")
    tip = git_output(main, "rev-parse", "HEAD")
    result = publications.check(pub, repo)
    assert (result["verdict"], result["tip"]) == ("ok", tip)
    assert m.PublishGoal.model_validate(result["reflect"]).oid == tip

    new_ref = pub.model_copy(update={"goal": goal.model_copy(update={"ref": "refs/heads/not-yet"})})
    assert (publications.check(new_ref, repo)["verdict"], publications.check(new_ref, repo)["stage"]) == ("failed", "push")
    run_git(main, "remote", "set-url", "origin", str(two_branches["remote"].parent / "gone.git"))
    unknown = publications.check(pub, repo)
    assert (unknown["verdict"], unknown["stage"]) == ("pending", "push")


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
WORKFLOWS = publications.PushWorkflows(required=frozenset({CI}), excluded=frozenset({DOCS}), undetermined=frozenset())


@pytest.mark.parametrize(
    ("files", "asked"),
    [
        pytest.param({"a": "1\n"}, [], id="CIの定義なし"),
        pytest.param({CI: "on: push\n"}, ["runs"], id="無条件のCIが成功"),
        pytest.param(
            {CI: "on: push\n", DOCS: "on:\n  push:\n    paths: ['docs/**']\n"}, ["activity", "runs"], id="paths条件付き"
        ),
    ],
)
def test_push_record_is_queried_only_for_conditional_workflows_and_its_failure_leaves_them_undetermined(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], asked: list[str]
) -> None:
    repo = init_repository(tmp_path / "r", files=files, commit_message="base")
    tip = git_output(repo, "rev-parse", "HEAD")
    run_git(repo, "remote", "add", "origin", "git@github.com:o/r.git")
    queried: list[str] = []

    def gh_api(path: str) -> tuple[typing.Any, str | None]:
        queried.append(path.partition("?")[0].rsplit("/", 1)[-1])
        if "/activity" in path:
            return None, "HTTP 503"
        return {"workflow_runs": [{**_run(CI), "head_sha": tip}]}, None

    monkeypatch.setattr(publications, "gh_api", gh_api)
    state, detail = publications.github_ci_state(repo, "origin", tip, "develop")
    assert queried == asked
    expected = {0: "absent", 1: "success", 2: "pending"}[len(asked)]
    assert state == expected
    if expected == "pending":
        assert "docs.yaml" in detail and "未判定" in detail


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
        pytest.param([_run(CI), _run(DOCS, conclusion="failure")], "failure", id="対象外のworkflowも実行されて失敗すれば失敗"),
        pytest.param([_run(CI, conclusion="failure"), _run(CI, run_id=2)], "success", id="同じworkflowは新しいrunで決める"),
        pytest.param([_run(CI), _run(DOCS, conclusion="skipped")], "success", id="skippedは合格"),
    ],
)
def test_ci_counts_only_the_push_runs_of_the_target_branch_until_the_required_set_is_complete(
    runs: list[dict[str, typing.Any]], expected: str
) -> None:
    assert publications.ci_verdict(runs, sha="s" * 40, branch="develop", workflows=WORKFLOWS)[0] == expected


def test_push_workflows_are_read_from_the_commit(tmp_path: pathlib.Path) -> None:
    prefix = publications._WORKFLOWS  # pylint: disable=protected-access
    files = {
        f"{prefix}/ci.yaml": "on:\n  push:\n    branches: [develop, 'release/**']\n",
        f"{prefix}/all.yml": "on: [push, pull_request]\n",
        f"{prefix}/master.yaml": "on:\n  push:\n    branches: [master]\n",
        f"{prefix}/tags.yaml": "on:\n  push:\n    tags: ['v*']\n",
        f"{prefix}/pr.yaml": "on: pull_request\n",
        f"{prefix}/not-develop.yaml": "on:\n  push:\n    branches: ['**', '!develop']\n",
        "src/a.py": "a = 1\n",
    }
    repo = init_repository(tmp_path / "r", files=files, commit_message="ci")
    sha = git_output(repo, "rev-parse", "HEAD")
    found = publications.push_workflows(repo, sha, "develop", base=None)
    assert found is not None
    assert found.required == {f"{prefix}/ci.yaml", f"{prefix}/all.yml"} and not found.undetermined
    release = publications.push_workflows(repo, sha, "release/1.0", base=None)
    assert release is not None
    assert release.required == {f"{prefix}/ci.yaml", f"{prefix}/all.yml", f"{prefix}/not-develop.yaml"}
    bare = init_repository(tmp_path / "none", files={"a": "1"}, commit_message="init")
    assert publications.push_workflows(bare, git_output(bare, "rev-parse", "HEAD"), "develop", base=None) is None
    # 読めないcommitは「CIの定義なし」と区別する。  # pyfltr: allow-comment
    with pytest.raises(ValueError, match="読めない"):
        publications.push_workflows(repo, "0" * 40, "develop", base=None)


def test_conditional_workflows_are_waited_for_when_the_push_diff_matches_their_paths(tmp_path: pathlib.Path) -> None:
    prefix = publications._WORKFLOWS  # pylint: disable=protected-access
    docs, ignore, ci = f"{prefix}/docs.yaml", f"{prefix}/code.yaml", f"{prefix}/ci.yaml"
    files = {
        ci: "on: push\n",
        docs: "on:\n  push:\n    paths: ['docs/**', '!docs/draft/**']\n",
        ignore: "on:\n  push:\n    paths-ignore: ['docs/**']\n",
        "docs/a.md": "a\n",
        "src/a.py": "a = 1\n",
    }
    repo = init_repository(tmp_path / "r", files=files, commit_message="base")
    base = git_output(repo, "rev-parse", "HEAD")

    def pushed(path: str) -> publications.PushWorkflows:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(path, encoding="utf-8")
        commit_all(repo, path)
        found = publications.push_workflows(repo, git_output(repo, "rev-parse", "HEAD"), "develop", base=base)
        assert found is not None
        return found

    docs_push = pushed("docs/b.md")
    assert (docs_push.required, docs_push.excluded) == ({ci, docs}, {ignore})
    run_git(repo, "reset", "--quiet", "--hard", base)
    draft_push = pushed("docs/draft/c.md")
    assert (draft_push.required, draft_push.excluded) == ({ci}, {docs, ignore})
    run_git(repo, "reset", "--quiet", "--hard", base)
    code_push = pushed("src/b.py")
    assert (code_push.required, code_push.excluded) == ({ci, ignore}, {docs})
    unknown = publications.push_workflows(repo, git_output(repo, "rev-parse", "HEAD"), "develop", base=None)
    assert unknown is not None and unknown.undetermined == {docs, ignore}

    runs = [_run(ci)]
    state, detail = publications.ci_verdict(runs, sha="s" * 40, branch="develop", workflows=code_push)
    assert state == "pending" and "code.yaml" in detail
    state, detail = publications.ci_verdict(runs, sha="s" * 40, branch="develop", workflows=unknown)
    assert state == "pending" and "未判定" in detail
    assert publications.ci_verdict(runs, sha="s" * 40, branch="develop", workflows=docs_push)[0] == "pending"
    excluded_only = publications.PushWorkflows(required=frozenset({ci}), excluded=frozenset({docs}), undetermined=frozenset())
    assert publications.ci_verdict(runs, sha="s" * 40, branch="develop", workflows=excluded_only)[0] == "success"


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
    monkeypatch.setattr(
        publications, "check", lambda pub, repo, latest: {"verdict": "pending", "detail": f"{repo}のCIが実行中"}
    )

    assert publications.observe(state, NOW, reflects=False) == []
    statuses["s-pub"] = "completed"
    ((_key, body),) = publications.observe(state, NOW, reflects=False)
    assert (body.session, body.session_id, body.check) == ("ended", "s-pub", None)

    verifying = state.model_copy(
        update={"publications": {pub.key: pub.model_copy(update={"phase": "verifying", "checked_at": NOW})}}
    )
    assert (
        publications.observe(verifying, NOW + publications.publication_rules.VERIFY_INTERVAL_SECONDS - 1, reflects=False) == []
    )
    ((_key, body),) = publications.observe(
        verifying, NOW + publications.publication_rules.VERIFY_INTERVAL_SECONDS, reflects=False
    )
    assert body.check is not None and body.check.detail == "tのCIが実行中"
    # 反映は担当の終了の直後に確かめ、稼働版の切り替わりを待つ間は短い間隔で確かめ直す。  # pyfltr: allow-comment
    reflect = pub.model_copy(update={"key": "reflect:t", "kind": "reflect", "phase": "verifying", "checked_at": 0})
    assert (
        len(publications.observe(m.LoopState(scheduler_id="x", publications={reflect.key: reflect}), NOW, reflects=True)) == 1
    )
    again = reflect.model_copy(update={"checked_at": NOW})
    assert publications.observe(m.LoopState(scheduler_id="x", publications={again.key: again}), NOW + 29, reflects=True) == []


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:o/r.git",
        "https://github.com/o/r",
        "https://x-access-token@github.com/o/r.git/",
        "ssh://git@github.com/o/r.git",
        "ssh://git@github.com:22/o/r.git",
        "ssh://git@ssh.github.com:443/o/r.git",
    ],
)
def test_ci_of_any_github_url_form_is_queried_and_its_failure_is_not_accepted(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    """重大レビュー#2: ポート付きのSSH URLなどでもCIを照会し、失敗したCIを合格にしない。  pyfltr: allow-comment"""
    repo = init_repository(tmp_path / "r", files={CI: "on: push\n"}, commit_message="base")
    tip = git_output(repo, "rev-parse", "HEAD")
    run_git(repo, "remote", "add", "origin", url)
    queried: list[str] = []

    def gh_api(path: str) -> tuple[typing.Any, str | None]:
        queried.append(path)
        return {"workflow_runs": [{**_run(CI, conclusion="failure"), "head_sha": tip}]}, None

    monkeypatch.setattr(publications, "gh_api", gh_api)
    assert publications.github_ci_state(repo, "origin", tip, "develop")[0] == "failure"
    assert queried and queried[0].startswith("repos/o/r/actions/runs")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param("https://gitlab.com/o/r.git", "unresolved", id="照会できない公開先"),
        pytest.param("ssh://git@github.com:22/o", "unresolved", id="リポジトリを特定できないURL"),
        pytest.param("../remote.git", "absent", id="ローカルのリモートにCIは無い"),
        pytest.param("file:///srv/remote.git", "absent", id="fileのリモートにCIは無い"),
    ],
)
def test_ci_host_that_cannot_be_identified_is_not_accepted_but_a_local_remote_has_no_ci(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, url: str, expected: str
) -> None:
    """重大レビュー#2: 「CIが無いと確かめた」と「照会先を特定できない」を分け、後者は合格にしない。  pyfltr: allow-comment"""
    repo = init_repository(tmp_path / "r", files={CI: "on: push\n"}, commit_message="base")
    tip = git_output(repo, "rev-parse", "HEAD")
    run_git(repo, "remote", "add", "origin", url)
    monkeypatch.setattr(publications, "gh_api", lambda _path: pytest.fail("照会先が無いのにGitHubへ照会した"))
    assert publications.github_ci_state(repo, "origin", tip, "develop")[0] == expected
    monkeypatch.setattr(publications, "ci_state", publications.github_ci_state)
    verdict = publications._with_ci(repo, "origin", "refs/heads/develop", tip, _bare_repo(repo))  # pylint: disable=protected-access
    assert verdict["verdict"] == ("ok" if expected == "absent" else "failed")


def _bare_repo(worktree: pathlib.Path) -> config_settings.ConfiguredRepository:
    return config_settings.ConfiguredRepository("r", worktree, worktree / ".git", "develop", "develop")


def test_conditional_workflow_is_waited_for_when_the_push_changes_a_non_ascii_path(tmp_path: pathlib.Path) -> None:
    """重大レビュー#1: 日本語名のファイルを変えたpushでも、paths条件に合うworkflowを待つ。  pyfltr: allow-comment"""
    files = {CI: "on: push\n", DOCS: "on:\n  push:\n    paths: ['docs/**']\n", "a": "1\n"}
    repo = init_repository(tmp_path / "r", files=files, commit_message="base")
    base = git_output(repo, "rev-parse", "HEAD")
    (repo / "docs").mkdir()
    (repo / "docs" / "参考 資料.md").write_text("x\n", encoding="utf-8")
    commit_all(repo, "docs")
    tip = git_output(repo, "rev-parse", "HEAD")
    found = publications.push_workflows(repo, tip, "develop", base=base)
    assert found is not None and DOCS in found.required
    runs = [{**_run(CI), "head_sha": tip}]
    assert publications.ci_verdict(runs, sha=tip, branch="develop", workflows=found)[0] == "pending"


def test_reach_and_ci_are_checked_on_the_push_destination_not_the_fetch_mirror(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再確認の指摘2: 到達とCIはpushurl（実際のpush先）で確かめ、push先が一意でなければ合格にしない。  pyfltr: allow-comment"""
    mirror, pushed = tmp_path / "mirror.git", tmp_path / "pushed.git"
    for bare in (mirror, pushed):
        run_git(tmp_path, "init", "--quiet", "--bare", str(bare))
    main = init_repository(
        tmp_path / "main", initial_branch="develop", origin=str(pushed), files={CI: "on: push\n"}, commit_message="init"
    )
    run_git(main, "push", "--quiet", "origin", "develop")
    (main / "b").write_text("b", encoding="utf-8")
    commit_all(main, "B")
    tip = git_output(main, "rev-parse", "HEAD")
    # fetch側のミラーだけがBを持ち、実際のpush先には届いていない。  # pyfltr: allow-comment
    run_git(main, "push", "--quiet", str(mirror), "develop")
    run_git(main, "remote", "set-url", "origin", str(mirror))
    run_git(main, "remote", "set-url", "--push", "origin", str(pushed))
    goal = m.PublishGoal(checkout=str(main), branch="develop", oid=tip, remote="origin", ref="refs/heads/develop")
    repo = config_settings.ConfiguredRepository("r", main, main / ".git", "develop", "develop")
    monkeypatch.setattr(publications, "ci_state", lambda *args: ("success", "CIが成功した"))
    check = publications._check_publish  # pylint: disable=protected-access
    assert (check(goal, repo)["verdict"], check(goal, repo)["stage"]) == ("failed", "push")

    run_git(main, "push", "--quiet", "origin", "develop")
    assert check(goal, repo)["verdict"] == "ok"
    run_git(main, "remote", "set-url", "--add", "--push", "origin", str(mirror))
    assert check(goal, repo)["verdict"] != "ok"

    # fetch先がローカルのミラーでもpush先がGitHubならCIを照会し、失敗を合格にしない。  # pyfltr: allow-comment
    run_git(main, "config", "--unset-all", "remote.origin.pushurl")
    run_git(main, "remote", "set-url", "--push", "origin", "ssh://git@github.com:22/o/r.git")
    monkeypatch.setattr(
        publications, "gh_api", lambda _path: ({"workflow_runs": [{**_run(CI, conclusion="failure"), "head_sha": tip}]}, None)
    )
    assert publications.github_ci_state(main, "origin", tip, "develop")[0] == "failure"
    run_git(main, "remote", "set-url", "--add", "--push", "origin", str(pushed))
    assert publications.github_ci_state(main, "origin", tip, "develop")[0] == "unresolved"
