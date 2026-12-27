from __future__ import annotations

import dataclasses
import json
import pathlib
import types
from typing import Any

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import (
    lane_publication,
    lane_publish,
    lane_records,
    merge_queue_settings,
    publication_mark,
    wait_ci_forge,
    worktree_usage,
)
from agent_toolkit._atk.wait_ci_records import RunListError
from agent_toolkit._common import agents_db
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_template import LaneTemplate, _lane_tmp_path
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement

__all__ = ["_flow", "_lane_tmp_path"]

pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("own_process_tree")]

_REPOSITORY = "github.com/test/repo"


@dataclasses.dataclass
class _Site:
    flow: _Flow
    base: str
    candidate: str
    lane: pathlib.Path
    bare: pathlib.Path
    ci: list[tuple[str, str | None]] = dataclasses.field(default_factory=lambda: [("completed", "success")])
    ci_down: bool = False
    ci_defined: bool = True
    branch_ci: dict[str, list[tuple[str, str | None]] | None] = dataclasses.field(default_factory=dict)
    queries: int = 0
    pushes: list[list[str]] = dataclasses.field(default_factory=list)

    def publish(self, *args: str, branch: str = "main", repository: str = _REPOSITORY) -> tuple[int, dict[str, Any], str]:
        code, out, err = self.flow.atk(
            *("run-script", "publish-candidate", "--", "--work-dir", str(self.flow.repo)),
            *("--repository", repository, "--branch", branch, "--base", self.base, "--candidate", self.candidate),
            *("--record", str(self.flow.tmp / "publication.json"), "--lane-record", str(self.lane), *args),
        )
        assert len(out.splitlines()) == 1, out + err
        return code, json.loads(out), err

    def published(self) -> str:
        return git_repository.git_output(self.bare, "rev-parse", "refs/heads/main")

    def gh(self, command: list[str], _timeout: float, _description: str, **_kwargs: Any) -> Any:
        self.queries += 1
        if self.ci_down:
            raise RunListError("gh: 接続できない")
        target = " ".join(command)
        if "/git/trees/" in target:
            tree = [{"type": "blob", "path": ".github/workflows/ci.yaml"}] if self.ci_defined else []
            return {"truncated": False, "tree": tree}
        if "check-suites" in target:
            return [{"total_count": 0, "check_suites": []}]
        branch = command[command.index("--branch") + 1] if "--branch" in command else ""
        ci = self.branch_ci.get(branch, self.ci)
        if ci is None:
            raise RunListError("gh: 接続できない")
        sent = self.published() == self.candidate
        head = command[command.index("--commit") + 1] if "--commit" in command else ""
        runs = [
            {"databaseId": number, "name": f"ci-{number}", "workflowName": f"ci-{number}", "event": "push", "url": ""}
            | {"status": status, "conclusion": conclusion, "headSha": head, "createdAt": "2026-12-18T00:00:00Z"}
            for number, (status, conclusion) in enumerate(ci, 1)
        ]
        return (runs if sent else []) if command[:3] == ["gh", "run", "list"] else [{"total_count": 0, "jobs": []}]


type _Publication = tuple[str, str, pathlib.Path]


@pytest.fixture(name="lane_template", scope="module")
def _lane_template(tmp_path_factory: pytest.TempPathFactory) -> LaneTemplate[_Publication]:
    return LaneTemplate(tmp_path_factory.mktemp("publish"))


