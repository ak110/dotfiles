from __future__ import annotations

import contextlib
import dataclasses
import io
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import lane_merge_queue, lane_records, publisher, wait_ci_failed_tests, worktree_usage
from agent_toolkit._atk.loop import children, dependency_update, periodic_commands
from agent_toolkit._atk.loop.periodic_commands_test import (  # noqa: F401
    NOW,
    REPO,
    _Atk,
    _atk,
    _context,
    _worktree,
)
from agent_toolkit._atk.wait_ci_records import JobRecord
from agent_toolkit._atk.wi import constants, frontmatter
from agent_toolkit._common import private_notes, storage_locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_loop_snapshot_support import git, write_wi
from agent_toolkit._testing.wait_ci_support import _run

pytestmark = [pytest.mark.cpu_limit(4.0, reason="実Gitで更新・プッシュ・取り込みまでを試す。")]

_CHANGES = "git config --file uv.lock package.version 2"
_NO_CHANGE = "git status"
_BREAKS = "git no-such-command"
_DAY = dependency_update.INTERVAL_SECONDS


def _command_table(command: str, name: str, *, reflect: str) -> str:
    head = "| プロジェクト | 一括更新コマンド | 手元への反映コマンド | リリース |\n| --- | --- | --- | --- |\n"
    return head + f"| `example/none` | 対象外 | なし | 対象外 |\n| `{name}` | `{command}` | {reflect} | 対象 |\n"


class _Loop:
    def __init__(self, context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, home: pathlib.Path) -> None:
        self.context, self.atk, self.worktree, self.home = context, atk, worktree, home
        self.origin = worktree.parent / "remote.git"

    def register(self, command: str, name: str = "example/app", *, reflect: str = "なし") -> None:
        skill = self.home / ".agents/skills/operate-ak110-projects/SKILL.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text(_command_table(command, name, reflect=reflect), encoding="utf-8")

    def work(self, *, state: str = "processing") -> None:
        path = self.context.notes / "2026/12/20261201-000000-001.md"
        write_wi(path, frontmatter=f"target_repo: {REPO}\ntype: awi\nstate: {state}", body="# 通常のAWI")

    def ci(self, *, passes: bool) -> None:
        self.atk.reply("run-script wait-ci", "ジョブtestが失敗した", 0 if passes else 1)

    def run(self, at: float = NOW) -> str:
        result = periodic_commands.execute("dependency-update", dataclasses.replace(self.context, now=at))
        assert not result.handoff, result.text
        return result.text

    def branches(self) -> dict[str, str]:
        listed = git_repository.git_output(self.origin, "for-each-ref", "--format=%(refname:lstrip=2) %(objectname)")
        return dict(line.split() for line in listed.splitlines())

    def version(self, revision: str = "develop") -> str:
        return git_repository.git_output(self.origin, "config", "--blob", f"{revision}:uv.lock", "package.version")

    def filed(self) -> list[tuple[pathlib.Path, dict[str, object], str]]:
        found = []
        for path in sorted(self.context.notes.glob("2026/*/*.md")):
            data, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
            if data.get("source") == constants.DEPENDENCY_UPDATE_SOURCE:
                found.append((path, data, body))
        return found


@pytest.fixture(name="loop")
def _loop(
    context: periodic_commands.Context,
    atk: _Atk,
    worktree: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> _Loop:
    git(tmp_path, "init", "-b", "main", str(context.notes))
    git(context.notes, "commit", "--allow-empty", "-m", "first")
    origin, run = str(tmp_path / "remote.git"), lane_records.git
    git(worktree, "config", "remote.origin.url", f"https://{REPO}")
    git(worktree, "config", "remote.origin.pushurl", origin)

    def local(tree: pathlib.Path, *argv: str) -> str:
        return run(tree, *(origin if value == "origin" else value for value in argv))

    monkeypatch.setattr(lane_records, "git", local)
    monkeypatch.setattr(worktree_usage, "_external_process_paths", lambda **_kwargs: [])
    monkeypatch.setattr(storage_locations, "home", lambda: tmp_path)
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args: context.notes)
    loop = _Loop(context, atk, worktree, tmp_path)
    loop.register(_CHANGES)
    loop.work()
    loop.ci(passes=True)
    return loop


