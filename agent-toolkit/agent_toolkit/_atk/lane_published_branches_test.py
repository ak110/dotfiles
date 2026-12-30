from __future__ import annotations

import dataclasses
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_published_branches, lane_records
from agent_toolkit._atk.wi import assignments
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow

__all__ = ["_flow"]

pytestmark = [pytest.mark.cpu_limit(4.0, reason="実Gitの公開先へ一時ブランチを置き、照会と削除を確かめる。")]

_REPOSITORY = "github.com/test/repo"


@dataclasses.dataclass
class _Site:
    flow: _Flow
    bare: pathlib.Path
    base: str
    published: str
    monkeypatch: pytest.MonkeyPatch

    def push(self, head: str, *branches: str) -> None:
        refs = (f"{head}:refs/heads/{name}" for name in branches)
        git_repository.run_git(self.flow.repo, "push", "--quiet", str(self.bare), *refs)

    def handoff(self, wi: str, head: str | None = None) -> str:
        head = head or self.base
        branch = f"handoff/lane-{wi}-{head}"
        self.push(head, branch)
        return branch

    def commit(self, parent: str) -> str:
        return git_repository.git_output(self.flow.repo, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", "別の変更")

    def record(self, wi: str, state: str, *fields: str, body: str = "") -> None:
        path = self.flow.notes / "2026" / "12" / f"{wi}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        head = "\n".join(["---", f"target_repo: {_REPOSITORY}", "type: awi", f"state: {state}", *fields, "---"])
        path.write_text(f"{head}\n\n# test\n\n{body}\n", encoding="utf-8")
        git_repository.commit_all(self.flow.notes, "chore: WI")
        git_repository.run_git(self.flow.notes, "push", "--quiet")

    def run(self, *args: str, repository: str = _REPOSITORY) -> tuple[int, dict[str, Any], str]:
        with self.monkeypatch.context() as patch:
            patch.setattr(lane_published_branches.pathlib.Path, "cwd", lambda: self.flow.repo)
            code = lane_published_branches.main(["--repository", repository, "--branch", "main", *args])
        captured = self.flow.capsys.readouterr()
        return code, json.loads(captured.out) if captured.out else {}, captured.err

    def remaining(self) -> set[str]:
        listed = git_repository.git_output(self.bare, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads")
        return set(listed.splitlines()) - {"main"}


@pytest.fixture(name="site")
def _site(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> _Site:
    bare = git_repository.init_bare_repository(flow.tmp / "origin.git")
    git_repository.run_git(flow.repo, "remote", "set-url", "origin", str(bare))
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    published = git_repository.commit_all(flow.repo, "公開した変更")
    normalize = git_remote.normalize_remote_url
    monkeypatch.setattr(git_remote, "normalize_remote_url", lambda url: _REPOSITORY if url == str(bare) else normalize(url))
    site = _Site(flow, bare, base, published, monkeypatch)
    site.push(published, "main")
    return site


def test_listing_deletes_nothing_and_named_candidates_are_deleted(site: _Site) -> None:
    unrecorded = site.handoff("20261201-120000-001")
    other = site.handoff("20261201-120000-002")
    site.push(site.base, "fix/settled")
    # 渡した後に直しを足すと、先端はWIの記録と違う。 pyfltr: allow-comment(判断の理由)
    site.record("20261201-120000-003", "adopted", "merge_branch: fix/settled", body=f"先端: {site.published}")
    before = site.remaining()

    code, result, err = site.run()
    assert code == 0 and not err
    assert result == {"candidates": dict.fromkeys((other, unrecorded, "fix/settled"), site.base), "retained": {}}
    assert site.remaining() == before

    code, result, err = site.run("--delete", f"{unrecorded}={site.base}", f"fix/settled={site.base}")
    assert code == 0 and result["candidates"] == {other: site.base}, err
    assert site.remaining() == {other}


def test_shared_and_unknown_branches_are_never_deleted(site: _Site) -> None:
    protected = ["develop", "release/next", "line", "default", "topic"]
    site.push(site.base, *protected)
    git_repository.run_git(site.bare, "symbolic-ref", "HEAD", "refs/heads/default")
    for number, branch in enumerate(protected[:-1]):
        site.record(f"20261201-120000-{number:03}", "adopted", f"merge_branch: {branch}")
    site.record("20261201-130000-000", "inbox", "target_branch: line")

    code, result, err = site.run("--delete", *(f"{branch}={site.base}" for branch in (*protected, "main")))
    assert code == 1 and "次の操作: " in err
    assert all(f"- {branch}: 共有ブランチか" in err for branch in (*protected[:-1], "main"))
    assert result["candidates"] == {} and result["retained"].keys() == {"topic"}
    assert "用途の確認が必要" in result["retained"]["topic"]
    assert site.remaining() == set(protected)


def test_keep_is_shared_until_the_remote_head_changes(site: _Site) -> None:
    site.push(site.base, "topic/a", "topic/b")
    other = site.flow.tmp / "other-notes"
    git_repository.run_git(site.flow.tmp, "clone", "--quiet", str(site.flow.tmp / "notes-remote.git"), str(other))

    with site.monkeypatch.context() as patch:
        patch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(other))
        assert site.run()[1]["retained"].keys() == {"topic/a", "topic/b"}
    code, _, err = site.run("--keep", f"topic/a={site.base}", f"topic/b={site.published}")
    assert code == 1 and "topic/b" in err
    assert site.run()[1]["retained"].keys() == {"topic/a", "topic/b"}
    code, result, err = site.run("--keep", f"topic/a={site.base}")
    assert code == 0 and result["retained"].keys() == {"topic/b"}, err

    site.monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(other))
    for _ in range(2):
        code, result, err = site.run()
        assert code == 0 and not result["candidates"] and result["retained"].keys() == {"topic/b"}, err
    site.push(site.published, "topic/a")
    code, result, err = site.run()
    assert code == 0 and site.published in result["retained"]["topic/a"], err
    assert site.run("--keep", f"topic/a={site.published}")[0] == 0

    site.monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(site.flow.notes))
    assert site.run()[1]["retained"].keys() == {"topic/b"}
    site.record("20261201-120000-001", "adopted", "merge_branch: topic/a")
    assert site.run("--delete", f"topic/a={site.published}")[0] == 1
    assert site.remaining() == {"topic/a", "topic/b"}


