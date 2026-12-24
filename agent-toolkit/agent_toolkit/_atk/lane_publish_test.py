"""公開コマンド（`atk run-script publish-candidate`）の試験。

公開先は手元のbareのリポジトリ、forgeの応答は`gh`の応答の代役で置き換える。  pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import lane_publication, lane_publish, lane_records, wait_ci_forge, worktree_usage
from agent_toolkit._atk.wait_ci_records import RunListError
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement

__all__ = ["_flow"]

pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("own_process_tree")]

_REPOSITORY = "github.com/test/repo"


@dataclasses.dataclass
class _Site:
    """統合を終えた候補と、公開先・CIの代役。  pyfltr: allow-comment"""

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

    def publish(self, *args: str, branch: str = "main") -> tuple[int, dict[str, Any], str]:
        code, out, err = self.flow.atk(
            *("run-script", "publish-candidate", "--", "--work-dir", str(self.flow.repo)),
            *("--repository", _REPOSITORY, "--branch", branch, "--base", self.base, "--candidate", self.candidate),
            *("--record", str(self.flow.tmp / "publication.json"), "--lane-record", str(self.lane), *args),
        )
        # 経過を標準出力へ混ぜず、結果を1行だけ返す。  pyfltr: allow-comment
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
        runs = [
            {"databaseId": number, "name": f"ci-{number}", "workflowName": f"ci-{number}", "event": "push", "url": ""}
            | {"status": status, "conclusion": conclusion, "headSha": self.candidate, "createdAt": "2026-12-18T00:00:00Z"}
            for number, (status, conclusion) in enumerate(ci, 1)
        ]
        return (runs if sent else []) if command[:3] == ["gh", "run", "list"] else [{"total_count": 0, "jobs": []}]


@pytest.fixture(name="site")
def _site(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> _Site:
    monkeypatch.setattr(worktree_usage, "process_activity", lambda _worktree: None)
    wi = _add_awi(flow, "公開対象")
    base = _track(flow)
    lane = _publication_lane(flow, wi)
    _start(flow, wi)
    head = _implement(flow, lane, wi)
    candidate = _finalize(flow, lane, head)
    bare = git_repository.init_bare_repository(flow.tmp / "origin.git")
    git_repository.run_git(flow.repo, "remote", "set-url", "origin", str(bare))
    git_repository.run_git(flow.repo, "push", "--quiet", "origin", f"{base}:refs/heads/main")
    site = _Site(flow, base, candidate, pathlib.Path(lane["record_path"]), bare)

    normalize, run, wait = git_remote.normalize_remote_url, git_command.run, wait_ci.main

    def spy(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if args[0] == "push" and "origin" in args and "--dry-run" not in args and rest[:1] == (flow.repo,):
            site.pushes.append(list(args))
        return run(args, *rest, **kwargs)

    monkeypatch.setattr(git_remote, "normalize_remote_url", lambda url: _REPOSITORY if url == str(bare) else normalize(url))
    monkeypatch.setattr(git_command, "run", spy)
    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", site.gh)
    monkeypatch.setattr(
        lane_publish.wait_ci, "main", lambda argv: wait([*argv, "--registration-grace", "0", "--poll-interval", "0.01"])
    )
    return site


@pytest.mark.cpu_limit(6.0, reason="実Gitで統合した候補を、CIの失敗・再開・完了まで同じコマンドで公開する。")
def test_publication_returns_once_and_resumes_without_repeating(site: _Site) -> None:
    # 残りのrunが続いていても、失敗を見つけた時点で1回返す。  pyfltr: allow-comment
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

    # 送信の成立後、記録の前に止まった状態から続ける。  pyfltr: allow-comment
    record = pathlib.Path(result["record"])
    record.write_text(json.dumps(json.loads(record.read_text(encoding="utf-8")) | {"pushed": False}), encoding="utf-8")
    code, result, err = site.publish()
    assert code == 0 and result["pushed"], err
    assert len(site.pushes) == 1


@pytest.mark.cpu_limit(6.0, reason="実Gitで統合した候補を、送信前に止まる条件ごとに公開し、解消後に続ける。")
@pytest.mark.parametrize("stage", ["check", "baseline", "push"])
def test_publication_stops_before_sending(site: _Site, stage: str) -> None:
    repo = site.flow.repo
    if stage == "check":
        git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", site.candidate)
    elif stage == "baseline":
        site.ci_down = True
    else:
        other = git_repository.git_output(repo, "commit-tree", f"{site.base}^{{tree}}", "-p", site.base, "-m", "他者の送信")
        git_repository.run_git(repo, "push", "--quiet", str(site.bare), f"{other}:refs/heads/main")
        # git 2.56は、URLを指定したpushでも同じURLのremoteの追跡refを更新する。  pyfltr: allow-comment
        git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", site.base)
    before = site.published()
    code, result, err = site.publish()
    assert (code, result["stopped_at"], result["pushed"]) == (1, stage, False), err
    assert "次の操作: " in err
    assert site.published() == before and not site.pushes and site.lane.exists()

    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", site.base)
    git_repository.run_git(site.bare, "update-ref", "refs/heads/main", site.base)
    site.ci_down = False
    code, result, err = site.publish()
    assert code == 0 and site.published() == site.candidate, err


@pytest.mark.cpu_limit(6.0, reason="実Gitで統合した候補を、統合先の前進の後に公開する（送信前に一時的に失敗した時を含む）。")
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
    git_repository.run_git(site.flow.repo, "commit", "--allow-empty", "-m", "別のレーンの統合")

    site.ci_down = False
    code, result, err = site.publish()
    assert code == 0 and site.published() == site.candidate, err


@pytest.mark.cpu_limit(5.0, reason="実Gitで統合した候補を照合する間に、公開先branchを進めるか、候補を含まない位置へ動かす。")
@pytest.mark.parametrize("contained", [True, False], ids=["先端が進む", "候補を含まなくなる"])
def test_branch_moved_during_check(site: _Site, monkeypatch: pytest.MonkeyPatch, contained: bool) -> None:
    repo = site.flow.repo
    read = lane_publication.trailer_wis

    def move(*args: Any, **kwargs: Any) -> Any:
        parent = site.candidate if contained else site.base
        moved = git_repository.git_output(repo, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", "照合中の統合")
        git_repository.run_git(repo, "update-ref", "refs/heads/main", moved)
        return read(*args, **kwargs)

    monkeypatch.setattr(lane_publication, "trailer_wis", move)
    code, result, err = site.publish()
    if contained:
        assert code == 0 and site.published() == site.candidate, err
    else:
        assert (code, result["stopped_at"], site.pushes) == (1, "check", []) and "照合中に" in err, err


@pytest.mark.cpu_limit(5.0, reason="実Gitで統合した候補を公開し、明示起動した実行を同じコマンドで待つ。")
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


@pytest.mark.cpu_limit(5.0, reason="実Gitで統合した候補を、監視するCIがない公開先へ公開し、CIの後の工程と再開を確かめる。")
@pytest.mark.parametrize("passed", [wait_ci.EXIT_NO_CI_CONFIG, wait_ci.EXIT_CI_EXCLUDED])
def test_publication_without_monitored_ci_completes(site: _Site, monkeypatch: pytest.MonkeyPatch, passed: int) -> None:
    site.ci_defined = False
    waits: list[str] = []
    wait = lane_publish.wait_ci.main

    def observe(argv: list[str]) -> int:
        waits.append(argv[0])
        # GitLabの対象外の判定は、wait-ciの試験が確かめる。  pyfltr: allow-comment
        return passed if argv[0] == "--baseline" and passed == wait_ci.EXIT_CI_EXCLUDED else wait(argv)

    monkeypatch.setattr(lane_publish.wait_ci, "main", observe)
    # レーンは待機が始まるまで使用中とし、待機の後の回収だけが外せる。  pyfltr: allow-comment
    monkeypatch.setattr(worktree_usage, "worktree_activity", lambda *_a, **_k: None if "--baseline" in waits else "使用中")
    _push(site, site.base, "ready")
    _record_wi(site, 1, "adopted", "ready", site.base)

    code, result, err = site.publish()
    assert (code, result["stopped_at"], result["ci_exit"]) == (0, None, passed), err
    assert result["lanes"] == {str(site.lane): {"removed": True}} and not _remaining(site), err

    code, result, err = site.publish()
    assert (code, result["ci_exit"]) == (0, passed) and waits.count("--baseline") == 1, err


@pytest.mark.cpu_limit(5.0, reason="実Gitで統合した候補を、使用中のレーンを残して公開する。")
@pytest.mark.parametrize("released", [True, False])
def test_publication_judges_busy_lane_again_after_ci(site: _Site, monkeypatch: pytest.MonkeyPatch, released: bool) -> None:
    monkeypatch.setattr(
        worktree_usage, "worktree_activity", lambda *_a, **_k: None if released and site.queries > before else "使用中"
    )
    before = site.queries + 2  # 送信前の記録の2回の照会より後（CIの待機中）に空く。  pyfltr: allow-comment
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


@pytest.mark.cpu_limit(4.0, reason="実Gitで統合した候補を、CIを待たずに公開し、別の候補の記録の流用を拒む。")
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


@pytest.mark.cpu_limit(5.0, reason="実Gitの公開先へ、WIの状態と先端の組ごとの一時branchを置いて回収を確かめる。")
def test_publication_removes_settled_contained_branches_and_explains_the_rest(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered = lane_publish.lane_merge_preflight.shared_branches
    monkeypatch.setattr(lane_publish.lane_merge_preflight, "shared_branches", lambda *args: registered(*args) | {"registered"})
    # 同じ変更を別のcommitで取り込んだ枝と、候補に入っていない変更を持つ枝。  pyfltr: allow-comment
    rebased = _commit(site, site.base, site.candidate, "取り込み前の同じ変更")
    (site.flow.repo / "unpublished").write_text("候補にない変更\n", encoding="utf-8")
    git_repository.run_git(site.flow.repo, "add", "unpublished")
    tree = git_repository.git_output(site.flow.repo, "write-tree")
    git_repository.run_git(site.flow.repo, "rm", "--quiet", "-f", "unpublished")
    unmerged = git_repository.git_output(site.flow.repo, "commit-tree", tree, "-p", site.base, "-m", "未統合")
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
        "unmerged": (unmerged, ["rejected"], unmerged, "未統合"),
        "merged": (merged, ["adopted"], merged, "未統合"),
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

    code, _, err = site.publish()

    assert code == 0, err
    kept = {branch: reason for branch, (*_, reason) in cases.items() if reason} | {"handoff/lane": "対応するWIがない"}
    assert _remaining(site) == {*kept, *shared, "topic"}, err
    assert err.count("一時branchを") == 1 and f"一時branchを{len(kept)}件残した" in err
    rows = {line[2:].partition(": ")[0]: line for line in err.splitlines() if line.startswith("- ")}
    assert rows.keys() == kept.keys()
    assert all(reason in rows[branch] for branch, reason in kept.items()), err
    assert sum(":refs/heads/ready" in args for args in site.pushes) == 1


@pytest.mark.cpu_limit(4.0, reason="実Gitの公開先へ、CIの状態ごとの候補CIの枝を置いて回収を確かめる。")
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
    _push(site, site.base, done, running, absent, unknown)
    _push(site, _commit(site, site.candidate, site.base, "検証中の候補"), ahead)

    code, _, err = site.publish()

    assert code == 0 and _remaining(site) == {running, absent, unknown, ahead}, err
    for branch, reason in {running: "使用中", absent: "判定不能", unknown: "判定不能", ahead: "未統合"}.items():
        assert f"- {branch}: {reason}" in err


@pytest.mark.cpu_limit(4.0, reason="実Gitの公開先で、照合の後に進んだ一時branchを残すことを確かめる。")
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


@pytest.mark.cpu_limit(4.0, reason="実Gitで引き渡し前後のWIと公開先の先端を照合する。")
@pytest.mark.parametrize("case", ["ready", "adopted", "running", "old", "unknown"])
def test_released_handoff_requires_the_whole_observation_group(site: _Site, case: str) -> None:
    head = site.candidate
    branch = f"handoff/lane-03-{head}"
    _push(site, head, branch)
    notes = site.flow.notes
    body = f"先端: {head}\nCI: 成功"
    paths = [notes / "2026" / "12" / _record_wi(site, n, "processing", branch, body) for n in (301, 302)]
    for path in paths:
        value = f"observation:\n  resume: observe\n  commit: {head}\n---\n\n"
        text = path.read_text(encoding="utf-8").replace("---\n\n", value, 1)
        path.write_text(text, encoding="utf-8")
    git_repository.run_git(notes, "add", "2026/12")
    git_repository.run_git(notes, "commit", "-m", "引き渡し")
    for path in paths:
        path.write_text(path.read_text(encoding="utf-8").replace(f"merge_branch: {branch}\n", ""), encoding="utf-8")
    git_repository.run_git(notes, "commit", "-am", "観測へ移す")
    if case == "running":
        site.branch_ci[branch] = [("in_progress", None)]
    elif case == "old":
        paths[1].write_text(paths[1].read_text(encoding="utf-8").replace(head, site.base), encoding="utf-8")
    elif case == "unknown":
        paths[1].unlink()
    elif case == "adopted":
        paths[1].write_text(
            paths[1].read_text(encoding="utf-8").replace("state: processing", "state: adopted"), encoding="utf-8"
        )
    code, _, err = site.publish()
    kept = case not in {"ready", "adopted"}
    assert code == 0 and (branch in _remaining(site)) == kept, err
    assert (branch in err) == kept


def test_unpublished_and_unrecorded_handoffs_stay_with_warnings(site: _Site) -> None:
    head = _commit(site, site.candidate, site.base, "未公開")
    unpublished = f"handoff/lane-03-{head}"
    unrecorded = f"handoff/lane-04-{site.candidate}"
    _push(site, head, unpublished)
    _push(site, site.candidate, unrecorded)
    code, _, err = site.publish()
    assert code == 0 and _remaining(site) == {unpublished, unrecorded}, err
    assert f"{unpublished}: 未統合（先端を公開していない）" in err
    assert f"{unrecorded}: 判定不能（対応するWIがない" in err