def test_a_passing_update_lands_once_a_day(loop: _Loop) -> None:
    assert "developへ取り込んだ" in loop.run()
    assert loop.version() == "2" and set(loop.branches()) == {"develop"}
    assert git_repository.git_output(loop.worktree, "rev-parse", "HEAD") == loop.branches()["develop"]
    waited = next(call for call in loop.atk.calls if call[:2] == ["run-script", "wait-ci"])
    assert waited[waited.index("--wait-sha") + 1] == loop.branches()["develop"], "合格したコミットだけを取り込む"
    loop.register("git config --file uv.lock package.version 3")
    assert loop.run(NOW + _DAY - 1) == "" and loop.version() == "2"
    loop.run(NOW + _DAY)
    assert loop.version() == "3"
    assert not loop.filed()


def test_a_landed_update_reaches_the_running_environment(loop: _Loop) -> None:
    loop.register(_CHANGES, reflect="`git config --local example.reflected 1`")
    assert "developへ取り込んだ" in loop.run()
    assert git_repository.git_output(loop.worktree, "config", "--local", "example.reflected") == "1"


def test_a_failed_reflection_is_handed_over_without_repeating_the_update(loop: _Loop) -> None:
    loop.register(_CHANGES, reflect=f"`{_BREAKS}`")
    result = periodic_commands.execute("dependency-update", loop.context)
    assert result.handoff and "反映できない" in result.text and str(loop.worktree) in result.text
    assert loop.version() == "2" and not loop.filed()
    assert loop.run(NOW + 1800) == ""