def test_replaced_and_advanced_branches_are_visible_but_protected(site: _Site) -> None:
    advanced = site.handoff("20261201-120000-002")
    site.push(site.published, advanced, "fix/hunt-old", "fix/hunt-new")
    site.record("20261201-120000-001", "adopted", "merge_branch: fix/hunt-new", body="前のブランチ: fix/hunt-old")
    check = {advanced, "fix/hunt-old"}
    code, result, err = site.run("--delete", *(f"{name}={site.published}" for name in check))
    assert code == 1 and result["candidates"] == {"fix/hunt-new": site.published}, err
    assert result["retained"].keys() == check
    assert all(site.published in reason for reason in result["retained"].values())
    assert site.remaining() == check | {"fix/hunt-new"}


def test_unmerged_and_used_branches_are_retained(site: _Site) -> None:
    wi = "20261201-120000-{:03}".format
    expected: dict[str, str] = {}
    expected[site.handoff(wi(1), site.commit(site.published))] = "未取り込み"
    # 先端のコミットが手元にない。 pyfltr: allow-comment(判断の理由)
    clone = site.flow.tmp / "clone"
    git_repository.run_git(site.flow.tmp, "clone", "--quiet", str(site.bare), str(clone))
    foreign = git_repository.commit_all(clone, "ほかの場所の変更")
    git_repository.run_git(clone, "push", "--quiet", "origin", f"{foreign}:refs/heads/handoff/lane-{wi(2)}-{foreign}")
    expected[f"handoff/lane-{wi(2)}-{foreign}"] = "未取り込み"
    expected[site.handoff(wi(3))] = "終えていないWI"
    site.record(wi(3), "processing")
    expected[pointed := site.handoff(wi(4))] = "終えていないWI"
    site.record(wi(14), "hold", f"merge_branch: {pointed}")
    expected[returned := site.handoff(wi(5))] = "終えていないWI"
    site.record(wi(15), "inbox", body=f"続きのブランチは{returned}を使う")
    expected[site.handoff(wi(6))] = "引き渡しの途中"
    record = assignments.lanes_root() / "scope" / f"lane-{wi(6)}.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"handoff_pending": {"head": site.base}}), encoding="utf-8")
    expected[checked := site.handoff(wi(7))] = "手元の作業ツリー"
    git_repository.run_git(site.flow.repo, "worktree", "add", "--quiet", "-b", checked, str(site.flow.tmp / "work"), site.base)
    expected[tracked := site.handoff(wi(8))] = "手元の作業ツリー"
    for key, value in {"remote": "origin", "merge": f"refs/heads/{tracked}"}.items():
        git_repository.run_git(site.flow.repo, "config", f"branch.fix.{key}", value)
    git_repository.run_git(site.flow.repo, "branch", "fix", site.base)

    code, result, err = site.run("--delete", *(f"{branch}={branch[-40:]}" for branch in expected))

    assert code == 1 and not result["candidates"], err
    reasons = result["retained"]
    assert reasons.keys() == expected.keys() == site.remaining()
    assert all(reason in reasons[branch] and f"- {branch}: " in err for branch, reason in expected.items()), reasons


