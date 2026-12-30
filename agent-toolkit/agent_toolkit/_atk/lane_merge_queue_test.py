import builtins
import datetime
import json
import os
import pathlib
import re
import sys
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit._atk import config_repositories, lane_merge_queue, lane_records, place
from agent_toolkit._atk.help_text import HELP
from agent_toolkit._atk.wi import branches, entries, frontmatter, partial_record, readiness, rework, sync, user_comment
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import _add_awi, _edit_elsewhere, _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow

pytestmark = [pytest.mark.cpu_limit(4.0, reason="実Gitでブランチの受け渡し・候補の作成・プッシュ・WIの採用までを試す。")]

_CHECK = """import os, pathlib, sys
tree = pathlib.Path(__file__).parent
print("検証した", sys.argv[1])
print("実行枠を待っている" * 1000, file=sys.stderr)
if "PYTHONPATH" in os.environ:
    sys.exit("候補でなく配布版のコードを読む環境が渡った")
if os.environ.get("AGENT_TOOLKIT_SLOT_PRIORITY") != "1":
    sys.exit("候補の検証が、レーンの検証の後ろに並ぶ")
sys.exit(int((tree / "code").read_text()) if (tree / "code").exists() else 0)
"""


class _Queue:
    def __init__(self, flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
        self.flow = flow
        self.repo = flow.repo
        self.origin = git_repository.init_bare_repository(flow.tmp / "queue-origin.git")
        git = lane_records.git
        monkeypatch.setattr(lane_records, "git", lambda tree, *argv: git(tree, *self.local(argv)))
        config = f'[tool.agent-toolkit.merge-queue]\nverification = ["{sys.executable}", "check.py"]\nguide = "guide.md"\n'
        (self.repo / "pyproject.toml").write_text(config, encoding="utf-8")
        (self.repo / "check.py").write_text(_CHECK, encoding="utf-8")
        (self.repo / "shared").write_text("元\n", encoding="utf-8")
        self.base = git_repository.commit_all(self.repo, "chore: マージキューの設定")
        self.git("push", "--quiet", "origin", "HEAD:refs/heads/main")
        # 担当の会話は、配布版のコードを指す値を引き継いでいる。 pyfltr: allow-comment(判断の理由)
        monkeypatch.setenv("PYTHONPATH", str(pathlib.Path(lane_merge_queue.__file__).parents[2]))

    def local(self, argv: tuple[str, ...]) -> list[str]:
        return [str(self.origin) if value == "origin" else value for value in argv]

    def git(self, *argv: str) -> str:
        return git_repository.git_output(self.repo, *self.local(argv))

    def add(self, title: str, files: dict[str, str], *, priority: str | None = None, extra: str = "") -> tuple[str, str, str]:
        wi = _add_awi(self.flow, title)
        self.git("checkout", "--quiet", "--detach", self.base)
        for name, text in files.items():
            (self.repo / name).write_text(text, encoding="utf-8")
        head = git_repository.commit_all(self.repo, f"feat: {title}\n\nWI: {wi}")
        branch = f"handoff/{title}"
        self.git("push", "--quiet", "origin", f"{head}:refs/heads/{branch}")

        def handed(data: dict[str, Any], body: str) -> str:
            data["merge_branch"] = branch
            if priority:
                data["priority"] = priority
            return f"{body}\n## 実装と検証の結果\n\n先端: {head}\n{extra}\n"

        git_repository.run_git(self.flow.notes, "push", "--quiet", "origin", "HEAD:main")
        _edit_elsewhere(self.flow, wi, handed)
        return wi, branch, head

    def listed(self) -> dict[str, Any]:
        return json.loads(self.flow.ok("lane", "queue", "--worktree", str(self.repo), "--target-branch", "main"))

    def merge(self, *heads: str) -> str:
        self.git("checkout", "--quiet", "--detach", self.base)
        for head in heads:
            self.git("merge", "--quiet", "--no-ff", "--no-edit", head)
        return self.git("rev-parse", "HEAD")

    def land(self, *branches: str, base: str | None = None, tree: pathlib.Path | None = None) -> tuple[int, str, str]:
        chosen = [value for branch in branches for value in ("--branch", branch)]
        argv = ["lane", "land", "--worktree", str(tree or self.repo), "--target-branch", "main"]
        argv += ["--base", base or self.base]
        return self.flow.atk(*argv, *chosen)

    def tip(self) -> str:
        return git_repository.git_output(self.origin, "rev-parse", "refs/heads/main")

    def wi(self, name: str) -> tuple[dict[str, Any], str]:
        return frontmatter.parse_frontmatter(entries.entry_path(self.flow.notes, name).read_text(encoding="utf-8")) or ({}, "")


@pytest.fixture(name="queue")
def _queue(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> _Queue:
    return _Queue(flow, monkeypatch)


def test_remote_url_uses_registered_default_branch(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, branch, _ = queue.add("other", {"a": "1"})

    def change(data: dict[str, Any], body: str) -> str:
        data["target_repo"] = "https://GitHub.com/Test/Repo.git"
        return body

    _edit_elsewhere(queue.flow, wi, change)
    settings = config_repositories.BranchSettings(("main", "stable"), "stable", {})
    monkeypatch.setattr(branches, "registry", lambda: {"github.com/test/repo": settings})
    assert lane_merge_queue.waiting_branches("github.com/test/repo", "stable") == [branch]
    assert not lane_merge_queue.waiting_branches("github.com/test/repo", "main")
    assert not queue.listed()["entries"]


def test_queue_orders_reverts_then_high_then_oldest(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    old = queue.add("old", {"a": "1"})
    high = queue.add("high", {"b": "1"}, priority="high")
    line = re.search("`(取り消すcommit: .*?)`", HELP["atk lane queue"]["description"])
    assert line is not None
    revert = queue.add("revert", {"c": "1"}, extra=line[1].replace("<完全OID>", queue.base))
    fetched = pathlib.Path(queue.git("rev-parse", "--absolute-git-dir")) / "FETCH_HEAD"
    fetched.write_text("ほかの担当が取得した結果\n", encoding="utf-8")
    remote_queries: list[tuple[str, ...]] = []
    reads: list[str] = []
    git = lane_records.git

    def record(tree: pathlib.Path, *args: str) -> str:
        if args[0] == "ls-remote":
            remote_queries.append(args)
        return git(tree, *args)

    with monkeypatch.context() as patch:
        patch.setattr(lane_records, "git", record)
        patch.setattr(pathlib.Path, "read_text", _recording(pathlib.Path.read_text, reads))
        listed = queue.listed()
    assert len(remote_queries) == 1
    assert reads.count(revert[0]) == 1
    assert fetched.read_text(encoding="utf-8") == "ほかの担当が取得した結果\n", (
        "共用の作業ツリーで読んでも、ほかの担当の取得を変えない"
    )
    assert [item["branch"] for item in listed["entries"]] == [revert[1], high[1], old[1]]
    assert [item["revert"] for item in listed["entries"]] == [True, False, False]
    assert listed["base"] == queue.base and not listed["unfit"] and not listed["waiting"]


def test_queue_detects_handoff_update_during_base_fetch(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    _, branch, _ = queue.add("changed", {"a": "1"})
    (queue.repo / "a").write_text("2", encoding="utf-8")
    updated = git_repository.commit_all(queue.repo, "fix: 更新")
    git = lane_records.git

    def update(tree: pathlib.Path, *args: str) -> str:
        result = git(tree, *args)
        if args[0] == "fetch" and args[-1] == "refs/heads/main":
            queue.git("push", "--quiet", "origin", f"{updated}:refs/heads/{branch}")
        return result

    monkeypatch.setattr(lane_records, "git", update)
    listed = queue.listed()
    assert not listed["entries"] and listed["unfit"][0]["branch"] == branch


def test_queue_and_settlement_use_a_base_advanced_after_fetch(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, branch, head = queue.add("changed", {"a": "1"})
    queue.git("push", "--quiet", "origin", f"{head}:refs/heads/main")
    writer = queue.flow.tmp / "writer"
    git_repository.run_git(queue.flow.tmp, "clone", "--quiet", str(queue.origin), str(writer))
    git = lane_records.git
    advanced: list[str] = []

    def advance(tree: pathlib.Path, *args: str) -> str:
        result = git(tree, *args)
        if args[0] == "fetch" and args[-1] == "refs/heads/main":
            advanced.append(git_repository.commit_all(writer, "chore: 別ホストから更新"))
            git_repository.run_git(writer, "push", "--quiet", "origin", "main")
        return result

    monkeypatch.setattr(lane_records, "git", advance)
    listed = queue.listed()
    assert listed["base"] == advanced[-1] and listed["entries"][0]["landed"]
    code, out, err = queue.land(branch)
    assert code == 0, err
    assert json.loads(out)["adopted"] == [wi]
    assert len(advanced) >= 3


def test_batch_lands_together_and_adopts_every_wi(queue: _Queue) -> None:
    first, second = queue.add("first", {"a": "1"}), queue.add("second", {"b": "1"})
    candidate = queue.merge(first[2], second[2])
    code, out, err = queue.land(first[1], second[1])
    assert code == 0, err
    assert json.loads(out)["adopted"] == [first[0], second[0]]
    assert queue.tip() == candidate
    assert [queue.wi(item[0])[0]["state"] for item in (first, second)] == ["adopted", "adopted"]
    assert queue.listed()["entries"] == []
    left = git_repository.git_output(queue.origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/handoff")
    assert left == "", "役目を終えた一時ブランチは残さない"


def test_reviewed_branch_on_the_latest_base_lands_without_a_merge(queue: _Queue) -> None:
    _, branch, head = queue.add("only", {"a": "1"})
    queue.git("checkout", "--quiet", "--detach", head)
    assert queue.land(branch)[0] == 0
    assert queue.tip() == head


@pytest.mark.parametrize("code, word", [(1, "不合格"), (75, "まだ終わっていない"), (3, "判定できない")])
def test_candidate_without_a_pass_does_not_land(queue: _Queue, code: int, word: str) -> None:
    wi, branch, head = queue.add("bad", {"code": str(code)})
    queue.merge(head)
    result, _, err = queue.land(branch)
    assert result == 2 and word in err and "検証した" in err
    assert queue.tip() == queue.base and queue.wi(wi)[0]["state"] == "inbox"


def test_unresolved_and_hand_resolved_conflicts_do_not_land(queue: _Queue) -> None:
    first, second = queue.add("first", {"shared": "1\n"}), queue.add("second", {"shared": "2\n"})
    queue.merge(first[2])
    assert git_repository.run_git(queue.repo, "merge", "--no-edit", second[2], check=False).returncode == 1
    code, _, err = queue.land(first[1], second[1])
    reason, _, action = err.partition("次の操作: ")
    assert code == 2 and "競合" in reason and "shared" in reason and second[2] in reason
    assert "git merge --abort" in action and "atk lane unqueue" in action and "--reason-file" in action
    assert "同じ引数で再実行" not in action and queue.tip() == queue.base

    (queue.repo / "shared").write_text("手で直した\n", encoding="utf-8")
    git_repository.commit_all(queue.repo, "merge")
    code, _, err = queue.land(first[1], second[1])
    assert code == 2 and "競合を直した変更は入れず" in err
    assert queue.tip() == queue.base


def test_extra_commit_and_unlisted_branch_do_not_land(queue: _Queue) -> None:
    first, second = queue.add("first", {"a": "1"}), queue.add("second", {"b": "1"})
    queue.merge(first[2], second[2])
    code, _, err = queue.land(first[1])
    assert code == 2 and "渡されたブランチのマージでない" in err
    queue.merge(first[2])
    (queue.repo / "extra").write_text("1", encoding="utf-8")
    git_repository.commit_all(queue.repo, "feat: 担当が足した変更")
    code, _, err = queue.land(first[1])
    assert code == 2 and "渡されたブランチのマージでない" in err
    queue.merge(first[2])
    code, _, err = queue.land(first[1], second[1])
    assert code == 2 and "先端が候補にない" in err
    assert queue.tip() == queue.base


@pytest.mark.parametrize(
    "mistake", ["base", "uncommitted", "extra-commit", "not-git", "other-repository", "other-repository-without-the-base"]
)
def test_wrong_place_is_shown_with_how_to_point_to_the_candidate(queue: _Queue, mistake: str) -> None:
    _, branch, head = queue.add("first", {"a": "1"})
    queue.merge(head)
    candidate, place, origin = queue.flow.tmp / "candidate", queue.repo, queue.origin
    queue.git("worktree", "add", "--quiet", "--detach", str(candidate), "HEAD")
    queue.git("checkout", "--quiet", "--detach", queue.base)
    if mistake in {"uncommitted", "extra-commit"}:
        (queue.repo / "extra").write_text("1", encoding="utf-8")
    if mistake == "extra-commit":
        git_repository.commit_all(queue.repo, "feat: 別の作業")
    if mistake == "not-git":
        place = queue.flow.tmp / "plain"
        place.mkdir()
    if mistake.startswith("other-repository"):
        url = "https://github.com/test/other.git"
        place = git_repository.init_repository(queue.flow.tmp / "other", origin=url, commit_message="init")
    if mistake == "other-repository-without-the-base":
        queue.origin = git_repository.init_bare_repository(queue.flow.tmp / "other-origin.git")
    code, _, err = queue.land(branch, tree=place)
    queue.origin = origin
    reason, _, action = err.partition("次の操作: ")
    assert code == 2 and str(place) in reason and "候補の作業ツリーを`--worktree`に指定" in action
    assert mistake == "not-git" or git_repository.git_output(place, "rev-parse", "HEAD") in reason
    assert mistake != "uncommitted" or f"git -C {place} status" in action
    assert queue.tip() == queue.base
    assert queue.land(branch, tree=candidate)[0] == 0, "案内のとおり場所を直せば、同じ候補が入る"


def test_failure_unrelated_to_the_place_does_not_blame_it(queue: _Queue) -> None:
    _, branch, head = queue.add("first", {"a": "1"})
    queue.merge(head)
    queue.origin = queue.flow.tmp / "unreachable.git"
    code, _, err = queue.land(branch)
    assert code == 2 and "unreachable.git" in err and "--worktree" not in err


def test_commit_of_another_wi_inside_a_branch_does_not_land(queue: _Queue) -> None:
    lower = queue.add("lower", {"a": "1"})
    base, queue.base = queue.base, lower[2]
    upper = queue.add("upper", {"b": "1"})
    queue.base = base
    queue.merge(upper[2])
    code, _, err = queue.land(upper[1])
    assert code == 2 and lower[0] in err
    assert queue.tip() == base


@pytest.mark.parametrize("record", ["covering", "older", "before-return", "after-return", "removed-during-check"])
def test_only_a_valid_partial_record_lets_the_commit_of_another_wi_land(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    lower = queue.add("lower", {"a": "1"})
    base, queue.base = queue.base, lower[2]
    upper = queue.add("upper", {"b": "1"})
    queue.base = base
    reason = queue.flow.tmp / "reason.md"
    reason.write_text("外す\n", encoding="utf-8")

    def unqueue() -> None:
        argv = ("--worktree", str(queue.repo), "--target-branch", "main", "--branch", lower[1], "--reason-file", str(reason))
        queue.flow.ok("lane", "unqueue", *argv)

    if record == "after-return":
        unqueue()
    draft = queue.flow.tmp / "partial.md"
    draft.write_text(partial_record.body(base if record == "older" else upper[2]), encoding="utf-8")
    queue.flow.ok("wi", "edit", lower[0], "--target-repo=github.com/test/repo", "--append", "--body-file", str(draft))
    if record == "before-return":
        unqueue()
    if record == "removed-during-check":
        verify = lane_merge_queue.verify

        def removed(*args: Any, **options: Any) -> None:
            verify(*args, **options)
            _edit_elsewhere(
                queue.flow, lower[0], lambda _data, body: body.replace("- 統合commit: ", "- 取り消し: "), pull=False
            )

        monkeypatch.setattr(lane_merge_queue, "verify", removed)
    candidate = queue.merge(upper[2])
    code, _, err = queue.land(upper[1])
    if record in {"covering", "after-return"}:
        assert code == 0, err
        assert queue.tip() == candidate
        assert queue.wi(upper[0])[0]["state"] == "adopted" and queue.wi(lower[0])[0]["state"] == "inbox"
    else:
        assert code == 2 and lower[0] in err
        assert queue.tip() == base


def test_moved_base_needs_a_new_candidate(queue: _Queue) -> None:
    first, second = queue.add("first", {"a": "1"}), queue.add("second", {"b": "1"})
    queue.merge(first[2])
    assert queue.land(first[1])[0] == 0
    moved = queue.tip()
    queue.merge(second[2])
    code, _, err = queue.land(second[1])
    assert code == 2 and "候補を作り直し" in err and queue.tip() == moved
    queue.base = moved
    queue.merge(second[2])
    assert queue.land(second[1])[0] == 0


_CARRY = """import subprocess, sys
base, candidate = sys.argv[1:]
subprocess.run(["git", "fetch", "--quiet", {origin!r}, "main"], check=True)
def git(*argv):
    return subprocess.run(["git", *argv], check=True, capture_output=True, text=True).stdout.strip()
tip = git("rev-parse", "FETCH_HEAD")
changed = git("diff", "--name-only", base, tip).split()
if "wait" in changed:
    sys.exit(75)
if set(changed) - {{"version"}}:
    sys.exit(4)
print("統合先:", tip)
"""


@pytest.mark.parametrize("during", [False, True], ids=["before", "during"])
@pytest.mark.parametrize("changed, lands", [("version", True), ("shared", False), ("wait", False), ("conflict", False)])
def test_verified_candidate_lands_on_a_base_moved_only_by_versions(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, changed: str, *, lands: bool, during: bool
) -> None:
    (queue.repo / "carry.py").write_text(_CARRY.format(origin=str(queue.origin)), encoding="utf-8")
    config = queue.repo / "pyproject.toml"
    config.write_text(f'{config.read_text(encoding="utf-8")}carry = ["{sys.executable}", "carry.py"]\n', encoding="utf-8")
    queue.base = git_repository.commit_all(queue.repo, "chore: 引き継ぎの設定")
    queue.git("push", "--quiet", "origin", f"{queue.base}:refs/heads/main")
    wi, branch, head = queue.add("first", {"version" if changed == "conflict" else "a": "1"})
    name = "version" if changed == "conflict" else changed
    queue.git("checkout", "--quiet", "--detach", queue.base)
    (queue.repo / name).write_text("1.1.0\n", encoding="utf-8")
    moved = git_repository.commit_all(queue.repo, "chore: リリース")
    candidate = queue.merge(head)

    def move() -> None:
        queue.git("push", "--quiet", "origin", f"{moved}:refs/heads/main")

    if during:
        verify = lane_merge_queue.verify
        monkeypatch.setattr(lane_merge_queue, "verify", lambda *args, **options: (verify(*args, **options), move())[1])
    else:
        move()
    code, _, err = queue.land(branch)
    tip = queue.tip()
    assert (code == 0) is lands, err
    assert queue.wi(wi)[0]["state"] == ("adopted" if lands else "inbox")
    if lands:
        assert queue.git("show", "-s", "--format=%P", tip).split() == [moved, candidate]
        assert queue.git("diff", "--name-only", candidate, tip) == "version"
    else:
        assert tip == moved
        assert ("続きを待つ" if changed == "wait" else "候補を作り直し") in err


@pytest.mark.parametrize("change", ["branch", "comment", "hold", "record"])
def test_changed_entry_is_not_landed(queue: _Queue, change: str) -> None:
    wi, branch, head = queue.add("first", {"a": "1"})
    queue.merge(head)
    if change == "branch":
        other = queue.add("other", {"z": "1"})
        queue.git("push", "--quiet", "--force", "origin", f"{other[2]}:refs/heads/{branch}")
        queue.merge(head)

    def edit(data: dict[str, Any], body: str) -> str:
        if change == "hold":
            data["state"] = "hold"
        if change == "record":
            return body.replace(f"先端: {head}", "先端は不明")
        return f"{body}\n## ユーザーコメント\n\nやめて\n" if change == "comment" else body

    if change != "branch":
        _edit_elsewhere(queue.flow, wi, edit)
        queue.flow.ok("wi", "pull")
    listed = queue.listed()
    place = "waiting" if change == "hold" else "unfit"
    assert [item["branch"] for item in listed[place]] == [branch]
    code, _, err = queue.land(branch)
    assert code == 2 and "マージキューにないブランチは取り込まない" in err and "--worktree" not in err
    assert queue.tip() == queue.base


@pytest.mark.parametrize("change", ["comment", "wait"])
def test_change_during_verification_stops_the_push(queue: _Queue, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    wi, branch, head = queue.add("first", {"a": "1"})
    queue.merge(head)
    verify = lane_merge_queue.verify

    def changed(*args: Any, **options: Any) -> None:
        verify(*args, **options)
        if change == "wait":
            wait = ("--cooldown-until", "2099-01-01T00:00:00+09:00", "--cooldown-reason", "返事を待つ")
            queue.flow.ok("wi", "edit", wi, "--target-repo=github.com/test/repo", *wait)
            return
        _edit_elsewhere(queue.flow, wi, lambda _data, body: f"{body}\n## ユーザーコメント\n\nやめて\n", pull=False)

    monkeypatch.setattr(lane_merge_queue, "verify", changed)
    assert queue.land(branch)[0] == 2
    assert queue.tip() == queue.base


def test_refused_push_is_retried_with_the_same_candidate(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    _, branch, head = queue.add("first", {"a": "1"})
    candidate = queue.merge(head)
    with monkeypatch.context() as patch:
        # 判定の後に統合先が動いたのと同じく、期待値を外す。 pyfltr: allow-comment(判断の理由)
        patch.setattr(lane_merge_queue, "_carried_tip", lambda *_args: head)
        patch.setattr(lane_merge_queue, "_joined", lambda *_args: candidate)
        code, _, err = queue.land(branch)
    assert code == 2 and "候補は作り直さず、同じ引数で1回再実行する" in err
    assert queue.tip() == queue.base
    assert queue.land(branch)[0] == 0


@pytest.mark.parametrize("branch", ["main", "stable", "release/test"])
def test_landed_shared_branch_is_neither_adopted_nor_deleted(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, branch: str
) -> None:
    wi, _, head = queue.add("protected", {"a": "1"})
    queue.git("push", "origin", f"{head}:refs/heads/main")
    if branch != "main":
        queue.git("push", "origin", f"{head}:refs/heads/{branch}")

    def change(data: dict[str, Any], body: str) -> str:
        data["merge_branch"] = branch
        return body

    _edit_elsewhere(queue.flow, wi, change)
    settings = config_repositories.BranchSettings(("main", "stable"), "main", {})
    monkeypatch.setattr(branches, "registry", lambda: {"github.com/test/repo": settings})
    deleted = []
    monkeypatch.setattr(lane_merge_queue, "_delete_branch", lambda _tree, item: deleted.append(item["branch"]))
    code, _, _ = queue.land(branch)
    assert deleted == []
    assert code == 2 and queue.wi(wi)[0]["state"] == "inbox"
    listed = queue.listed()
    assert not listed["entries"] and "共有ブランチ" in listed["unfit"][0]["reason"]


def test_stopped_after_push_resumes_with_adoption_only(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = queue.add("first", {"a": "1"}), queue.add("second", {"b": "1"})
    candidate = queue.merge(first[2], second[2])

    def stopped(*_args: Any) -> dict[str, Any]:
        raise OSError("private-notesへ書けない")

    with monkeypatch.context() as patch:
        patch.setattr(lane_merge_queue, "_settle", stopped)
        assert queue.land(first[1], second[1])[0] == 2
    assert queue.tip() == candidate
    assert [item["landed"] for item in queue.listed()["entries"]] == [True, True]
    # 続きは別の作業ツリーの担当でもよく、統合先が先へ進んでいてもよい。 pyfltr: allow-comment(判断の理由)
    queue.git("checkout", "--quiet", "--detach", queue.base)
    code, out, err = queue.land(first[1], second[1])
    assert code == 0, err
    assert json.loads(out)["pushed"] is False and queue.tip() == candidate
    assert [queue.wi(item[0])[0]["state"] for item in (first, second)] == ["adopted", "adopted"]
    assert not queue.git("ls-remote", "--refs", "origin", "refs/heads/handoff/*")


def test_reopened_change_is_not_adopted_again(queue: _Queue) -> None:
    wi, branch, head = queue.add("first", {"a": "1"})
    queue.merge(head)
    assert queue.land(branch)[0] == 0
    queue.flow.ok("wi", "return-to-inbox", "--state", "adopted", wi, "--target-repo", str(queue.repo))
    assert queue.wi(wi)[0]["state"] == "inbox"
    listed = queue.listed()
    assert listed["entries"] == [] and listed["unfit"] == []


def test_failed_return_changes_no_entry(queue: _Queue) -> None:
    first, branch, _ = queue.add("first", {"a": "1"})
    second = _add_awi(queue.flow, "second")
    before = queue.wi(first)
    with sync.local_save(False), pytest.raises(ActionableError, match=second):
        lane_merge_queue._edit([first, second], "test: 戻す", lambda data, body: (data, body), branch=branch)
    assert queue.wi(first) == before


def test_returned_entries_name_the_whole_branch(queue: _Queue) -> None:
    first, branch, head = queue.add("first", {"a": "1"})
    second = _add_awi(queue.flow, "second")

    def handed(data: dict[str, Any], body: str) -> str:
        data["merge_branch"] = branch
        return f"{body}\n先端: {head}\n"

    git_repository.run_git(queue.flow.notes, "push", "--quiet", "origin", "HEAD:main")
    _edit_elsewhere(queue.flow, second, handed)
    returned = lane_merge_queue.return_entry(queue.repo, "main", branch=branch, reason="競合した")["returned"]
    assert sorted(returned) == sorted([first, second])
    assert all(first in queue.wi(name)[1] and second in queue.wi(name)[1] for name in (first, second))


def test_returned_branch_leaves_the_queue_with_the_reason(queue: _Queue) -> None:
    wi, branch, head = queue.add("first", {"a": "1"})
    reason = queue.flow.tmp / "reason"
    reason.write_text("test_xが落ちた。ログ: run 1", encoding="utf-8")
    argv = ["lane", "unqueue", "--worktree", str(queue.repo), "--target-branch", "main", "--branch", branch]
    result = json.loads(queue.flow.ok(*argv, "--reason-file", str(reason)))
    assert result == {"returned": [wi], "returns": 1}
    data, body = queue.wi(wi)
    assert data["priority"] == "high" and data["state"] == "inbox" and "merge_branch" not in data
    assert branch in body and "test_xが落ちた" in body
    assert git_repository.git_output(queue.origin, "rev-parse", branch) == head
    assert queue.listed()["entries"] == []


def test_a_returned_branch_is_kept_for_the_place_that_handed_it_off(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, branch, _ = queue.add("first", {"a": "1"})
    _edit_elsewhere(queue.flow, wi, lambda data, body: (data.update(rework=rework.handed_off()), body)[1])
    reason = queue.flow.tmp / "reason"
    reason.write_text("競合した", encoding="utf-8")
    argv = ["lane", "unqueue", "--worktree", str(queue.repo), "--target-branch", "main", "--branch", branch]
    queue.flow.ok(*argv, "--reason-file", str(reason))
    now = datetime.datetime.now(datetime.UTC)

    def ready(at: datetime.datetime) -> tuple[bool, str | None]:
        result = readiness.calculate_readiness(queue.flow.notes, None, now=at)
        return wi in result.ready, result.blocked_reasons.get(wi)

    assert ready(now) == (True, None), "渡した場所はすぐ着手できる"
    with monkeypatch.context() as patch:
        patch.setattr(place, "current", lambda: place.Place("far", "ak", "Linux"))
        assert ready(now) == (False, readiness.REWORK_WAIT)
        assert ready(now + rework.LIMIT + datetime.timedelta(seconds=5)) == (True, None), "渡した場所が止まっていれば引き取れる"
    queue.flow.ok("wi", "start-processing", wi, "--target-repo", str(queue.repo))
    assert "rework" not in queue.wi(wi)[0], "着手すれば役目を終える"


def test_returned_branch_keeps_the_user_comment_readable(queue: _Queue) -> None:
    wi, branch, _ = queue.add("first", {"a": "1"})
    _edit_elsewhere(queue.flow, wi, lambda _data, body: f"{body}\n## ユーザーコメント\n\nこの色はやめて青にして\n")
    queue.flow.ok("wi", "pull")
    text = entries.entry_path(queue.flow.notes, wi).read_text(encoding="utf-8")
    comment = user_comment.extract_user_comment(text)
    assert comment and "青にして" in comment
    reason = queue.flow.tmp / "reason"
    argv = ["lane", "unqueue", "--worktree", str(queue.repo), "--target-branch", "main", "--branch", branch]
    before = queue.wi(wi)
    with pytest.raises(ActionableError, match="閉じていない"):
        lane_merge_queue.return_entry(queue.repo, "main", branch=branch, reason="```text\n失敗のログ")
    assert queue.wi(wi) == before
    reason.write_text("ユーザーコメントがある\n\n```text\n失敗のログ\n```", encoding="utf-8")
    queue.flow.ok(*argv, "--reason-file", str(reason))
    text = entries.entry_path(queue.flow.notes, wi).read_text(encoding="utf-8")
    assert user_comment.extract_user_comment(text) == comment
    assert text.index("## 列から戻した変更") < text.index("## ユーザーコメント")


def test_overlapped_wi_takes_only_its_branch_off_the_queue(queue: _Queue) -> None:
    overlapped, other = queue.add("overlapped", {"a": "1"}), queue.add("other", {"b": "1"})
    copy = queue.flow.notes / "attachments" / overlapped[0].removesuffix(".md") / "conflict-0123456789ab.md"
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text("別の場所のバージョン", encoding="utf-8")
    listed = queue.listed()
    assert [item["branch"] for item in listed["entries"]] == [other[1]]
    (unfit,) = listed["unfit"]
    assert unfit["branch"] == overlapped[1] and copy.name in unfit["reason"] and "atk wi detach" in unfit["reason"]


def _dependent_pair(queue: _Queue) -> tuple[str, str, str, str]:
    lower = queue.add("lower", {"a": "1"})
    base, queue.base = queue.base, lower[2]
    upper, branch, head = queue.add("upper", {"b": "1"})
    queue.base = base

    def joined(data: dict[str, Any], body: str) -> str:
        data["merge_branch"] = branch
        return body.replace(lower[2], head)

    _edit_elsewhere(queue.flow, lower[0], joined)
    _depend(queue, upper, lower[0])
    return lower[0], upper, branch, head


def _depend(queue: _Queue, name: str, *on: str) -> None:
    _edit_elsewhere(queue.flow, name, lambda data, body: data.update(depends_on=list(on)) or body)


def test_dependency_inside_one_branch_lands_together(queue: _Queue) -> None:
    lower, upper, branch, head = _dependent_pair(queue)
    assert lane_merge_queue.waiting_branches("github.com/test/repo", "main") == [branch]
    queue.merge(head)
    code, out, err = queue.land(branch)
    assert code == 0, err
    assert json.loads(out)["adopted"] == [lower, upper]


@pytest.mark.parametrize("wait", ["other-branch", "not-handed", "cooldown", "cycle"])
def test_other_waits_still_hold_a_branch_with_an_inside_dependency(queue: _Queue, wait: str) -> None:
    lower, upper, branch, _ = _dependent_pair(queue)
    ready = []
    if wait == "other-branch":
        other, other_branch, _ = queue.add("other", {"c": "1"})
        _depend(queue, upper, lower, other)
        ready = [other_branch]
    elif wait == "not-handed":
        _depend(queue, lower, _add_awi(queue.flow, "other"))
        git_repository.run_git(queue.flow.notes, "push", "--quiet", "origin", "HEAD:main")
    elif wait == "cooldown":
        _edit_elsewhere(queue.flow, lower, lambda data, body: data.update(cooldown_until="2099-01-01T00:00:00+09:00") or body)
    else:
        _depend(queue, lower, upper)
    assert lane_merge_queue.unfinished_branches("github.com/test/repo", "main") == sorted([branch, *ready])
    listed = queue.listed()
    assert [item["branch"] for item in listed["waiting"]] == [branch]
    assert [item["branch"] for item in listed["entries"]] == ready
    assert lane_merge_queue.waiting_branches("github.com/test/repo", "main") == ready


def test_watching_an_unchanged_queue_reads_no_wi(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    unrelated = _add_awi(queue.flow, "unrelated")
    _, branch, _ = queue.add("first", {"a": "1"})
    paths = {path.name: path for path in queue.flow.notes.rglob("*.md")}
    for path in paths.values():
        os.utime(path, (1_700_000_000, 1_700_000_000))
    read: list[str] = []
    monkeypatch.setattr(builtins, "open", _recording(builtins.open, read))
    monkeypatch.setattr(pathlib.Path, "read_text", _recording(pathlib.Path.read_text, read))

    assert lane_merge_queue.waiting_branches("github.com/test/repo", "main") == [branch]
    assert unrelated in read
    read.clear()
    assert lane_merge_queue.waiting_branches("github.com/test/repo", "main") == [branch]
    assert not read

    text = paths[unrelated].read_text(encoding="utf-8")
    paths[unrelated].write_text(text.replace("---\n", "---\nmerge_branch: handoff/late\n", 1), encoding="utf-8")
    assert lane_merge_queue.waiting_branches("github.com/test/repo", "main") == sorted([branch, "handoff/late"])


def _recording(function: Callable[..., Any], read: list[str]) -> Callable[..., Any]:
    def record(path: Any, *args: Any, **kwargs: Any) -> Any:
        if str(path).endswith(".md"):
            read.append(pathlib.Path(path).name)
        return function(path, *args, **kwargs)

    return record


def test_repository_without_the_setting_refuses_to_land(queue: _Queue) -> None:
    (queue.repo / "pyproject.toml").write_text("", encoding="utf-8")
    queue.base = git_repository.commit_all(queue.repo, "chore: 設定なし")
    queue.git("push", "--quiet", "origin", f"{queue.base}:refs/heads/main")
    _, branch, head = queue.add("first", {"a": "1"})
    queue.merge(head)
    code, _, err = queue.land(branch)
    assert code == 2 and "マージキューを使う設定がない" in err


def test_queue_uses_the_repository_merge_target_only_for_listing(queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    args = ("--worktree", str(queue.repo))
    code, _, error = queue.flow.atk("lane", "queue", *args)
    assert code == 2 and "--target-branch" in error
    entry = {"path": str(queue.repo), "process_loop": True}
    monkeypatch.setattr(lane_merge_queue.publication_scope, "repositories", lambda: {"github.com/test/repo": entry})
    queue.git("update-ref", "refs/remotes/origin/main", queue.base)
    queue.git("branch", "--set-upstream-to=origin/main", "main")
    listed = json.loads(queue.flow.ok("lane", "queue", *args))
    assert listed["target_branch"] == "main"
    assert listed == queue.listed()
    code, _, error = queue.flow.atk("lane", "land", *args, "--base", queue.base, "--branch", "handoff/test")
    assert code == 2 and "--target-branch" in error
