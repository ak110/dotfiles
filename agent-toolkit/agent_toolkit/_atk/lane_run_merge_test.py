"""lane-runがマージ用AWIをモデルなしで取り込む流れを、偽の取得元とCIの判定で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import shlex
import sys
import textwrap
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_steps, lane_records, lane_report, lane_run, lane_run_merge
from agent_toolkit._atk.loop import supervisor_lines
from agent_toolkit._common import state_paths
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _adopt,
    _advance_target,
    _create_lane,
    _Flow,
    _generate,
    _integrate,
    _manifest,
    _state,
)
from agent_toolkit._testing.process_flow_support import _flow as _flow

pytestmark = [
    pytest.mark.timeout(120),
    pytest.mark.usefixtures("own_process_tree"),
    pytest.mark.cpu_limit(4.0, reason="WIの投入・レーンの作成・取り込み・統合・採用を実Gitと公開CLIで通す。"),
]

_CHECK = """\
import pathlib
with pathlib.Path({log!r}).open("a") as stream:
    print("verified", file=stream)
raise SystemExit(pathlib.Path("bad").exists())
"""


@dataclasses.dataclass
class _Merge:
    flow: _Flow
    root: pathlib.Path
    wis: list[str]
    record: dict[str, Any]
    texts: dict[str, str]
    heads: dict[str, str]
    failing: set[str]

    @property
    def worktree(self) -> pathlib.Path:
        return pathlib.Path(self.record["worktree"])

    def run(self, *extra: str) -> tuple[int, str]:
        code, out, _err = self.flow.atk("run-script", "lane-run", "--", "--record", self.record["record_path"], *extra)
        return code, out

    def branch(self, wi: str, files: dict[str, str], start: str = "main") -> None:
        """実装した側がpushした一時ブランチを作り、本文へ先端を書く。  pyfltr: allow-comment"""
        source, name = self.root / "source", f"feat/{self.flow.titles[wi]}"
        git_repository.run_git(source, "checkout", "--quiet", "-B", name, start)
        for path, text in files.items():
            (source / path).write_text(text, encoding="utf-8")
        git_repository.run_git(source, "add", "-A")
        git_repository.run_git(source, "commit", "--quiet", "-m", f"feat: {name}\n\nWI: {wi}")
        head = self.heads[wi] = git_repository.git_output(source, "rev-parse", "HEAD")
        body = lane_integration_steps.local_wi_text(wi).replace("---\n", f"---\nmerge_branch: {name}\n", 1)
        self.texts[wi] = (
            f"{body}\n## 実装と検証の結果（2026-12-18T01:00:00+09:00）\n\n- 先端: {head}。実行レビューに合格した。\n"
        )

    def steps(self) -> list[tuple[str, str]]:
        return [(step["step"], step["status"]) for step in self.data()["steps"]]

    def data(self) -> dict[str, Any]:
        (path,) = (state_paths.state_dir() / "lane-runs").glob("*/record.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def verified(self) -> int:
        log = self.root / "verified.txt"
        return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0

    def target(self) -> str:
        return git_repository.git_output(self.flow.repo, "rev-parse", "main")


def _report(out: str) -> lane_report.LaneReport:
    (path,) = supervisor_lines.report_paths(out)
    return lane_report.read_report(pathlib.Path(path))


def _policy(flow: _Flow, root: pathlib.Path, *, required: bool) -> None:
    script = root / "verify.py"
    script.write_text(_CHECK.format(log=str(root / "verified.txt")), encoding="utf-8")
    policy = textwrap.dedent(
        f"""\
        [tool.agent-toolkit.lane-integration]
        verification = {json.dumps([sys.executable, "-c", "pass"])}
        """
    )
    if required:
        policy += f"[tool.agent-toolkit.lane-run]\nverification = {json.dumps([sys.executable, str(script)])}\n"
    (flow.repo / "pyproject.toml").write_text(policy, encoding="utf-8")
    git_repository.commit_all(flow.repo, "検証の定めを足す")


@pytest.fixture(name="merge")
def _merge_fixture(flow: _Flow, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> _Merge:
    """`first`・`second`・`third`の3件を1レーンへ割り当て、それぞれの一時ブランチを用意する。  pyfltr: allow-comment"""
    root = flow.tmp / "fake"
    root.mkdir()
    _policy(flow, root, required=getattr(request, "param", True))
    # モデルを起動すれば失敗する`claude`を置く。  pyfltr: allow-comment
    called = root / "claude-called"
    fake = root / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(called))}\nexit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent), prepend=os.pathsep)
    wis = [_add_awi(flow, title) for title in ("first", "second", "third")]
    selection, _ = _generate(flow, dict.fromkeys(wis, "lane-01"))
    merge = _Merge(flow, root, wis, _create_lane(flow, selection, "lane-01"), {}, {}, set())
    git_repository.run_git(root, "clone", "--quiet", str(flow.repo), str(root / "source"))
    for wi in wis:
        merge.branch(wi, {f"src/{flow.titles[wi]}.py": "1\n"})

    stored = lane_integration_steps.local_wi_text
    monkeypatch.setattr(lane_integration_steps, "local_wi_text", lambda name: merge.texts.get(name) or stored(name))
    git, atk = lane_records.git, lane_run._Run.atk

    def fake_git(repo: pathlib.Path, *argv: str) -> str:
        return git(repo, *(str(root / "source") if argv[0] == "fetch" and value == "origin" else value for value in argv))

    def fake_atk(run: Any, cwd: pathlib.Path, *arguments: str) -> str:
        if arguments[:2] != ("wi", "verify-merge"):
            return atk(run, cwd, *arguments)
        assert arguments[3:] == ("--head", merge.heads[arguments[2]])
        if arguments[2] in merge.failing:
            raise ValueError("失敗: 対象OIDのCIが成功していない")
        return ""

    monkeypatch.setattr(lane_records, "git", fake_git)
    monkeypatch.setattr(lane_run._Run, "atk", fake_atk)
    return merge


def _finish_by_exec(merge: _Merge, *wis: str) -> None:
    """担当が、止まった作業ツリーと同じ所有登録で残りを直して統合する。  pyfltr: allow-comment"""
    worktree = merge.worktree
    for wi in wis:
        git_repository.run_git(worktree, "fetch", "--quiet", str(merge.root / "source"), f"feat/{merge.flow.titles[wi]}")
        git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "-X", "theirs", "FETCH_HEAD")
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "-X", "ours", "main")
    if (worktree / "bad").exists():
        git_repository.run_git(worktree, "rm", "--quiet", "bad")
        git_repository.run_git(worktree, "commit", "--quiet", "-m", f"fix: exec\n\nWI: {wis[0]}")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    rows = [{"name": wi, "commands": [_adopt(merge.flow, wi, head)] if wi in wis else []} for wi in merge.wis]
    merge.flow.ok("wi", "commit")
    code, result, err = _integrate(merge.flow, merge.record, head, _manifest(merge.flow, rows, processed_wis=list(wis)))
    assert code == 0 and result["phase"] == "finalized", err
    assert {_state(merge.flow, wi) for wi in wis} == {"adopted"}


def test_takes_in_all_items_without_a_model(merge: _Merge) -> None:
    _advance_target(merge.flow)
    code, out = merge.run()
    assert code == 0, out
    report = _report(out)
    assert report.phase == "integrated" and report.outcome is not None
    assert report.outcome.adopted == tuple(merge.wis) == report.wis
    assert out.count("報告: ") == 1 and "外した" not in report.summary
    assert merge.steps() == [(step, "done") for step in ("select", "merge", "verify", "integrate")]
    assert all(step["session_id"] is None and step["model"] is None for step in merge.data()["steps"])
    assert not (merge.root / "claude-called").exists()
    assert merge.verified() == 1
    for wi in merge.wis:
        assert (merge.flow.repo / "src" / f"{merge.flow.titles[wi]}.py").is_file()
        shown = merge.flow.ok("wi", "show", wi, "--skip-pull")
        assert _state(merge.flow, wi) == "adopted"
        assert f"取り込んだcommit: {merge.heads[wi]}" in shown and "「実装と検証の結果（" in shown
    code, out = merge.run()
    assert code != 0 and "未起動（統合済み" in out


def test_takes_in_a_single_item(flow: _Flow, merge: _Merge) -> None:
    others = merge.wis[1:]
    for wi in others:
        merge.texts[wi] += "\n## ユーザーコメント\n\n待って\n"
    code, out = merge.run()
    assert code == 0, out
    assert [_state(flow, wi) for wi in merge.wis] == ["adopted", "processing", "processing"]
    _finish_by_exec(merge, *others)


def _shared(merge: _Merge, wi: str) -> None:
    merge.texts[wi] = re.sub("^merge_branch: .*$", "merge_branch: develop", merge.texts[wi], flags=re.MULTILINE)


def _absent(merge: _Merge, wi: str) -> None:
    git_repository.run_git(merge.root / "source", "checkout", "--quiet", "main")
    git_repository.run_git(merge.root / "source", "branch", "--quiet", "-D", f"feat/{merge.flow.titles[wi]}")


def _failed_ci(merge: _Merge, wi: str) -> None:
    merge.failing.add(wi)


def _moved(merge: _Merge, wi: str) -> None:
    text = merge.texts[wi]
    merge.branch(wi, {"src/late.py": "1\n"}, start=f"feat/{merge.flow.titles[wi]}")
    merge.texts[wi] = text


def _commented(merge: _Merge, wi: str) -> None:
    merge.texts[wi] += "\n## ユーザーコメント\n\nまだ直っていない\n"


def _bug(merge: _Merge, wi: str) -> None:
    merge.texts[wi] = merge.texts[wi].replace("---\n", "---\nkind: bug\n", 1) + "\n- 類似見直し: 0件\n"


@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        (_shared, "共有ブランチ: develop"),
        (_absent, "取得できない"),
        (_failed_ci, "verify-mergeが成功しない"),
        (_moved, "先端が本文に書かれていない"),
        (_commented, "ユーザーコメントがある"),
        (_bug, "不具合の記録の行がない: 再発防止"),
    ],
)
def test_unfit_item_is_left_out_and_the_rest_proceeds(merge: _Merge, prepare: Any, reason: str) -> None:
    left = merge.wis[1]
    prepare(merge, left)
    code, out = merge.run()
    assert code == 0, out
    report = _report(out)
    assert report.outcome is not None and report.outcome.adopted == (merge.wis[0], merge.wis[2])
    assert left in report.summary and reason in report.summary
    (excluded,) = merge.data()["merge"]["excluded"]
    assert excluded["wi"] == left and reason in excluded["reason"]
    assert [_state(merge.flow, wi) for wi in merge.wis] == ["adopted", "processing", "adopted"]
    assert not (merge.flow.repo / "src" / "second.py").exists()


def test_bug_with_its_records_is_taken_in(merge: _Merge) -> None:
    _bug(merge, merge.wis[0])
    merge.texts[merge.wis[0]] += "- 再発防止: `設計`: 経路を1つにした\n"
    code, out = merge.run()
    assert code == 0 and not merge.data()["merge"]["excluded"], out


def test_item_containing_a_left_out_commit_is_left_out(merge: _Merge) -> None:
    """外した項目のcommitは、それを含む別の項目からも入らない。逆に、外した項目に含まれる側は進む。  pyfltr: allow-comment"""
    first, second, third = merge.wis
    merge.branch(second, {"src/second.py": "2\n"}, start="feat/first")
    merge.branch(third, {"src/third.py": "3\n"}, start="feat/second")
    _commented(merge, second)
    code, out = merge.run()
    assert code == 0, out
    assert [_state(merge.flow, wi) for wi in merge.wis] == ["adopted", "processing", "processing"]
    assert {item["wi"]: item["reason"] for item in merge.data()["merge"]["excluded"]} == {
        second: "ユーザーコメントがある",
        third: f"外した項目のcommitを含む: {second}",
    }
    assert (merge.flow.repo / "src" / f"{merge.flow.titles[first]}.py").is_file()


def test_all_items_left_out_changes_nothing_and_is_judged_again(merge: _Merge) -> None:
    before = (merge.target(), git_repository.git_output(merge.worktree, "rev-parse", "HEAD"))
    merge.failing.update(merge.wis)
    code, out = merge.run()
    assert code != 0
    report = _report(out)
    assert report.phase == "blocked" and report.blocker is not None
    assert all(wi in report.blocker.detail for wi in merge.wis)
    assert (merge.target(), git_repository.git_output(merge.worktree, "rev-parse", "HEAD")) == before
    assert merge.verified() == 0
    merge.failing.clear()
    code, out = merge.run()
    assert code == 0, out


@pytest.mark.parametrize("merge", [False], ids=["検証なし"], indirect=True)
def test_missing_policy_stops_before_taking_in(merge: _Merge) -> None:
    before = (merge.target(), git_repository.git_output(merge.worktree, "rev-parse", "HEAD"))
    code, out = merge.run()
    assert code != 0
    blocker = _report(out).blocker
    assert blocker is not None and "verificationの定めがない" in blocker.detail
    assert (merge.target(), git_repository.git_output(merge.worktree, "rev-parse", "HEAD")) == before
    _finish_by_exec(merge, *merge.wis)


def test_conflict_keeps_the_merged_part_for_exec(merge: _Merge) -> None:
    second = merge.wis[1]
    merge.branch(second, {"src/first.py": "別の値\n"})
    before = merge.target()
    code, out = merge.run()
    assert code != 0
    blocker = _report(out).blocker
    assert blocker is not None and blocker.kind == "conflict"
    assert second in blocker.detail and "src/first.py" in blocker.detail and "工程: merge。" in blocker.detail
    assert merge.target() == before and merge.verified() == 0
    assert not git_repository.git_output(merge.worktree, "status", "--porcelain")
    assert lane_records.is_ancestor(merge.worktree, merge.heads[merge.wis[0]], "HEAD")
    _finish_by_exec(merge, *merge.wis)


def test_failed_verification_is_blocked_and_not_repaired(merge: _Merge) -> None:
    merge.branch(merge.wis[0], {"bad": "1\n"})
    before = merge.target()
    for _ in range(2):
        code, out = merge.run()
        blocker = _report(out).blocker
        assert code != 0 and blocker is not None and "工程: verify。" in blocker.detail
    assert merge.target() == before
    assert [step for step, _status in merge.steps()] == ["select", "merge", "verify", "verify"]
    assert not (merge.root / "claude-called").exists()
    _finish_by_exec(merge, *merge.wis)


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("point", ["select", "merge", "verify", "before", "after"])
def test_killed_run_continues_without_repeating(merge: _Merge, monkeypatch: pytest.MonkeyPatch, point: str) -> None:
    """一部を外したまま止まっても、終えた工程を繰り返さずに統合と採用を1回で終える。  pyfltr: allow-comment"""
    _commented(merge, merge.wis[1])
    _advance_target(merge.flow)
    merging, atk = lane_run._Run.merge, lane_run._Run.atk

    def stop(*_arguments: Any) -> Any:
        raise _Killed

    def stop_second_merge(run: Any, step: str, revision: str, label: str) -> None:
        if revision == merge.heads[merge.wis[2]]:
            raise _Killed
        merging(run, step, revision, label)

    def stop_integration(run: Any, cwd: pathlib.Path, *arguments: str) -> str:
        if "--run-verification" not in arguments:
            return atk(run, cwd, *arguments)
        if point == "after":
            atk(run, cwd, *arguments)
        raise _Killed

    with monkeypatch.context() as patch:
        if point == "select":
            patch.setattr(lane_run_merge, "select", stop)
        elif point == "merge":
            patch.setattr(lane_run._Run, "merge", stop_second_merge)
        elif point == "verify":
            patch.setattr(lane_run._Run, "run_verification", stop)
        else:
            patch.setattr(lane_run._Run, "atk", stop_integration)
        with pytest.raises(_Killed):
            merge.run()
    code, out = merge.run()
    assert code == 0, out
    stopped = {"before": "integrate", "after": "integrate"}.get(point, point)
    order = ("select", "merge", "verify", "integrate")
    index = order.index(stopped)
    done = [(step, "done") for step in order]
    assert merge.steps() == [*done[:index], (stopped, "failed"), *done[index:]]
    assert merge.verified() == 1
    assert [_state(merge.flow, wi) for wi in merge.wis] == ["adopted", "processing", "adopted"]


def test_assignment_added_after_selection_is_refused(merge: _Merge) -> None:
    merge.branch(merge.wis[0], {"bad": "1\n"})
    merge.run()
    path = state_paths.state_dir() / "lane-runs"
    (record,) = path.glob("*/record.json")
    data = json.loads(record.read_text(encoding="utf-8"))
    data["merge"]["included"] = data["merge"]["included"][:2]
    record.write_text(json.dumps(data), encoding="utf-8")
    code, out = merge.run()
    assert code != 0 and "割当が変わった" in out


def _set_branch(flow: _Flow, wi: str, branch: str) -> None:
    (path,) = flow.notes.rglob(wi)
    body = path.read_text(encoding="utf-8").replace("---\n", f"---\nmerge_branch: {branch}\n", 1)
    path.write_text(body, encoding="utf-8")


def test_create_requires_complete_group(flow: _Flow) -> None:
    wis = [_add_awi(flow, title) for title in ("first", "second", "third")]
    for wi in wis:
        _set_branch(flow, wi, "feat/group")
    flow.ok("wi", "commit")
    code, _, err = flow.atk(
        "lane", "create", "--repo", str(flow.repo), "--base-branch", "main", "--lane", "lane-01", "--wi", wis[0], "--wi", wis[1]
    )
    assert code != 0 and wis[2] in err and "merge_branch" in err


def _group(merge: _Merge) -> None:
    first, second, third = merge.wis
    merge.branch(second, {"src/second.py": "1\n"}, start="feat/first")
    merge.branch(third, {"src/third.py": "1\n"}, start="feat/second")
    for wi in (first, second):
        merge.texts[wi] = (
            merge.texts[wi].replace(f"feat/{merge.flow.titles[wi]}", "feat/third").replace(merge.heads[wi], merge.heads[third])
        )
        merge.heads[wi] = merge.heads[third]


def test_same_branch_is_merged_once(merge: _Merge, monkeypatch: pytest.MonkeyPatch) -> None:
    _group(merge)
    calls = []
    original = lane_run._Run.merge

    def record(run: Any, step: str, revision: str, label: str) -> None:
        calls.append(revision)
        original(run, step, revision, label)

    monkeypatch.setattr(lane_run._Run, "merge", record)
    code, out = merge.run()
    assert code == 0, out
    assert calls.count(merge.heads[merge.wis[0]]) == 1
    assert [_state(merge.flow, wi) for wi in merge.wis] == ["adopted"] * 3


def test_exclude_whole_branch(merge: _Merge) -> None:
    _group(merge)
    _commented(merge, merge.wis[1])
    before = merge.target()
    code, out = merge.run()
    assert code != 0 and merge.target() == before, out
    assert {item["wi"] for item in merge.data()["merge"]["excluded"]} == set(merge.wis)


def test_added_after_creation(merge: _Merge) -> None:
    _group(merge)
    extra = _add_awi(merge.flow, "extra")
    _set_branch(merge.flow, extra, "feat/third")
    merge.flow.ok("wi", "commit")
    before = merge.target()
    code, out = merge.run()
    assert code != 0 and merge.target() == before, out
    assert extra in _report(out).summary