def test_wi_reopened_on_another_host_is_seen(site: _Site) -> None:
    branch = site.handoff("20261201-120000-001")
    site.record("20261201-120000-001", "adopted")
    other = site.flow.tmp / "other-notes"
    git_repository.run_git(site.flow.tmp, "clone", "--quiet", str(site.flow.tmp / "notes-remote.git"), str(other))
    path = other / "2026" / "12" / "20261201-120000-001.md"
    path.write_text(path.read_text(encoding="utf-8").replace("adopted", "processing"), encoding="utf-8")
    git_repository.commit_all(other, "chore: 着手し直す")
    git_repository.run_git(other, "push", "--quiet", "origin", "HEAD:main")
    code, result, err = site.run()
    assert code == 0 and result["retained"].keys() == {branch}, err


def test_branch_moved_before_or_during_deletion_is_kept(site: _Site) -> None:
    branch = site.handoff("20261201-120000-001")
    kept = site.handoff("20261201-120000-002")
    code, _, err = site.run("--delete", f"{branch}={site.published}")
    assert code == 1 and "先端が指定と違う" in err and site.remaining() == {branch, kept}

    git = lane_records.git

    def move(tree: pathlib.Path, *argv: str) -> str:
        if argv[0] == "push" and argv[-1].endswith(branch):
            git_repository.run_git(site.bare, "update-ref", f"refs/heads/{branch}", site.published)
        return git(tree, *argv)

    site.monkeypatch.setattr(lane_records, "git", move)
    code, _, err = site.run("--delete", f"{branch}={site.base}", "--delete", f"{kept}={site.base}")
    assert code == 1 and f"- {branch}: 削除の成功を確かめられない" in err
    assert site.remaining() == {branch}


def test_deletion_that_lost_its_response_succeeds_again(site: _Site) -> None:
    branch = site.handoff("20261201-120000-001")
    run = git_command.run

    def lose(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        result = run(args, *rest, **kwargs)
        if args[0] == "push" and args[-1] == f":refs/heads/{branch}":
            raise OSError("応答がない")
        return result

    site.monkeypatch.setattr(git_command, "run", lose)
    code, _, err = site.run("--delete", f"{branch}={site.base}")
    assert code == 1 and "確かめられない" in err and not site.remaining()
    code, _, err = site.run("--delete", f"{branch}={site.base}")
    assert code == 0, err


def test_failed_observation_deletes_nothing(site: _Site) -> None:
    branch = site.handoff("20261201-120000-001")
    delete = ("--delete", f"{branch}={site.base}")
    code, result, err = site.run(*delete, repository="github.com/other/repo")
    assert code == 1 and not result and "同じ公開先ではない" in err
    site.monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(site.flow.tmp / "missing"))
    code, result, err = site.run(*delete)
    assert code == 1 and not result and "WIの保存先がない" in err
    assert site.remaining() == {branch}
    with pytest.raises(SystemExit):
        site.run("--delete", f"{branch}={site.base[:10]}")