def test_a_lost_reply_after_landing_still_reflects_the_update(loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    loop.register(_CHANGES, reflect="`git config --local example.reflected 1`")
    run = lane_records.git

    def lost(tree: pathlib.Path, *argv: str) -> str:
        result = run(tree, *argv)
        if argv[0] == "push" and (argv[-1].endswith(":refs/heads/develop") or argv[-1].startswith(":refs/heads/ci/")):
            raise ValueError("応答が届かない")
        return result

    monkeypatch.setattr(lane_records, "git", lost)
    assert "developへ取り込んだ" in loop.run()
    assert git_repository.git_output(loop.worktree, "config", "--local", "example.reflected") == "1"
    assert dependency_update.read_state(loop.context.directory)[REPO]["failures"] == 0


def test_a_checkout_that_cannot_advance_names_the_skipped_reflection(loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    loop.register(_CHANGES, reflect="`make restart`")
    wait = dependency_update._wait_ci

    def diverged(*args) -> None:
        wait(*args)
        (loop.worktree / "uv.lock").write_text("ローカルの未追跡ファイル", encoding="utf-8")

    monkeypatch.setattr(dependency_update, "_wait_ci", diverged)
    result = periodic_commands.execute("dependency-update", loop.context)
    assert result.handoff and "進められない" in result.text and "`make restart`を動かす" in result.text


def test_an_update_without_changes_also_restarts_the_day(loop: _Loop) -> None:
    loop.register(_NO_CHANGE)
    assert "差分なし" in loop.run()
    assert not loop.atk.calls and loop.run(NOW + _DAY - 1) == ""
    assert "差分なし" in loop.run(NOW + _DAY)


def _no_work(loop: _Loop, _monkeypatch: pytest.MonkeyPatch) -> None:
    (loop.context.notes / "2026/12/20261201-000000-001.md").unlink()


def _unlisted(loop: _Loop, _monkeypatch: pytest.MonkeyPatch) -> None:
    loop.register(_CHANGES, name="example/other")


def _no_list(loop: _Loop, _monkeypatch: pytest.MonkeyPatch) -> None:
    (loop.home / ".agents/skills/operate-ak110-projects/SKILL.md").unlink()


def _published_elsewhere(_loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publisher, "get_publisher", lambda _repo: publisher.Publisher("other", "someone", "Linux"))


def _waiting_work(loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_work(loop, monkeypatch)
    path = loop.context.notes / "2026/12/20261201-000000-002.md"
    head = f"target_repo: {REPO}\ntype: awi\nstate: inbox\ncooldown_until: '2999-01-01T00:00:00+09:00'"
    write_wi(path, frontmatter=head, body="# 待つAWI")


@pytest.mark.parametrize("change", [_no_work, _unlisted, _no_list, _published_elsewhere, _waiting_work])
def test_it_does_not_start_elsewhere(loop: _Loop, monkeypatch: pytest.MonkeyPatch, change) -> None:
    before = loop.branches()
    change(loop, monkeypatch)
    assert loop.run() == "" and loop.branches() == before


def test_work_ready_in_the_inbox_is_enough(loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_work(loop, monkeypatch)
    loop.work(state="inbox")
    loop.run()
    assert loop.version() == "2"


@pytest.mark.parametrize(
    "broken",
    [
        "# 表のない本文\n",
        "{table}| `app` | `make update` | なし | 対象 |\n",
        "{table}| `example/new` | make update | なし | 対象 |\n",
        "{table}| `example/new` | `make update` | 対象 |\n",
    ],
)
def test_an_unreadable_list_is_handed_over(context: periodic_commands.Context, broken: str) -> None:
    path = storage_locations.home() / ".agents/skills/operate-ak110-projects/SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(broken.format(table=_command_table(_CHANGES, "example/app", reflect="なし")), encoding="utf-8")
    result = periodic_commands.execute("dependency-update", context)
    assert result.handoff and "一括更新コマンド" in result.text


def test_the_distributed_list_names_the_projects_and_commands() -> None:
    source = pathlib.Path(__file__).parents[4] / ".chezmoi-source/dot_agents/skills/operate-ak110-projects/SKILL.md"
    commands = dependency_update.parse_commands(source)
    assert commands["github.com/ak110/dotfiles"] == dependency_update.Commands("make update", None)
    assert commands["github.com/ak110/gv"] == dependency_update.Commands("mise run update", None)
    assert commands["github.com/ak110/glatasks"].reflect == "make restart-app healthcheck"
    assert "github.com/ak110/.github" not in commands, "一括更新の対象外と書いた行は読まない"


@pytest.mark.parametrize("broken", ["command", "ci"])
def test_repeated_failures_are_filed_once_and_land_nothing(loop: _Loop, broken: str) -> None:
    before = loop.branches()["develop"]
    if broken == "ci":
        loop.ci(passes=False)
    else:
        loop.register(_BREAKS)
    assert "もう一度試す" in loop.run() and not loop.filed()
    assert "AWIを登録した" in loop.run(NOW + 1800)
    ((path, data, body),) = loop.filed()
    assert data["target_repo"] == REPO and "merge_branch" not in data
    assert ("ジョブtestが失敗した" if broken == "ci" else "no-such-command") in body
    if broken == "ci":
        assert loop.branches()[dependency_update.CI_BRANCH] in body
    assert loop.branches()["develop"] == before
    loop.ci(passes=True)
    loop.register(_CHANGES)
    closed = NOW + 3 * _DAY
    assert loop.run(closed) == "", "直しているAWIがある間は始めない"
    path.unlink()
    assert loop.run(closed + 1800) == "", "据え置いた直後に、同じ更新を始めない"
    loop.run(closed + _DAY)
    assert loop.version() == "2" and set(loop.branches()) == {"develop"}


@pytest.mark.parametrize("registered", ["now", "before proposal_id"])
def test_only_awis_filed_by_the_job_hold_back_the_next_update(loop: _Loop, registered: str) -> None:
    loop.register(_BREAKS)
    loop.run()
    loop.run(NOW + 1800)
    ((own, data, body),) = loop.filed()
    follow_up = own.with_name("20261202-000000-001.md")
    shared = f"target_repo: {REPO}\ntype: awi\nstate: inbox\nsource: {data['source']}\norigin_awi:\n- "
    write_wi(follow_up, frontmatter=shared + own.name, body="# 据え置いた依存の上限を外す")
    data["origin_awi"] = ["20261203-000000-001.md"]
    if registered == "now":
        body = "\n# 担当が書き直した題名\n"
    else:
        del data["proposal_id"]
    own.write_text(frontmatter.serialize_frontmatter(data, body), encoding="utf-8")
    loop.register(_CHANGES)
    closed = NOW + 3 * _DAY
    assert loop.run(closed) == "", "別の依頼を足した後も、登録したAWIが終わるまで始めない"
    own.unlink()
    (loop.context.notes / "2026/12/20261201-000000-001.md").unlink()
    assert "取り込んだ" in loop.run(closed + _DAY), "後続のAWIだけが残る時は、それを処理するAWIとして更新する"


@pytest.mark.parametrize("outcome", ["failure", "timeout", "missing"])
def test_ci_handoff_keeps_each_failed_job_outside_the_excerpt(
    loop: _Loop, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    loop.ci(passes=False)
    assert "もう一度試す" in loop.run()
    before = loop.branches()["develop"]
    url = f"https://{REPO}/actions/runs/42"
    jobs: list[JobRecord] = [
        JobRecord(
            name=f"test-{i}", status="completed", conclusion="failure", databaseId=i, url=f"{url}/job/{i}", allowFailure=False
        )
        for i in (11, 12)
    ]
    calls: list[list[str]] = []
    poll = wait_ci.wait_for_ci

    def simulate(sha, timeout, interval, grace, *args: Any, **kwargs: Any) -> int:
        missing = outcome == "missing" and len(calls) == 3
        final = outcome == "failure" and len(calls) == 2
        run = _run(
            db_id=42, head_sha=sha, status="completed" if final else "in_progress", conclusion="failure" if final else None
        )
        run["url"] = url
        return poll(
            sha,
            timeout if final or missing else 0,
            interval,
            0,
            *args,
            **kwargs,
            run_list_fn=lambda _: [_run(db_id=43, head_sha=sha)] if missing else [run],
            job_list_fn=lambda _: [] if missing else jobs[: len(calls)],
        )

    def wait(args, **_kwargs: Any):
        calls.append(args)
        assert len(calls) <= 3
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = wait_ci.main(args[3:])
        return subprocess.CompletedProcess(args, code, out.getvalue(), err.getvalue())

    monkeypatch.setattr(children, "atk", wait)
    monkeypatch.setattr(dependency_update, "monotonic", lambda: len(calls) * 30.0)
    monkeypatch.setattr(wait_ci, "wait_for_ci", simulate)
    monkeypatch.setattr(wait_ci_failed_tests, "fetch_with_gh", lambda *_: b"FAILED tests.py::test_" + b"x" * 3000)
    assert "AWIを登録した" in loop.run(NOW + 1800)
    ((_, _, body),) = loop.filed()
    assert all(f"{url}/job/{i}" in body for i in (11, 12))
    assert ("未確定" in body) == (outcome != "failure")
    assert loop.branches()["develop"] == before
    assert len(calls) == (2 if outcome == "failure" else 3)
    assert [float(args[args.index("--timeout") + 1]) for args in calls] == [2700, 2670, 2640][: len(calls)]


def test_a_success_clears_the_failure_count(loop: _Loop) -> None:
    loop.register(_BREAKS)
    loop.run()
    loop.register(_NO_CHANGE)
    loop.run(NOW + 1800)
    loop.register(_BREAKS)
    assert "もう一度試す" in loop.run(NOW + 1800 + _DAY) and not loop.filed()


def test_an_update_killed_every_time_is_filed(loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    def killed(*_args: object) -> str:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(dependency_update, "_update", killed)
        for count in range(dependency_update.FAILURE_LIMIT):
            with pytest.raises(KeyboardInterrupt):
                loop.run(NOW + 1800 * count)
    assert "打ち切られた" in loop.run(NOW + 7200)
    assert len(loop.filed()) == 1


def test_a_target_that_moved_during_ci_is_retried_without_a_failure(loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    other = loop.home / "other"
    git(loop.home, "clone", "--branch", "develop", str(loop.origin), str(other))
    wait = dependency_update._wait_ci

    def moved(*args) -> None:
        wait(*args)
        git(other, "commit", "--allow-empty", "-m", "ほかの変更")
        git(other, "push", "origin", "develop")

    with monkeypatch.context() as patch:
        patch.setattr(dependency_update, "_wait_ci", moved)
        assert "見送った" in loop.run() and "見送った" in loop.run(NOW + 1800)
    loop.run(NOW + 3600)
    assert loop.version() == "2" and not loop.filed()


def test_local_integration_during_ci_waits_for_publication(loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    before = loop.branches()["develop"]
    wait = dependency_update._wait_ci

    def integrate(*args) -> None:
        wait(*args)
        git(loop.worktree, "commit", "--allow-empty", "-m", "検証中に取り込んだ変更")

    with monkeypatch.context() as patch:
        patch.setattr(dependency_update, "_wait_ci", integrate)
        assert "見送った" in loop.run()
    assert loop.branches()["develop"] == before
    state = dependency_update.read_state(loop.context.directory)[REPO]
    assert state["failures"] == state["at"] == 0
    local = git_repository.git_output(loop.worktree, "rev-parse", "HEAD")
    git(loop.worktree, "push", "origin", "develop")
    assert "取り込んだ" in loop.run(NOW + 1800)
    assert git_repository.git_output(loop.worktree, "rev-parse", "HEAD^") == local
    assert git_repository.git_output(loop.worktree, "rev-parse", "HEAD") == loop.branches()["develop"]
    assert loop.version() == "2"


def test_only_publication_through_checkout_holds_the_lane_lock(loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    locked, run, wait = lane_records.target_locked, lane_records.git, dependency_update._wait_ci
    events = []
    common = lane_records.common(loop.worktree)

    @contextlib.contextmanager
    def observe(record, branch):
        with locked(record, branch):
            if record["common_dir"] == common and branch == "develop":
                events.append("lock")
                yield
                events.append("unlock")
            else:
                yield

    def ci(*args):
        events.append("ci")
        wait(*args)

    def command(tree, *argv):
        result = run(tree, *argv)
        if argv[0] == "push" and argv[-1].endswith(":refs/heads/develop"):
            events.append("push")
        if argv[:2] == ("merge", "--ff-only"):
            events.append("merge")
        return result

    monkeypatch.setattr(lane_records, "target_locked", observe)
    monkeypatch.setattr(lane_records, "git", command)
    monkeypatch.setattr(dependency_update, "_wait_ci", ci)
    assert "取り込んだ" in loop.run()
    assert events == ["ci", "lock", "push", "merge", "unlock"]


def test_unpublished_commits_wait_for_their_publication(loop: _Loop) -> None:
    git(loop.worktree, "commit", "--allow-empty", "-m", "公開前の変更")
    before = loop.branches()
    assert "公開前の変更" in loop.run() and loop.branches() == before


def test_a_repository_that_keeps_waiting_lets_the_others_go_first(loop: _Loop, monkeypatch: pytest.MonkeyPatch) -> None:
    git(loop.worktree, "commit", "--allow-empty", "-m", "公開前の変更")
    other = "github.com/example/other"
    item = dependency_update.publication_scope.repositories()[REPO]
    monkeypatch.setattr(dependency_update.publication_scope, "repositories", lambda: {REPO: item, other: item})
    commands = dict.fromkeys((REPO, other), dependency_update.Commands(_CHANGES, None))

    def order(now: float) -> list[str]:
        return [target.repo for target in dependency_update.due(loop.context.directory, commands, [], now)]

    assert order(NOW) == [REPO, other]
    assert "見送った" in loop.run()
    assert order(NOW + 1800) == [other, REPO]


def test_a_repository_with_a_merge_queue_receives_a_branch(loop: _Loop) -> None:
    config = '[tool.agent-toolkit.merge-queue]\nverification = ["true"]\nguide = "guide.md"\n'
    (loop.worktree / "pyproject.toml").write_text(config, encoding="utf-8")
    git(loop.worktree, "add", ".")
    git(loop.worktree, "commit", "-m", "chore: マージキューの設定")
    git(loop.worktree, "push")
    before = loop.branches()["develop"]
    assert "マージキューへ渡した" in loop.run()
    ((path, data, body),) = loop.filed()
    branch = str(data["merge_branch"])
    assert lane_merge_queue.waiting_branches(REPO, "develop") == [branch]
    assert set(loop.branches()) == {"develop", branch} and loop.branches()["develop"] == before
    assert loop.version(branch) == "2"
    assert lane_merge_queue.recorded_head(body) == loop.branches()[branch]
    assert loop.run(NOW + 3 * _DAY) == "", "取り込みを待つ間は、次の更新を始めない"
    path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: hold"), encoding="utf-8")
    assert loop.run(NOW + 5 * _DAY) == "" and branch in loop.branches(), "保留中のWIが渡したブランチを消さない"
