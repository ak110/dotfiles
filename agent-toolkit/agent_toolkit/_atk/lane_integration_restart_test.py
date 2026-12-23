"""lane integrateの中断からの再開と、他レーンが統合した成果の--no-mergeの最終化を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration, lane_treatments
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_setup, _verify_with
from agent_toolkit._testing.lane_support import _create, _create_args, _invoke, allow_lanes, assign_wis

_WI = "20261023-000000-001.md"
_OTHER = "20261023-000000-099.md"


@pytest.mark.parametrize("fast_forward", [False, True], ids=["approved-head", "fast-forwarded"])
def test_composed_lane_verifies_once_and_both_lanes_finalize(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fast_forward: bool
) -> None:
    """代表以外のレーンは、HEADを承認HEADのままでも合成候補へ進めても、--no-mergeで最終化できる。  pyfltr: allow-comment"""
    repo, first = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    notes = tmp_path / "notes"
    wi_entry_files.entry_path(notes, _OTHER, state="processing").write_text(
        wi_entry_files.entry_path(notes, _WI, state="processing").read_text(encoding="utf-8"), encoding="utf-8"
    )
    allow_lanes(monkeypatch, 2)
    code, second, stderr = _invoke(capsys, *_create_args(repo, "lane-02", _OTHER))
    assert code == 0, stderr
    first_tree, second_tree = (pathlib.Path(record["worktree"]) for record in (first, second))
    wi_entry_files.append_observation_resume(notes, _WI, _commit(first_tree, "first.txt", _WI))
    second_head = _commit(second_tree, "second.txt", _OTHER)
    wi_entry_files.append_observation_resume(notes, _OTHER, second_head)
    git_repository.run_git(first_tree, "merge", "--quiet", "--no-edit", second_head)
    composed = git_repository.git_output(first_tree, "rev-parse", "HEAD")
    counter = tmp_path / "calls"
    verification = [
        sys.executable,
        "-c",
        "import pathlib,sys; "
        "assert pathlib.Path('first.txt').is_file() and pathlib.Path('second.txt').is_file(); "
        "with_marker = pathlib.Path(sys.argv[1]); with_marker.touch(exist_ok=False)",
        str(counter),
    ]
    code, result, stderr = _invoke(capsys, *_integration_args(first, repo, composed, *_verify_with(verification)))
    assert code == 0 and result["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == composed
    if fast_forward:
        git_repository.run_git(second_tree, "merge", "--ff-only", composed)
    code, result, stderr = _invoke(capsys, *_integration_args(second, repo, second_head), "--no-merge")
    assert code == 0 and result["phase"] == "finalized", stderr
    assert "verification-0" not in result["results"]
    assert counter.exists() and git_repository.git_output(repo, "rev-parse", "HEAD") == composed


def _commit(tree: pathlib.Path, name: str, wi: str) -> str:
    (tree / name).write_text(name, encoding="utf-8")
    return git_repository.commit_all(tree, f"{name}\n\nWI: {wi}")


def _failed_merged_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *options: str
) -> tuple[pathlib.Path, dict[str, Any], dict[str, Any], str]:
    """自レーンと他レーンの成果を含む候補を統合先とmergeし、検証の失敗で止めた状態を作る。  pyfltr: allow-comment"""
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    worktree = pathlib.Path(record["worktree"])
    base = git_repository.git_output(worktree, "rev-parse", "HEAD")
    own = _commit(worktree, "own", _WI)
    if not options:
        wi_entry_files.append_observation_resume(tmp_path / "notes", _WI, own)
    reviewed = _commit(worktree, "other", _OTHER)
    (repo / "upstream").write_text("先行統合", encoding="utf-8")
    git_repository.commit_all(repo, "先行統合")
    failing = _verify_with([sys.executable, "-c", "raise SystemExit(3)"])
    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed, *failing, *options))
    assert code == 2 and "verification-0" in stderr, stderr
    state = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]
    assert state["phase"] == "verified"
    return repo, record, state, base


@pytest.mark.cpu_limit(3.0, reason="実Gitの統合・検証失敗・候補の作り直し・再開の状態列を通す。")
def test_restart_review_accepts_candidate_without_previous_verified_head(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, state, base = _failed_merged_verification(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", base)
    own = _commit(worktree, "own", _WI)
    wi_entry_files.append_observation_resume(tmp_path / "notes", _WI, own)
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "main")
    reviewed = git_repository.git_output(worktree, "rev-parse", "HEAD")

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed), "--restart-review")

    assert code == 0 and result["phase"] == "finalized", stderr
    assert "git merge-baseが終了1" not in stderr
    git_repository.run_git(repo, "merge-base", "--is-ancestor", own, "HEAD")
    assert (repo / "own").exists() and not (repo / "other").exists()
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert stored["previous_integration"]["new_head"] == state["new_head"]
    assert stored["integration"]["old_head"] == reviewed


@pytest.mark.cpu_limit(3.0, reason="実Gitの統合・検証失敗・候補の作り直しで、最終化するWIの成果を外した再開の拒否を通す。")
def test_restart_review_rejects_candidate_dropping_finalized_wi(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, _state, base = _failed_merged_verification(tmp_path, monkeypatch, capsys, "--adopt", _WI)
    worktree = pathlib.Path(record["worktree"])
    target_before = git_repository.git_output(repo, "rev-parse", "HEAD")
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", base)
    _commit(worktree, "other", _OTHER)
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "main")
    reviewed = git_repository.git_output(worktree, "rev-parse", "HEAD")

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed), "--restart-review")

    assert code == 2
    assert "採用するWIの成果を前回検証したHEAD" in stderr and _WI in stderr
    assert "`--leave <WI>`" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_before


@pytest.mark.cpu_limit(3.0, reason="実Gitで他レーンの統合とレーンの次の作業を作り、--no-mergeの最終化を通す。")
def test_no_merge_finalizes_reviewed_head_integrated_by_another_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    reviewed = _commit(worktree, "own", _WI)
    git_repository.run_git(repo, "merge", "--quiet", "--no-edit", reviewed)
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "main")
    _commit(worktree, "next", _OTHER)
    current = git_repository.git_output(worktree, "rev-parse", "HEAD")
    target_before = git_repository.git_output(repo, "rev-parse", "HEAD")
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed), "--no-merge")

    assert code == 0 and result["phase"] == "finalized", stderr
    assert result["old_head"] == reviewed != current
    assert "verification-0" not in result["completed"]
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_before


@pytest.mark.cpu_limit(2.0, reason="実Gitで統合先に無いレビュー済みHEADの--no-mergeを拒否する。")
def test_no_merge_rejects_reviewed_head_missing_from_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    reviewed = _commit(worktree, "own", _WI)
    _commit(worktree, "next", _OTHER)

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed), "--no-merge")

    assert code == 2
    assert "現在HEADがレビュー対象HEADと一致しない" in stderr
    assert "統合先にも統合済みの場合" in stderr


def test_ancestor_check_failure_reports_git_diagnostic_and_next_step(tmp_path: pathlib.Path) -> None:
    tree = git_repository.init_repository(tmp_path / "repo")
    head = _commit(tree, "own", _WI)
    missing = "0" * 40

    with pytest.raises(ValueError, match="祖先判定.*が終了128で失敗した") as restart:
        lane_integration._accept_restart_from(tree, missing, head, [])
    with pytest.raises(ValueError, match="祖先判定.*が終了128で失敗した") as no_merge:
        lane_integration._reviewed_in_target(tree, tree, missing)

    for error in (restart, no_merge):
        assert missing in str(error.value) and "診断なし" not in str(error.value)
        assert "git cat-file -e <OID>" in str(error.value)


@pytest.mark.parametrize("change", [None, "added", "moved", "reviewed-head"])
@pytest.mark.cpu_limit(3.0, reason="実Gitの統合を検証で止め、割当の変更後に公開CLIで再開する状態列を通す。")
def test_resume_before_git_integration_follows_the_allocation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str | None
) -> None:
    """Git統合の前の再開は、割当のWIの扱いを決め直し、足したWIを手を付けていないとする。  pyfltr: allow-comment"""
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    worktree = pathlib.Path(record["worktree"])
    head = _commit(worktree, "feature.txt", _WI)
    late = "20261023-000000-004.md"
    passed = tmp_path / "verification-passes"
    check = [sys.executable, "-c", "import pathlib,sys;sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)", str(passed)]
    args = _integration_args(record, repo, head, *_verify_with(check))
    code, stopped, stderr = _invoke(capsys, *args, "--adopt", _WI, "--note", f"{_WI}=検収")
    assert code == 2 and stopped["phase"] == "verified" and stopped["failed_step"] == "verification-0", stderr
    monkeypatch.setattr(lane_treatments, "commands", lambda *_args: [])

    notes = tmp_path / "notes"
    wi_entry_files.entry_path(notes, late, state="processing").write_bytes(
        wi_entry_files.entry_path(notes, _WI, state="processing").read_bytes()
    )
    if change in {"added", "moved"}:
        assign_wis(record, *((late,) if change == "moved" else (_WI, late)))
    passed.touch()
    if change == "reviewed-head":
        args = _integration_args(record, repo, _commit(worktree, "changed", _WI), *_verify_with(check))

    code, result, stderr = _invoke(capsys, *args)

    target_head = git_repository.git_output(repo, "rev-parse", "HEAD")
    if change == "reviewed-head":
        assert code == 2 and target_head != head and "--restart-review" in stderr
        return
    assert code == 0 and result["phase"] == "finalized" and target_head == head, stderr
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    expected = {None: {_WI: "adopt"}, "added": {_WI: "adopt", late: "untouched"}, "moved": {late: "untouched"}}[change]
    assert {row["name"]: row["treatment"] for row in result["input"]["wis"]} == expected
    assert stored.get("treatments", {}) == {name: value for name, value in expected.items() if value != "untouched"}


@pytest.mark.cpu_limit(3.0, reason="実Gitの統合を最終化で止め、公開CLIで--restart-reviewの有無を変えて再開する状態列を通す。")
def test_restart_review_stopped_after_git_integration_guides_resume_without_flag(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    head = _commit(pathlib.Path(record["worktree"]), "feature.txt", _WI)
    # 印のファイルがあるまで失敗する操作で、採用の途中の停止を作る。  pyfltr: allow-comment
    marker = tmp_path / "finalization-retried"
    finalize = [sys.executable, "-c", "import pathlib,sys; sys.exit(not pathlib.Path(sys.argv[1]).exists())", str(marker)]
    monkeypatch.setattr(lane_treatments, "commands", lambda *_args: [finalize])
    args = (*_integration_args(record, repo, head), "--restart-review")

    code, stopped, stderr = _invoke(capsys, *args)
    assert code == 2 and stopped["phase"] == "git-integrated", stderr
    assert "同じlane integrateで再開する" not in stderr and "--restart-reviewを付けていれば外し" in stderr

    code, _rejected, stderr = _invoke(capsys, *args)
    assert code == 2 and "Git統合後は未完了の最終化を再開する" in stderr
    assert stderr.count("--restart-reviewを付けていれば外し") == 2, stderr

    marker.touch()
    code, result, stderr = _invoke(capsys, *args[:-1])
    assert code == 0 and result["phase"] == "finalized", stderr


def _notes_with_remote(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, str]:
    """統合の選定が書いたprivate-notesを、upstreamを持つGitリポジトリにする。  pyfltr: allow-comment"""
    remote = git_repository.init_bare_repository(tmp_path / "remote", initial_branch="main")
    notes = tmp_path / "notes"
    git_repository.run_git(notes, "init", "--quiet", "--initial-branch=main")
    git_repository.run_git(notes, "remote", "add", "origin", str(remote))
    git_repository.commit_all(notes, "private-notes初期状態")
    git_repository.run_git(notes, "push", "--quiet", "-u", "origin", "main")
    item = wi_entry_files.entry_path(notes, _WI, state="processing").relative_to(notes).as_posix()
    return notes, remote, item


@pytest.mark.parametrize("previous_attempt", [True, False])
@pytest.mark.cpu_limit(
    3.0, reason="実Gitの統合と、bare remoteを持つprivate-notesへの採用の保存から、公開CLIで再開する状態列を通す。"
)
def test_resume_completes_adoption_saved_locally_by_failed_previous_attempt(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], previous_attempt: bool
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    notes, _remote, item = _notes_with_remote(tmp_path)
    head = _commit(pathlib.Path(record["worktree"]), "feature.txt", _WI)
    args = _integration_args(record, repo, head)
    if previous_attempt:
        # 以前の同期の失敗が未回復でも、採用はローカルに保存して警告だけを出し、統合を最終化する。  pyfltr: allow-comment
        _, status = background_sync._files(notes)
        status.parent.mkdir(parents=True, exist_ok=True)
        status.write_text(json.dumps({"state": "failed", "at": 0, "last_fetch": None, "reason": "push拒否"}), encoding="utf-8")
        code, stopped, stderr = _invoke(capsys, *args)
        assert code == 0 and stopped["phase"] == "finalized", stderr
        assert "state: adopted" in (notes / item).read_text(encoding="utf-8")
        return
    # 他の主体が先に採用した状態を、この統合の実行記録を持たずに作る。  pyfltr: allow-comment
    entry = notes / item
    entry.write_text(entry.read_text(encoding="utf-8").replace("state: processing", "state: adopted"), encoding="utf-8")
    git_repository.commit_all(notes, "他の主体の採用")
    git_repository.run_git(notes, "push", "--quiet")
    assert "state: adopted" in (notes / item).read_text(encoding="utf-8")

    code, result, stderr = _invoke(capsys, *args)

    assert code == 0 and result["phase"] == "finalized", stderr
    assert [row["treatment"] for row in result["input"]["wis"]] == ["done"]
