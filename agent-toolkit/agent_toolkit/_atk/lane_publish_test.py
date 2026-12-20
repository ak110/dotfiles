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
from agent_toolkit._atk import lane_activity, lane_publish, wait_ci_forge
from agent_toolkit._atk.wait_ci_records import RunListError
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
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
            return {"truncated": False, "tree": [{"type": "blob", "path": ".github/workflows/ci.yaml"}]}
        if "check-suites" in target:
            return [{"total_count": 0, "check_suites": []}]
        sent = self.published() == self.candidate
        runs = [
            {"databaseId": number, "name": f"ci-{number}", "workflowName": f"ci-{number}", "event": "push", "url": ""}
            | {"status": status, "conclusion": conclusion, "headSha": self.candidate, "createdAt": "2026-12-18T00:00:00Z"}
            for number, (status, conclusion) in enumerate(self.ci, 1)
        ]
        return (runs if sent else []) if command[:3] == ["gh", "run", "list"] else [{"total_count": 0, "jobs": []}]


@pytest.fixture(name="site")
def _site(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> _Site:
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)
    wi = _add_awi(flow, "公開対象")
    base = _track(flow)
    lane = _publication_lane(flow, wi)
    _start(flow, wi)
    head = _implement(flow, lane, wi)
    candidate = _finalize(flow, lane, head, [{"name": wi, "commands": [_adopt(flow, wi, head)]}])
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


@pytest.mark.cpu_limit(6.0, reason="実Gitで統合した候補を、送信前の一時的な失敗と統合先の前進の後に公開する。")
@pytest.mark.parametrize("stage", ["baseline", "push"])
def test_checked_candidate_is_sent_after_integration_advances(site: _Site, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    run = git_command.run

    def unreachable(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if args[0] == "push" and "origin" in args:
            raise OSError("通信エラー")
        return run(args, *rest, **kwargs)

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
    assert site.publish("--forge", "gitlab")[1]["ci_exit"] == first
    for _ in range(2):
        code, result, err = site.publish("--forge", "gitlab", "--pipeline-id", "7")
        assert code == 0 and result["ci_exit"] == 0, err
    assert len(waits) == 2 and waits[1][waits[1].index("--pipeline-id") + 1] == "7"
    assert len(site.pushes) == 1


@pytest.mark.cpu_limit(5.0, reason="実Gitで統合した候補を、使用中のレーンを残して公開する。")
@pytest.mark.parametrize("released", [True, False])
def test_publication_judges_busy_lane_again_after_ci(site: _Site, monkeypatch: pytest.MonkeyPatch, released: bool) -> None:
    monkeypatch.setattr(
        lane_activity, "worktree_activity", lambda *_a, **_k: None if released and site.queries > before else "使用中"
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


def test_publication_removes_only_complete_groups(site: _Site, monkeypatch: pytest.MonkeyPatch) -> None:
    registered = lane_publish.lane_run_merge._shared_branches
    monkeypatch.setattr(lane_publish.lane_run_merge, "_shared_branches", lambda *args: registered(*args) | {"registered"})
    directory = site.flow.notes / "2026" / "12"
    directory.mkdir(parents=True, exist_ok=True)
    branches = ["ready", "pending", "rejected", "changed", "develop", "registered", "release/next"]
    for index, branch in enumerate(branches):
        git_repository.run_git(site.flow.repo, "push", "origin", f"{site.base}:refs/heads/{branch}")
        for num in range(3):
            state = {"pending": "inbox", "rejected": "rejected"}.get(branch, "adopted") if num == 2 else "adopted"
            head = site.candidate if branch == "changed" else site.base
            (directory / f"20261201-12000{index}-00{num + 1}.md").write_text(
                f"---\ntarget_repo: {_REPOSITORY}\ntype: awi\nstate: {state}\n"
                f"merge_branch: {branch}\n---\n\n# test\n\n{head}\n",
                encoding="utf-8",
            )
    code, _, err = site.publish()
    assert code == 0, err
    assert "changed" in err and "rejected" in err
    assert set(
        git_repository.git_output(site.bare, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").splitlines()
    ) == {"main", *branches[1:]}
    assert sum(":refs/heads/ready" in args for args in site.pushes) == 1