def test_listing_keeps_fetch_head(site: _Site) -> None:
    fetched = site.flow.repo / ".git" / "FETCH_HEAD"
    fetched.write_text("ほかの担当が取得した結果\n", encoding="utf-8")
    assert site.run()[0] == 0
    assert fetched.read_text(encoding="utf-8") == "ほかの担当が取得した結果\n"


def test_keep_rejects_a_local_only_record(site: _Site) -> None:
    site.push(site.base, "topic")
    relative, content = lane_published_branches._decision(_REPOSITORY, "main", "topic", site.base)
    path = site.flow.notes / relative
    path.parent.mkdir()
    path.write_text(json.dumps(content), encoding="utf-8")
    code, _, err = site.run("--keep", f"topic={site.base}")
    assert code == 1 and "未保存" in err
    assert path.read_text(encoding="utf-8") == json.dumps(content)


def test_keep_preserves_a_newer_decision_after_listing(site: _Site) -> None:
    site.push(site.base, "topic")
    git = lane_records.git

    def advance(tree: pathlib.Path, *argv: str) -> str:
        result = git(tree, *argv)
        if argv[:2] == ("ls-remote", "--symref"):
            site.push(site.published, "topic")
            relative, content = lane_published_branches._decision(_REPOSITORY, "main", "topic", site.published)
            path = site.flow.notes / relative
            path.parent.mkdir()
            path.write_text(json.dumps(content), encoding="utf-8")
            git_repository.commit_all(site.flow.notes, "別の担当が新しい先端を記録")
            git_repository.run_git(site.flow.notes, "push", "--quiet")
        return result

    with site.monkeypatch.context() as patch:
        patch.setattr(lane_records, "git", advance)
        code, _, err = site.run("--keep", f"topic={site.base}")
        assert code == 1 and "先端" in err
    assert site.run()[:2] == (0, {"retained": {}, "candidates": {}})


def test_keep_reports_a_decision_displaced_during_push(site: _Site) -> None:
    site.push(site.published, "topic")
    other = site.flow.tmp / "other-notes"
    git_repository.run_git(site.flow.tmp, "clone", "--quiet", str(site.flow.tmp / "notes-remote.git"), str(other))
    relative, content = lane_published_branches._decision(_REPOSITORY, "main", "topic", site.base)
    path = other / relative
    path.parent.mkdir()
    path.write_text(json.dumps(content), encoding="utf-8")
    git_repository.commit_all(other, "先に確認した旧先端を保存")
    save = lane_published_branches.interrupted_save.save

    def overtake(*args: Any) -> None:
        save(*args)
        git_repository.run_git(other, "push", "--quiet", "origin", "HEAD:main")

    with site.monkeypatch.context() as patch:
        patch.setattr(lane_published_branches.interrupted_save, "save", overtake)
        code, _, err = site.run("--keep", f"topic={site.published}")
        assert code == 1 and "共有先で成立していない" in err
    assert site.run("--keep", f"topic={site.published}")[0] == 0
    site.monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(other))
    assert site.run()[:2] == (0, {"retained": {}, "candidates": {}})


def test_keep_accepts_merged_and_unmerged_heads_together(site: _Site) -> None:
    site.push(site.base, "merged")
    head = site.commit(site.published)
    site.push(head, "ci/check", "fix/second")
    decisions = [f"merged={site.base}", f"ci/check={head}", f"fix/second={head}"]
    assert site.run("--keep", *decisions[:2], f"fix/second={site.base}")[0] == 1
    assert len(site.run()[1]["retained"]) == 3
    code, result, err = site.run("--keep", *decisions)
    assert code == 0 and result == {"retained": {}, "candidates": {}}, err
    other = site.flow.tmp / "other-notes"
    git_repository.run_git(site.flow.tmp, "clone", "--quiet", str(site.flow.tmp / "notes-remote.git"), str(other))
    site.monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(other))
    for _ in range(2):
        assert site.run()[:2] == (0, result)
    assert site.run("--delete", *decisions)[0] == 1
    advanced = site.commit(head)
    site.push(advanced, "ci/check")
    code, result, err = site.run()
    assert code == 0 and result["retained"].keys() == {"ci/check"}, err
    assert advanced in result["retained"]["ci/check"] and not result["candidates"]
    assert site.remaining() == {"merged", "ci/check", "fix/second"}
