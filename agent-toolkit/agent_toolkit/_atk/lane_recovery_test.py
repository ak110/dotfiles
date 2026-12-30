from __future__ import annotations

import json
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane, lane_integration_input, lane_retirement, lane_worktree_cleanup, worktree_usage
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.managed_temp import paths as temp_paths
from agent_toolkit._common import session_registry
from agent_toolkit._testing import git_repository, legacy_registry
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_setup
from agent_toolkit._testing.lane_support import (
    _create,
    _create_args,
    _create_in,
    _invoke,
    allow_lanes,
    assign_wis,
    hold_leases,
    partially_integrated,
    settle,
)

_HELD_WI = "20261023-000000-002.md"

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.mark.parametrize("processed", [False, True])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.480秒。"
    ),
)
def test_delete_keeps_finalized_lane_while_its_unprocessed_wi_is_leased(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], processed: bool
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    assign_wis(record, _HELD_WI)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "result.txt").write_text("取り込んだ成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "取り込んだ成果")
    git_repository.run_git(repo, "merge", "--ff-only", head)
    saved = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    saved.update(processed_wis=[_HELD_WI] if processed else [], integration={"phase": "finalized", "new_head": head})
    _lane_records.save(pathlib.Path(record["record_path"]), saved)
    hold_leases(monkeypatch, {_HELD_WI: "another-session"})
    code, result, stderr = _invoke(capsys, "delete")
    if not processed:
        assert code == 1 and "割当のWIが処理中" in result["retained"][0]["reason"]
        assert _HELD_WI in result["retained"][0]["reason"]
        assert pathlib.Path(record["worktree"]).is_dir() and pathlib.Path(record["record_path"]).is_file()
    else:
        assert code == 0 and result["removed"] == ["lane-01"], stderr
        assert not pathlib.Path(record["worktree"]).exists()


@pytest.mark.cpu_limit(3.0, reason="実Gitの旧レーン、統合先の履歴と公開回収操作を比較する。")
@pytest.mark.parametrize(
    "kind",
    [
        "merged",
        "same-tree",
        "equivalent",
        "whitespace",
        "dirty",
        "running",
        "unique",
        "initial",
        "ignored",
        "nested",
        "cache-note",
        "cache",
        "cached-repo",
    ],
)
def test_retired_lane_only_removes_covered_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    record_path = pathlib.Path(record["record_path"])
    if kind != "initial":
        (worktree / "lane-content.txt").write_text("  成果\n", encoding="utf-8")
        head = git_repository.commit_all(worktree, "レーン成果")
        if kind in {"merged", "dirty", "running", "ignored", "nested", "cache", "cached-repo", "cache-note"}:
            git_repository.run_git(repo, "merge", "--ff-only", head)
        elif kind == "same-tree":
            git_repository.run_git(repo, "commit", "--allow-empty", "-m", "別の履歴")
            git_repository.run_git(repo, "cherry-pick", head)
        elif kind == "equivalent":
            (repo / "other.txt").write_text("他の変更\n", encoding="utf-8")
            git_repository.commit_all(repo, "統合先の別の変更")
            git_repository.run_git(repo, "cherry-pick", head)
        elif kind == "whitespace":
            (repo / "lane-content.txt").write_text("成果\n", encoding="utf-8")
            git_repository.commit_all(repo, "別の内容")
    if kind == "dirty":
        (worktree / "local.txt").write_text("未保存", encoding="utf-8")
    if kind in {"ignored", "nested"}:
        with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
            exclude.write("\nkeep.txt\nnested/\n")
        if kind == "ignored":
            (worktree / "keep.txt").write_text("保持するデータ", encoding="utf-8")
        else:
            allow_lanes(monkeypatch, 2)
            code, _nested, stderr = _create_in(
                capsys,
                monkeypatch,
                "lane-other-session",
                repo,
                "--worktree",
                str(worktree / "nested"),
                lane_id="lane-02",
            )
            assert code == 0, stderr
    if kind in {"cache", "cached-repo", "cache-note"}:
        with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
            exclude.write("\n/.ruff_cache/\n")
        cache = worktree / ".ruff_cache"
        cache.mkdir()
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55", encoding="ascii")
        if kind == "cached-repo":
            (cache / ".git").write_text("gitdir: elsewhere", encoding="ascii")
        if kind == "cache-note":
            (cache / "notes.txt").write_text("保持するデータ", encoding="utf-8")
    if kind == "running":
        monkeypatch.setattr(worktree_usage, "worktree_activity", lambda *_a, **_k: "使用中")
    git_repository.run_git(repo, "branch", "user-owned")

    mode = ("--lane", "lane-01") if kind == "nested" else ()
    code, result, stderr = _invoke(capsys, "delete", *mode)

    if kind in {"merged", "same-tree", "cache", "ignored", "cache-note", "cached-repo", "initial"}:
        assert code == 0 and result["removed"] == ["lane-01"], stderr
        assert not record_path.exists() and not worktree.exists()
        proof = result["proofs"]["lane-01"]
        assert proof["basis"] == ("identical-tree" if kind == "same-tree" else "ancestor")
    else:
        assert code == 1 and result["retained"], stderr
        assert record_path.exists() and worktree.is_dir()
        if kind == "dirty":
            assert (worktree / "local.txt").read_text(encoding="utf-8") == "未保存"
        if kind == "nested":
            assert "内包" in result["retained"][0]["reason"]
            assert (worktree / "nested" / ".git").is_file()
    assert git_repository.git_output(repo, "branch", "--list", "user-owned").strip() == "user-owned"


@pytest.mark.cpu_limit(2.0, reason="実Gitのworktreeと未登録ブランチを、削除を伴わずに検出する。")
def test_list_candidates_distinguishes_unregistered_resources(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    git_repository.run_git(repo, "branch", "orch/unregistered")
    detached = temp_paths.temp_root_path() / "old-copy"
    detached.parent.mkdir(parents=True, exist_ok=True)
    git_repository.run_git(repo, "worktree", "add", "--detach", str(detached))

    unrelated = tmp_path / "outside" / "managed-temp" / "user-copy"
    unrelated.parent.mkdir(parents=True)
    git_repository.run_git(repo, "worktree", "add", "--detach", str(unrelated))

    code, listed, stderr = _invoke(capsys, "delete", "--list", "--repo", str(repo))

    assert code == 0, stderr
    candidates = listed["orphan_candidates"]
    assert {(r["worktree"], r["branch"]) for r in candidates} == {
        (None, "orch/unregistered"),
        (str(detached.resolve()), None),
        (str(unrelated.resolve()), None),
    }
    by_path = {item["worktree"]: item for item in candidates}
    assert by_path[str(detached.resolve())]["origin"] == "agent"
    assert by_path[str(unrelated.resolve())]["origin"] == "unknown"
    assert by_path[str(unrelated.resolve())]["removable"]
    assert pathlib.Path(record["worktree"]).is_dir() and detached.is_dir()


@pytest.mark.cpu_limit(4.0, reason="実Gitの登録外資源を指定し、回収と保持を確かめる。")
def test_delete_removes_only_chosen_and_disposable_orphans(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    other_session = "lane-other-session"
    nested = tmp_path / "nested"
    git_repository.run_git(repo, "worktree", "add", "-b", "orch/nested", str(nested))
    other_path = nested / ".claude" / "worktrees" / "other-session"
    allow_lanes(monkeypatch, 2)
    monkeypatch.setenv(lane.SESSION_ENV, other_session)
    code, _other, stderr = _invoke(
        capsys,
        "create",
        "--repo",
        str(repo),
        "--base-branch",
        "main",
        "--lane",
        "lane-02",
        "--wi",
        _HELD_WI,
        "--branch",
        "orch/other-session",
        "--worktree",
        str(other_path),
    )
    assert code == 0, stderr
    hold_leases(monkeypatch, {_HELD_WI: other_session})
    monkeypatch.setenv(lane.SESSION_ENV, "lane-test-session")
    original = pathlib.Path(record["worktree"])
    (original / "covered.txt").write_text("取込み済み", encoding="utf-8")
    covered = git_repository.commit_all(original, "旧レーンの成果")
    git_repository.run_git(repo, "merge", "--ff-only", covered)
    git_repository.run_git(repo, "branch", "orch/obsolete")
    git_repository.run_git(repo, "branch", "orch/race")
    protected_branches = ("worktree-Foo", "orch/reuse")
    for branch in protected_branches:
        git_repository.run_git(repo, "branch", branch)
    with (repo / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write(
            '\n[branch.worktree-Foo]\n\tpushRemote = legacy-remote\n[Branch "orch/reuse"]\n\tpushRemote = reuse-remote\n'
        )
    git_repository.run_git(repo, "symbolic-ref", "refs/heads/orch/alias", "refs/heads/main")
    for branch in ("orch/rebase", "orch/bisect", "orch/sequencer"):
        git_repository.run_git(repo, "branch", branch)
    interrupted = tmp_path / "interrupted"
    git_repository.run_git(repo, "worktree", "add", "--detach", str(interrupted))
    gitdir = pathlib.Path(git_repository.git_output(interrupted, "rev-parse", "--absolute-git-dir").strip())
    (gitdir / "rebase-merge").mkdir()
    (gitdir / "rebase-merge" / "head-name").write_text("refs/heads/orch/rebase\n", encoding="utf-8")
    (gitdir / "BISECT_START").write_text("orch/bisect\n", encoding="utf-8")
    (gitdir / "BISECT_LOG").touch()
    (gitdir / "rebase-merge" / "update-refs").write_text(
        f"refs/heads/orch/sequencer\n{covered}\n{'0' * len(covered)}\n", encoding="utf-8"
    )
    git_repository.run_git(repo, "branch", "user-owned")
    git_repository.run_git(repo, "branch", "--track", "lead/upstream", "main")
    git_repository.run_git(repo, "branch", "worktree-process-loop")
    trees = {}
    for name in ("clean", "dirty", "busy", "unique", "caller", "ignored"):
        path = tmp_path / name
        git_repository.run_git(repo, "worktree", "add", "-b", f"orch/{name}", str(path))
        trees[name] = path
    with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
        exclude.write("\nignored.txt\n.claude/\n")
    (trees["ignored"] / "ignored.txt").write_text("保持するデータ", encoding="utf-8")
    (trees["dirty"] / "local.txt").write_text("未保存", encoding="utf-8")
    (trees["unique"] / "unique.txt").write_text("未取込み", encoding="utf-8")
    unique_head = git_repository.commit_all(trees["unique"], "固有の変更")
    git = _lane_records.git

    def race(path: pathlib.Path, *args: str) -> str:
        if args[:4] == ("update-ref", "--no-deref", "-d", "refs/heads/orch/race"):
            git_repository.run_git(repo, "update-ref", args[3], unique_head)
        return git(path, *args)

    monkeypatch.setattr(_lane_records, "git", race)
    monkeypatch.chdir(trees["caller"])
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=trees["busy"]) as busy:
        try:
            _code, registered, _stderr = _invoke(capsys, "delete")
            _code, listed, stderr = _invoke(capsys, "delete", "--list", "--repo", str(repo))
            chosen = [
                argument
                for item in listed["orphan_candidates"]
                if item["branch"] and item["branch"] != "user-owned"
                for argument in ("--orphan", item["worktree"] or item["branch"])
            ]
            code, orphans, stderr = _invoke(capsys, "delete", "--repo", str(repo), *chosen)
        finally:
            busy.terminate()

    assert code == 1, stderr
    assert registered["removed"] == ["lane-01"]
    assert [entry["lane"] for entry in registered["retained"]] == ["lane-02"]
    assert "割当のWIが処理中" in registered["retained"][0]["reason"]
    assert {(item["resource"], item["branch"]) for item in orphans["removed"]} == {
        ("worktree", "orch/clean"),
        ("branch", "orch/clean"),
        ("branch", "orch/obsolete"),
    }
    assert interrupted.is_dir()
    assert git_repository.git_output(repo, "rev-parse", "user-owned").strip() == covered
    retained = {item["branch"]: item["reason"] for item in orphans["retained"]}
    assert "orch/clean" not in retained and "orch/obsolete" not in retained
    assert "未追跡" in retained["orch/dirty"]
    assert "使用中" in retained["orch/busy"]
    assert "含まれない" in retained["orch/unique"]
    assert "回収しない" in retained["orch/caller"]
    assert "無視対象" in retained["orch/ignored"]
    assert "内包" in retained["orch/nested"]
    assert "update-ref" in retained["orch/race"]
    for branch in protected_branches:
        assert "ブランチ固有の設定" in retained[branch]
        assert "--show-origin" in retained[branch]
        assert git_repository.git_output(repo, "rev-parse", f"refs/heads/{branch}").strip() == covered
    assert git_repository.git_output(repo, "config", "--local", "branch.worktree-foo.pushRemote").strip() == "legacy-remote"
    assert git_repository.git_output(repo, "config", "--local", "branch.orch/reuse.pushRemote").strip() == "reuse-remote"
    assert "シンボリックref" in retained["orch/alias"]
    assert git_repository.git_output(repo, "symbolic-ref", "refs/heads/orch/alias").strip() == "refs/heads/main"
    assert git_repository.git_output(repo, "rev-parse", "refs/heads/main").strip() == covered
    for branch in ("orch/rebase", "orch/bisect", "orch/sequencer"):
        assert "中断中" in retained[branch]
        assert git_repository.git_output(repo, "rev-parse", f"refs/heads/{branch}").strip() == covered
    assert git_repository.git_output(repo, "rev-parse", "orch/race").strip() == unique_head
    assert registered["proofs"]["lane-01"]["basis"] == "ancestor"
    assert "upstream" in retained["lead/upstream"]
    assert "回収しない" in retained["worktree-process-loop"]
    assert other_path.is_dir() and repo.is_dir()
    assert not pathlib.Path(record["worktree"]).exists()
    assert not trees["clean"].exists()
    assert all(path.is_dir() for name, path in trees.items() if name != "clean")


@pytest.mark.cpu_limit(2.0, reason="gitlinkとGitのdiff設定がある実Gitで安全判定を検証する。")
def test_retirement_proof_never_ignores_unmerged_gitlink(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "same.txt").write_text("取込済み", encoding="utf-8")
    git_repository.run_git(worktree, "add", "same.txt")
    git_repository.run_git(worktree, "update-index", "--add", "--cacheinfo", f"160000,{record['initial_head']},sub")
    git_repository.run_git(worktree, "commit", "-m", "通常ファイルとgitlink")
    (repo / "same.txt").write_text("取込済み", encoding="utf-8")
    git_repository.commit_all(repo, "通常ファイルだけ")
    git_repository.run_git(repo, "config", "diff.ignoreSubmodules", "all")

    with pytest.raises(ValueError, match="統合先へ含まれない変更"):
        lane_retirement.prove(record, repo)


@pytest.mark.cpu_limit(2.0, reason="Gitの実サブモジュール内の変更を隠す設定に対して保護を確かめる。")
def test_lane_usage_check_keeps_dirty_submodule(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    child = git_repository.init_repository(
        tmp_path / "local-submodule", files={"sub.txt": "original"}, commit_message="submodule"
    )
    git_repository.run_git(worktree, "-c", "protocol.file.allow=always", "submodule", "add", str(child), "sub")
    git_repository.commit_all(worktree, "gitlink")
    git_repository.run_git(worktree, "config", "diff.ignoreSubmodules", "all")
    (worktree / "sub" / "sub.txt").write_text("未保存の変更", encoding="utf-8")

    assert lane_integration_input.has_worktree_changes(worktree)


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.480秒。"
    ),
)
def test_integrate_retries_after_fixing_the_options_and_cleans(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)

    code, _reused, stderr = _invoke(capsys, *_create_args(repo))
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature.txt").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果")
    args = _integration_args(record, repo, head)
    code, _result, stderr = _invoke(capsys, *args, "--adopt", "20261023-000000-077.md")
    assert code == 2 and "割当に無いWI" in stderr
    code, result, stderr = _invoke(capsys, *args)
    assert code == 0 and result["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr


@pytest.mark.parametrize("entity", ["present", "missing"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.480秒。"
    ),
)
def test_delete_keeps_unmerged_branch_of_registration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], entity: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "unmerged.txt").write_text("未取り込みの成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "未取り込みの成果")
    if entity == "missing":
        subprocess.run(["rm", "-rf", str(worktree)], check=True)
    for _ in range(2):
        code, held, stderr = _invoke(capsys, "delete")
        assert code == 1 and "統合先へ含まれない変更" in held["retained"][0]["reason"], stderr
        assert stderr.startswith("警告: 未回収のレーン資源を保持した") and "\n次の操作: " in stderr
        assert git_repository.git_output(repo, "rev-parse", f"refs/heads/{record['branch']}") == head
        assert pathlib.Path(record["record_path"]).is_file()


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.480秒。"
    ),
)
def test_recover_keeps_registrations_that_cannot_be_suspended(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    before = pathlib.Path(record["record_path"]).read_bytes()
    for _ in range(2):
        code, result, stderr = _invoke(capsys, "delete", "--suspend", "--lane", "lane-01")
        assert stderr.startswith("警告: 中断できない登録を保持した\n次の操作: ")
        assert code == 1 and "未処置WIが残るレーンだけを中断できる" in result["retained"][0]["reason"]
        assert pathlib.Path(record["record_path"]).read_bytes() == before
        assert pathlib.Path(record["worktree"]).is_dir()


@pytest.mark.parametrize("condition", ["dirty", "ignored-config", "active-session", "foreign-owner", "partial-failure"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.480秒。"
    ),
)
def test_recover_protects_unfinished_work_and_resumes_after_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], condition: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    record_path = partially_integrated(record, ("20261023-000000-001.md", _HELD_WI), new_head=record["initial_head"])
    before = record_path.read_bytes()
    ignored_config = worktree / "agent-toolkit" / "tsconfig.json"
    hand_written = '{"compilerOptions":{"strict":true}}\n'
    if condition == "dirty":
        (worktree / "unfinished.txt").write_text("未コミットの成果", encoding="utf-8")
    elif condition == "ignored-config":
        (worktree / ".gitignore").write_text("/agent-toolkit/tsconfig.json\n", encoding="utf-8")
        git_repository.commit_all(worktree, "型補完設定の無視規則")
        ignored_config.parent.mkdir()
        ignored_config.write_text(hand_written, encoding="utf-8")
    elif condition == "active-session":
        owner = session_registry.owner_process()
        assert owner is not None
        legacy_registry.publish(
            "child", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree), processes=(owner,)
        )
    elif condition == "foreign-owner":
        hold_leases(monkeypatch, {_HELD_WI: "another-session"})
    else:
        original = _lane_records.git

        def _fail_once(repo_path: pathlib.Path, *argv: str, **kwargs: Any) -> str:
            del kwargs
            if argv[:2] == ("worktree", "remove"):
                monkeypatch.setattr(_lane_records, "git", original)
                raise ValueError("git worktreeが終了1: 模擬した失敗")
            return original(repo_path, *argv)

        monkeypatch.setattr(_lane_records, "git", _fail_once)
    code, result, _stderr = _invoke(capsys, "delete", "--suspend", "--lane", "lane-01")
    assert code == 1 and result["retained"]
    assert worktree.is_dir()
    stored = json.loads(record_path.read_text(encoding="utf-8"))
    if condition == "partial-failure":
        assert stored["recovery"]["phase"] == "started"
        code, result, stderr = _invoke(capsys, "delete", "--suspend", "--lane", "lane-01")
        assert code == 0 and result["recovered"][0]["phase"] == "done", stderr
        assert not worktree.exists()
        assert record["branch"] in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
    else:
        assert "recovery" not in stored
    if condition == "foreign-owner":
        assert "another-session" in result["retained"][0]["reason"]
    if condition == "ignored-config":
        assert record_path.read_bytes() == before
        assert "agent-toolkit/tsconfig.json" in result["retained"][0]["reason"]
        assert ignored_config.read_text(encoding="utf-8") == hand_written


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.480秒。"
    ),
)
def test_reuse_switches_allocation_to_the_requested_wis(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    monkeypatch.setenv(lane.SESSION_ENV, "next-session")
    code, resumed, stderr = _invoke(capsys, *_create_args(repo, "lane-01", _HELD_WI))
    assert code == 0 and resumed["reused"] and resumed["record_path"] == record["record_path"], stderr
    stored = json.loads(pathlib.Path(resumed["record_path"]).read_text(encoding="utf-8"))
    assert resumed["lane_started_at"] == stored["lane_started_at"] == record["lane_started_at"]
    assert stored["wis"] == [_HELD_WI]
    hold_leases(monkeypatch, {_HELD_WI: "next-session"})
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1 and "割当のWIが処理中" in held["retained"][0]["reason"]


@pytest.mark.parametrize("state", ["unchanged", "edited", "unrecorded", "legacy"])
@pytest.mark.cpu_limit(3.0, reason="取り込み済みの原本と生成物を実Gitと公開の回収操作で比較する。")
def test_retired_lane_removes_plugin_content_in_any_state(tmp_path, monkeypatch, capsys, state):
    from agent_toolkit._atk.lane_worktree_cleanup import PROJECTION_MANIFEST, projection_manifest

    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    source = worktree / "agent-toolkit"
    generated = worktree / "agent-toolkit-codex"
    source.mkdir()
    (worktree / ".gitignore").write_text("/agent-toolkit-codex/\n", encoding="ascii")
    (source / "GENERATED.md").write_text("# 自動生成ファイル\n", encoding="utf-8")
    (source / "README.md").write_text("original", encoding="ascii")
    committed = git_repository.commit_all(worktree, "配布物の原本")
    git_repository.run_git(repo, "merge", "--ff-only", committed)
    generated.mkdir()
    (generated / "GENERATED.md").write_bytes((source / "GENERATED.md").read_bytes())
    output = generated / "README.md"
    output.write_text("modified" if state == "edited" else "projection", encoding="ascii")
    if state != "legacy":
        files = {
            pathlib.Path("GENERATED.md"): ((generated / "GENERATED.md").read_bytes(), 0o644),
            pathlib.Path("README.md"): (b"projection", 0o644),
        }
        (generated / PROJECTION_MANIFEST).write_bytes(projection_manifest(generated.name, files)[0])
    if state == "unrecorded":
        (generated / "note.md").write_text("作業者の記録", encoding="utf-8")

    status, result, stderr = _invoke(capsys, "delete")

    assert status == 0 and result["removed"] == ["lane-01"], stderr
    assert not worktree.exists()


@pytest.mark.parametrize("root", [".hypothesis", "rust/claude-statusline/target", "agent-toolkit/.claude-plugin/types"])
@pytest.mark.parametrize("state", ["unchanged", "edited", "unrecorded", "legacy"])
@pytest.mark.cpu_limit(3.0, reason="固定生成先のハッシュ照合と保持理由を実Gitと公開の回収操作で確かめる。")
def test_retired_lane_removes_fixed_generated_output_in_any_state(tmp_path, monkeypatch, capsys, root, state):
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    (worktree / ".gitignore").write_text(f"/{root}/\n", encoding="ascii")
    committed = git_repository.commit_all(worktree, "生成先の設定")
    git_repository.run_git(repo, "merge", "--ff-only", committed)

    generated = worktree / root
    output = generated / "nested" / "output"
    output.parent.mkdir(parents=True)
    outputs = {output.relative_to(generated): (b"generated\n", 0o644)}
    output.write_bytes(b"generated\n")
    if state != "legacy":
        (generated / lane_worktree_cleanup.PROJECTION_MANIFEST).write_bytes(
            lane_worktree_cleanup.projection_manifest(generated.name, outputs)[0]
        )
    if state == "edited":
        with output.open("ab") as handle:
            handle.write(b"manual\n")
    unknown = generated / "nested" / "__pycache__" / "manual.pyc"
    if state == "unrecorded":
        unknown.parent.mkdir()
        unknown.write_bytes(b"manual\n")

    status, result, stderr = _invoke(capsys, "delete")

    assert status == 0 and result["removed"] == ["lane-01"], stderr
    assert not worktree.exists()


@pytest.mark.cpu_limit(2.0, reason="旧所有記録が主作業ツリーを指すと回復前に保護する。")
def test_recover_keeps_main_worktree_even_when_record_points_to_it(tmp_path, monkeypatch, capsys):
    repo, record = _create(tmp_path, monkeypatch, capsys)
    path = partially_integrated(record, ("20261023-000000-001.md", _HELD_WI), new_head=record["initial_head"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.update(worktree=str(repo), branch="main")
    path.write_text(json.dumps(stored), encoding="utf-8")
    before = path.read_bytes()
    code, result, stderr = _invoke(capsys, "delete", "--suspend", "--lane", "lane-01")
    assert code == 1 and "主・呼出元・統合先" in result["retained"][0]["reason"], stderr
    assert path.read_bytes() == before
    assert git_repository.git_output(repo, "symbolic-ref", "--short", "HEAD") == "main"


@pytest.mark.parametrize("case", ["processed-record", "processed-all", "processed-discard", "pending"])
@pytest.mark.cpu_limit(2.0, reason="実Gitで中断した割当の登録を、公開の回収操作で処置の前後に分けて確かめる。")
def test_delete_collects_suspended_lane_once_its_allocation_is_processed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "lane.txt").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "レーンの成果")
    record_path = partially_integrated(record, ("20261023-000000-001.md", _HELD_WI), new_head=head)
    code, result, stderr = _invoke(capsys, "delete", "--suspend", "--lane", "lane-01")
    assert code == 0 and result["recovered"][0]["phase"] == "done", stderr
    assert not worktree.exists()
    if case != "pending":
        git_repository.run_git(repo, "merge", "--ff-only", head)
        stored = json.loads(record_path.read_text(encoding="utf-8"))
        stored["processed_wis"] = list(stored["wis"])
        record_path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
    mode = () if case == "processed-all" else ("--record", str(record_path))
    extra = ("--discard",) if case == "processed-discard" else ()
    for _ in range(2 if case == "pending" else 1):
        code, result, stderr = _invoke(capsys, "delete", *mode, *extra)
        branches = git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
        if case == "pending":
            assert result["recovered"] and result["recovered"][0]["suspended"], stderr
            assert record_path.is_file() and record["branch"] in branches
        else:
            assert code == 0 and not result["recovered"] and not result["retained"], stderr
            assert not record_path.exists() and record["branch"] not in branches