@pytest.fixture(name="site")
def _site(
    tmp_path: pathlib.Path,
    lane_template: LaneTemplate[_Publication],
    request: pytest.FixtureRequest,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> _Site:
    monkeypatch.setattr(worktree_usage, "process_activity", lambda _worktree: None)
    bare = tmp_path / "origin.git"

    def build() -> _Publication:
        source: _Flow = request.getfixturevalue("flow")
        wi = _add_awi(source, "公開対象")
        base = _track(source)
        lane = _publication_lane(source, wi)
        _start(source, wi)
        head = _implement(source, lane, wi)
        candidate = _finalize(source, lane, head)
        git_repository.init_bare_repository(bare)
        git_repository.run_git(source.repo, "remote", "set-url", "origin", str(bare))
        git_repository.run_git(source.repo, "push", "--quiet", "origin", f"{base}:refs/heads/main")
        return base, candidate, pathlib.Path(lane["record_path"])

    base, candidate, path = lane_template.prepare(build)
    flow = _Flow(tmp_path, tmp_path / "repo", tmp_path / "notes", capsys)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(flow.notes))
    monkeypatch.setenv(lane_records.SESSION_ENV, "flow-owner")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "flow-owner")
    site = _Site(flow, base, candidate, path, bare)

    normalize, run, wait = git_remote.normalize_remote_url, git_command.run, wait_ci.main

    def spy(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if args[0] == "push" and "origin" in args and "--dry-run" not in args and rest[:1] == (flow.repo,):
            site.pushes.append(list(args))
        return run(args, *rest, **kwargs)

    monkeypatch.setattr(git_remote, "normalize_remote_url", lambda url: _REPOSITORY if url == str(bare) else normalize(url))
    monkeypatch.setattr(git_command, "run", spy)
    monkeypatch.setattr(wait_ci_forge, "run_forge_json_command", site.gh)
    monkeypatch.setattr(
        lane_publish.wait_ci, "main", lambda argv: wait([*argv, "--registration-grace", "0", "--poll-interval", "0.01"])
    )
    return site


@pytest.mark.cpu_limit(6.0, reason="実Gitで取り込んだ候補を、CIの失敗・再開・完了まで同じコマンドで公開する。")
def test_publication_returns_once_and_resumes_without_repeating(site: _Site) -> None:
    site.ci = [("completed", "failure"), ("in_progress", None)]
    code, result, err = site.publish(branch="refs/heads/main")
    assert (code, result["stopped_at"], result["ci_exit"], result["pushed"]) == (1, "ci", wait_ci.EXIT_NEW_FAILURE, True), err
    assert site.published() == site.candidate and len(site.pushes) == 1
    assert [row["settlement"] for row in result["wis"]] == ["adopted"]
    assert result["lanes"] == {str(site.lane): {"removed": True}} and not site.lane.exists()

    site.ci = [("completed", "success"), ("completed", "success")]
    code, result, err = site.publish()
    assert (code, result["stopped_at"], result["ci_exit"]) == (0, None, 0), err
    queries = site.queries
    assert site.publish()[0] == 0 and site.queries == queries

    record = pathlib.Path(result["record"])
    record.write_text(json.dumps(json.loads(record.read_text(encoding="utf-8")) | {"pushed": False}), encoding="utf-8")
    code, result, err = site.publish()
    assert code == 0 and result["pushed"], err
    assert len(site.pushes) == 1


def test_publication_waits_for_a_complete_baseline(site: _Site, monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = site.flow.tmp / "publication.ci-baseline.json"
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        assert not site.pushes and not baseline.exists()
        now += seconds

    def gh(command: list[str], timeout: float, description: str, **kwargs: Any) -> Any:
        if not site.pushes:
            if command[:3] == ["gh", "run", "list"]:
                return [{"databaseId": i, "event": "push"} for i in ([7] if now < 300 else [7, 8])]
            if now < 300:
                raise RunListError("gh: You have exceeded a secondary rate limit. (HTTP 403)")
        return site.gh(command, timeout, description, **kwargs)

    monkeypatch.setattr(wait_ci, "time", types.SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(wait_ci_forge, "run_forge_json_command", gh)
    code, result, err = site.publish("--ci-timeout", "90")
    assert (code, result["stopped_at"], now) == (1, "baseline", 90), err
    assert not baseline.exists() and site.published() == site.base and not site.pushes
    code, result, err = site.publish("--ci-timeout", "900")
    assert code == 0 and site.published() == site.candidate and len(site.pushes) == 1, err
    assert json.loads(baseline.read_text(encoding="utf-8"))["run_ids"] == [7, 8]


@pytest.mark.cpu_limit(6.0, reason="実Gitで取り込んだ候補を、送信前に止まる条件ごとに公開し、解消後に続ける。")
@pytest.mark.parametrize("stage", ["check", "baseline", "push"])
def test_publication_stops_before_sending(site: _Site, stage: str, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = site.flow.repo
    monkeypatch.setenv(agents_db.AGENT_ENV, "publisher")
    if stage == "check":
        git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", site.candidate)
    elif stage == "baseline":
        site.ci_down = True
    else:
        other = git_repository.git_output(repo, "commit-tree", f"{site.base}^{{tree}}", "-p", site.base, "-m", "他者の送信")
        git_repository.run_git(repo, "push", "--quiet", str(site.bare), f"{other}:refs/heads/main")
        git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", site.base)
    before = site.published()
    code, result, err = site.publish()
    assert (code, result["stopped_at"], result["pushed"]) == (1, stage, False), err
    assert "次の操作: " in err
    assert site.published() == before and not site.pushes and site.lane.exists()
    assert publication_mark.repository("publisher") == repo.resolve()

    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", site.base)
    git_repository.run_git(site.bare, "update-ref", "refs/heads/main", site.base)
    site.ci_down = False
    code, result, err = site.publish()
    assert code == 0 and site.published() == site.candidate, err
    assert publication_mark.repository("publisher") is None


@pytest.mark.cpu_limit(6.0, reason="実Gitで取り込んだ候補を、統合先の前進の後に公開する（送信前に一時的に失敗した時を含む）。")
@pytest.mark.parametrize("stage", ["check", "baseline", "push"])
def test_checked_candidate_is_sent_after_integration_advances(site: _Site, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    run = git_command.run

    def unreachable(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if args[0] == "push" and "origin" in args:
            raise OSError("通信エラー")
        return run(args, *rest, **kwargs)

    if stage != "check":
        with monkeypatch.context() as patch:
            if stage == "push":
                patch.setattr(git_command, "run", unreachable)
            site.ci_down = stage == "baseline"
            code, result, err = site.publish()
        assert (code, result["stopped_at"], result["pushed"]) == (1, stage, False), err
    git_repository.run_git(site.flow.repo, "commit", "--allow-empty", "-m", "別のレーンの取り込み")

    site.ci_down = False
    code, result, err = site.publish()
    assert code == 0 and site.published() == site.candidate, err


@pytest.mark.cpu_limit(
    5.0, reason="実Gitで取り込んだ候補を照合する間に、公開先ブランチを進めるか、候補を含まない位置へ動かす。"
)
@pytest.mark.parametrize("contained", [True, False], ids=["先端が進む", "候補を含まなくなる"])
def test_branch_moved_during_check(site: _Site, monkeypatch: pytest.MonkeyPatch, contained: bool) -> None:
    repo = site.flow.repo
    read = lane_publication.trailer_wis

    def move(*args: Any, **kwargs: Any) -> Any:
        parent = site.candidate if contained else site.base
        moved = git_repository.git_output(repo, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", "照合中の取り込み")
        git_repository.run_git(repo, "update-ref", "refs/heads/main", moved)
        return read(*args, **kwargs)

    monkeypatch.setattr(lane_publication, "trailer_wis", move)
    code, result, err = site.publish()
    if contained:
        assert code == 0 and site.published() == site.candidate, err
    else:
        assert (code, result["stopped_at"], site.pushes) == (1, "check", []) and "照合中に" in err, err


@pytest.mark.cpu_limit(5.0, reason="実Gitで取り込んだ候補を公開し、明示起動した実行を同じコマンドで待つ。")
@pytest.mark.parametrize("first", [wait_ci.EXIT_CI_EXCLUDED, wait_ci.EXIT_SUCCESS])
def test_explicit_pipeline_is_waited_by_the_same_command(site: _Site, monkeypatch: pytest.MonkeyPatch, first: int) -> None:
    waits: list[list[str]] = []

    def wait(argv: list[str]) -> int:
        if argv[0] == "--write-baseline":
            return 0
        waits.append(argv)
        return 0 if "--pipeline-id" in argv else first

    monkeypatch.setattr(lane_publish.wait_ci, "main", wait)
    code, result, err = site.publish("--forge", "gitlab")
    assert (code, result["ci_exit"]) == (0, first), err
    for _ in range(2):
        code, result, err = site.publish("--forge", "gitlab", "--pipeline-id", "7")
        assert code == 0 and result["ci_exit"] == 0, err
    assert len(waits) == 2 and waits[1][waits[1].index("--pipeline-id") + 1] == "7"
    assert len(site.pushes) == 1


@pytest.mark.cpu_limit(5.0, reason="実Gitで取り込んだ候補を、監視するCIがない公開先へ公開し、CIの後の工程と再開を確かめる。")
@pytest.mark.parametrize("passed", [wait_ci.EXIT_NO_CI_CONFIG, wait_ci.EXIT_CI_EXCLUDED])
def test_publication_without_monitored_ci_completes(site: _Site, monkeypatch: pytest.MonkeyPatch, passed: int) -> None:
    site.ci_defined = False
    waits: list[str] = []
    wait = lane_publish.wait_ci.main

    def observe(argv: list[str]) -> int:
        waits.append(argv[0])
        return passed if argv[0] == "--baseline" and passed == wait_ci.EXIT_CI_EXCLUDED else wait(argv)

    monkeypatch.setattr(lane_publish.wait_ci, "main", observe)
    monkeypatch.setattr(worktree_usage, "worktree_activity", lambda *_a, **_k: None if "--baseline" in waits else "使用中")
    _push(site, site.base, "ready")
    _record_wi(site, 1, "adopted", "ready", site.base)

    code, result, err = site.publish()
    assert (code, result["stopped_at"], result["ci_exit"]) == (0, None, passed), err
    assert result["lanes"] == {str(site.lane): {"removed": True}} and not _remaining(site), err

    code, result, err = site.publish()
    assert (code, result["ci_exit"]) == (0, passed) and waits.count("--baseline") == 1, err


@pytest.mark.cpu_limit(5.0, reason="実Gitで取り込んだ候補を、使用中のレーンを残して公開する。")
@pytest.mark.parametrize("released", [True, False])
def test_publication_judges_busy_lane_again_after_ci(site: _Site, monkeypatch: pytest.MonkeyPatch, released: bool) -> None:
    monkeypatch.setattr(
        worktree_usage, "worktree_activity", lambda *_a, **_k: None if released and site.queries > before else "使用中"
    )
    before = site.queries + 2
    code, result, err = site.publish()
    assert code == 0 and result["ci_exit"] == 0, err
    assert result["lanes"][str(site.lane)]["removed"] is released and site.lane.exists() is not released
    assert ("使用中" in json.dumps(result["lanes"], ensure_ascii=False)) is not released
    assert ("回収していないレーンがある" in err) is not released


@pytest.mark.cpu_limit(4.0, reason="別の送信先への公開と短縮名での再開を実Gitで確かめる。")
def test_publish_full_destination_and_resume_with_short_name(site: _Site) -> None:
    ref = "refs/heads/topic/release"
    code, result, err = site.publish("--skip-ci", "--destination", ref, "--destination-absent")
    assert code == 0 and result["ref"] == ref, err
    assert git_repository.git_output(site.bare, "rev-parse", ref) == site.candidate
    assert site.published() == site.base
    code, _, err = site.publish("--skip-ci", "--destination", "topic/release", "--destination-absent")
    assert code == 0 and len(site.pushes) == 1, err


@pytest.mark.cpu_limit(4.0, reason="実Gitで取り込んだ候補を、CIを待たずに公開し、別の候補の記録の流用を拒む。")
def test_publication_without_ci_and_foreign_record(site: _Site) -> None:
    code, result, err = site.publish("--skip-ci")
    assert code == 0 and result["ci_exit"] is None and not site.queries, err
    code, out, err = site.flow.atk(
        *("run-script", "publish-candidate", "--", "--work-dir", str(site.flow.repo), "--repository", _REPOSITORY),
        *("--branch", "main", "--base", site.candidate, "--candidate", site.base, "--record", result["record"]),
    )
    assert code == 1 and not out and "別の公開" in err


def _record_wi(site: _Site, number: int, state: str, branch: str, body: str) -> str:
    directory = site.flow.notes / "2026" / "12"
    directory.mkdir(parents=True, exist_ok=True)
    name = f"20261201-120000-{number:03}.md"
    (directory / name).write_text(
        f"---\ntarget_repo: {_REPOSITORY}\ntype: awi\nstate: {state}\nmerge_branch: {branch}\n---\n\n# test\n\n{body}\n",
        encoding="utf-8",
    )
    return name


@pytest.mark.parametrize(
    "suffix", ["", "（反映内容1）", "（注）別名.md", "(注)", "（注）.md", "（注", "（注）（別）", "別名（注）"]
)
def test_publication_checks_only_a_single_trailing_annotation(site: _Site, suffix: str) -> None:
    wi = _record_wi(site, 911, "adopted", "topic", "")
    repo = site.flow.repo
    git_repository.run_git(repo, "commit", "--allow-empty", "-m", f"test: 注記の照合\n\nWI: {wi}\nWI: {wi}{suffix}")
    site.candidate = git_repository.git_output(repo, "rev-parse", "HEAD")
    code, result, err = site.publish()
    if suffix in ("", "（反映内容1）"):
        assert code == 0 and result["pushed"], err
        assert result["wis"].count({"name": wi, "settlement": "adopted"}) == 1
        assert ("規範外" in err) == bool(suffix)
    else:
        assert code == 1 and result["stopped_at"] == "check" and not site.pushes, err
        assert wi + suffix in err


def _push(site: _Site, head: str, *branches: str) -> None:
    git_repository.run_git(site.flow.repo, "push", "--quiet", "origin", *(f"{head}:refs/heads/{name}" for name in branches))


def _remaining(site: _Site) -> set[str]:
    listed = git_repository.git_output(site.bare, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads")
    return set(listed.splitlines()) - {"main"}


def _commit(site: _Site, parent: str, tree: str, message: str) -> str:
    return git_repository.git_output(site.flow.repo, "commit-tree", f"{tree}^{{tree}}", "-p", parent, "-m", message)


@pytest.mark.cpu_limit(5.0, reason="実Gitの公開先へ、WIの状態と先端の組ごとの一時ブランチを置いて回収を確かめる。")
def test_publication_removes_settled_contained_branches_and_explains_the_rest(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered = lane_publish.lane_merge_preflight.shared_branches
    monkeypatch.setattr(
        lane_publish.lane_merge_preflight,
        "shared_branches",
        lambda *args: registered(*args) | ({"registered"} if args[2] == _REPOSITORY else set()),
    )
    rebased = _commit(site, site.base, site.candidate, "取り込み前の同じ変更")
    (site.flow.repo / "unpublished").write_text("候補にない変更\n", encoding="utf-8")
    git_repository.run_git(site.flow.repo, "add", "unpublished")
    tree = git_repository.git_output(site.flow.repo, "write-tree")
    git_repository.run_git(site.flow.repo, "rm", "--quiet", "-f", "unpublished")
    unmerged = git_repository.git_output(site.flow.repo, "commit-tree", tree, "-p", site.base, "-m", "未取り込み")
    merged = git_repository.git_output(
        *(site.flow.repo, "commit-tree", f"{site.candidate}^{{tree}}", "-p", site.base, "-p", rebased, "-m", "merge")
    )
    cases = {
        "ready": (site.base, ["adopted"] * 3, site.base, None),
        "rejected": (site.base, ["adopted", "rejected"], site.base, None),
        "short": (site.base, ["adopted"], site.base[:10], None),
        "rebased": (rebased, ["adopted"], rebased, None),
        "pending": (site.base, ["adopted", "processing"], site.base, "（processing）"),
        "changed": (site.candidate, ["adopted"], site.base, "WIの記録と違い"),
        "unmerged": (unmerged, ["rejected"], unmerged, "未取り込み"),
        "merged": (merged, ["adopted"], merged, "未取り込み"),
    }
    number = 0
    for branch, (head, states, body, _) in cases.items():
        _push(site, head, branch)
        for state in states:
            number += 1
            _record_wi(site, number, state, branch, body)
    for branch in (shared := ["develop", "registered", "release/next"]):
        _push(site, site.base, branch)
        number += 1
        _record_wi(site, number, "adopted", branch, site.base)
    _push(site, site.base, "handoff/lane", "topic")

    code, _, err = site.publish(repository="github.com/Other/Repo")
    assert code == 1 and not site.pushes
    assert "github.com/other/repo" in err and f"origin: {_REPOSITORY}" in err

    code, result, err = site.publish(repository="github.com/Test/Repo")

    assert code == 0, err
    assert result["repository"] == _REPOSITORY
    kept = {branch: reason for branch, (*_, reason) in cases.items() if reason} | {"handoff/lane": "対応するWIがない"}
    assert _remaining(site) == {*kept, *shared, "topic"}, err
    assert err.count("一時ブランチを") == 1 and f"一時ブランチを{len(kept)}件残した" in err
    rows = {line[2:].partition(": ")[0]: line for line in err.splitlines() if line.startswith("- ")}
    assert rows.keys() == kept.keys()
    assert all(reason in rows[branch] for branch, reason in kept.items()), err
    assert sum(":refs/heads/ready" in args for args in site.pushes) == 1


@pytest.mark.cpu_limit(4.0, reason="実Gitの公開先へ、CIの状態ごとの候補CIのブランチを置いて回収を確かめる。")
def test_publication_removes_ci_branches_only_after_their_ci_ended(site: _Site) -> None:
    done, running, absent, unknown, ahead = (
        f"ci-candidate/{name}" for name in ("done", "running", "absent", "unknown", "ahead")
    )
    site.branch_ci = {
        done: [("completed", "failure")],
        running: [("completed", "success"), ("in_progress", None)],
        absent: [],
        unknown: None,
    }
    lane = "ci-lane/done"
    site.branch_ci[lane] = [("completed", "success")]
    _push(site, site.base, done, running, absent, unknown, lane)
    _push(site, _commit(site, site.candidate, site.base, "検証中の候補"), ahead)

    code, _, err = site.publish()

    assert code == 0 and _remaining(site) == {running, absent, unknown, ahead}, err
    for branch, reason in {running: "使用中", absent: "判定不能", unknown: "判定不能", ahead: "未取り込み"}.items():
        assert f"- {branch}: {reason}" in err


@pytest.mark.cpu_limit(4.0, reason="実Gitの公開先で、照合の後に進んだ一時ブランチを残すことを確かめる。")
def test_publication_keeps_a_branch_moved_after_the_check(site: _Site, monkeypatch: pytest.MonkeyPatch) -> None:
    _push(site, site.base, "ready")
    _record_wi(site, 1, "adopted", "ready", site.base)
    contains = lane_records.is_ancestor

    def move(tree: pathlib.Path, ancestor: str, descendant: str) -> bool:
        if site.published() == site.candidate:
            git_repository.run_git(site.bare, "update-ref", "refs/heads/ready", site.candidate)
        return contains(tree, ancestor, descendant)

    monkeypatch.setattr(lane_records, "is_ancestor", move)
    code, _, err = site.publish()
    assert code == 0 and _remaining(site) == {"ready"}, err
    assert "- ready: 判定不能（照合か削除の失敗" in err


@pytest.mark.parametrize("queued", [True, False])
def test_published_handoff_without_ci_is_removed_only_with_a_merge_queue(
    site: _Site, monkeypatch: pytest.MonkeyPatch, queued: bool
) -> None:
    absent, running = f"handoff/lane-05-{site.base}", f"handoff/lane-06-{site.base}"
    site.branch_ci = {absent: [], running: [("in_progress", None)]}
    settings = merge_queue_settings.Settings(["verify"], "guide.md") if queued else None
    monkeypatch.setattr(merge_queue_settings, "settings", lambda _tree, _commit: settings)
    for number, branch in enumerate((absent, running), 1):
        _push(site, site.base, branch)
        _record_wi(site, number, "adopted", branch, site.base)
    code, _, err = site.publish()
    assert code == 0 and _remaining(site) == ({running} if queued else {absent, running}), err
    assert f"- {running}: 使用中" in err
    assert (f"- {absent}: 判定不能（先端のCIの記録がない" in err) is not queued


def test_unpublished_and_unrecorded_handoffs_stay_with_warnings(site: _Site) -> None:
    head = _commit(site, site.candidate, site.base, "未公開")
    unpublished = f"handoff/lane-03-{head}"
    unrecorded = f"handoff/lane-04-{site.candidate}"
    _push(site, head, unpublished)
    _push(site, site.candidate, unrecorded)
    code, _, err = site.publish()
    assert code == 0 and _remaining(site) == {unpublished, unrecorded}, err
    assert f"{unpublished}: 判定不能（対応するWIがない" in err
    assert f"{unrecorded}: 判定不能（対応するWIがない" in err


@pytest.mark.parametrize("agent", ["", "publisher"])
def test_publication_outside_a_repository_explains_the_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    monkeypatch.setenv(agents_db.AGENT_ENV, agent)
    oid = "1" * 40
    code = lane_publish.main(
        [
            *("--work-dir", str(tmp_path), "--repository", _REPOSITORY, "--branch", "main"),
            *("--base", oid, "--candidate", oid, "--record", str(tmp_path / "record.json")),
        ]
    )
    assert code == 1 and "次の操作: " in capsys.readouterr().err


def test_publication_keeps_other_fetch_results_when_a_branch_is_missing_locally(site: _Site) -> None:
    clone = site.flow.tmp / "clone"
    git_repository.run_git(site.flow.tmp, "clone", "--quiet", str(site.flow.repo), str(clone))
    (clone / "unpublished").write_text("候補にない変更\n", encoding="utf-8")
    git_repository.run_git(clone, "add", "unpublished")
    trees = {"rebased": f"{site.candidate}^{{tree}}", "unmerged": git_repository.git_output(clone, "write-tree")}
    heads = {
        branch: git_repository.git_output(clone, "commit-tree", tree, "-p", site.base, "-m", "ほかの複製の変更")
        for branch, tree in trees.items()
    }
    git_repository.run_git(
        clone, "push", "--quiet", str(site.bare), *(f"{oid}:refs/heads/{name}" for name, oid in heads.items())
    )
    for number, (branch, head) in enumerate(heads.items(), 1):
        assert git_command.run(["cat-file", "-e", head], site.flow.repo, capture_output=True).returncode
        _record_wi(site, number, "adopted", branch, head)
    fetched = pathlib.Path(git_repository.git_output(site.flow.repo, "rev-parse", "--absolute-git-dir")) / "FETCH_HEAD"
    fetched.write_text("ほかの担当が取得した結果\n", encoding="utf-8")

    code, _, err = site.publish()

    assert code == 0, err
    assert _remaining(site) == {"unmerged"}, err
    assert fetched.read_text(encoding="utf-8") == "ほかの担当が取得した結果\n"
