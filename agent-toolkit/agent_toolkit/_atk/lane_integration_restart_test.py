"""lane integrateの中断からの再開と、他レーンが統合した成果の--no-mergeの最終化を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration, run_command
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_setup
from agent_toolkit._testing.lane_support import _create, _create_args, _invoke, allow_lanes, assign_wis

_WI = "20261023-000000-001.md"
_OTHER = "20261023-000000-099.md"


@pytest.mark.parametrize("fast_forward", [False, True], ids=["approved-head", "fast-forwarded"])
def test_composed_lane_verifies_once_and_both_lanes_finalize(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fast_forward: bool
) -> None:
    """代表以外のレーンは、HEADを承認HEADのままでも合成候補へ進めても、--no-mergeで最終化できる。  pyfltr: allow-comment"""
    repo, first = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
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
    git_repository.run_git(first_tree, "merge", "--quiet", "--no-edit", second_head)
    composed = git_repository.git_output(first_tree, "rev-parse", "HEAD")
    counter = tmp_path / "calls"
    verification = [
        [
            sys.executable,
            "-c",
            "import pathlib,sys; "
            "assert pathlib.Path('first.txt').is_file() and pathlib.Path('second.txt').is_file(); "
            "with_marker = pathlib.Path(sys.argv[1]); with_marker.touch(exist_ok=False)",
            str(counter),
        ]
    ]
    manifest = tmp_path / "composed.json"
    manifest.write_text(
        json.dumps({"plans": [], "wis": [{"name": _WI, "commands": []}], "verification": verification}),
        encoding="utf-8",
    )
    code, result, stderr = _invoke(capsys, *_integration_args(first, repo, manifest, composed), "--run-verification")
    assert code == 0 and result["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == composed
    if fast_forward:
        git_repository.run_git(second_tree, "merge", "--ff-only", composed)
    finalize = tmp_path / "finalize.json"
    finalize.write_text(
        json.dumps({"plans": [], "wis": [{"name": _OTHER, "commands": []}], "verification": []}), encoding="utf-8"
    )
    code, result, stderr = _invoke(capsys, *_integration_args(second, repo, finalize, second_head), "--no-merge")
    assert code == 0 and result["phase"] == "finalized", stderr
    assert "verification-0" not in result["results"]
    assert counter.exists() and git_repository.git_output(repo, "rev-parse", "HEAD") == composed


def _commit(tree: pathlib.Path, name: str, wi: str) -> str:
    (tree / name).write_text(name, encoding="utf-8")
    return git_repository.commit_all(tree, f"{name}\n\nWI: {wi}")


def _failed_merged_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path, dict[str, Any], str]:
    """自レーンと他レーンの成果を含む候補を統合先とmergeし、検証の失敗で止めた状態を作る。  pyfltr: allow-comment"""
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    base = git_repository.git_output(worktree, "rev-parse", "HEAD")
    # 処置済みでcommandsの無い行は延期になるため、統合の前に実装commitの再開記録を保存する。  pyfltr: allow-comment
    wi_entry_files.append_observation_resume(tmp_path / "notes", _WI, _commit(worktree, "own", _WI))
    reviewed = _commit(worktree, "other", _OTHER)
    (repo / "upstream").write_text("先行統合", encoding="utf-8")
    git_repository.commit_all(repo, "先行統合")
    manifest = tmp_path / "integration.json"
    value: dict[str, Any] = {
        "plans": [],
        "wis": [{"name": _WI, "commands": []}],
        "verification": [[sys.executable, "-c", "raise SystemExit(3)"]],
    }
    manifest.write_text(json.dumps(value), encoding="utf-8")
    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, reviewed), "--run-verification")
    assert code == 2 and "verification-0" in stderr, stderr
    state = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]
    assert state["phase"] == "verified"
    value["verification"] = [[sys.executable, "-c", "pass"]]
    manifest.write_text(json.dumps(value), encoding="utf-8")
    return repo, record, manifest, state, base


@pytest.mark.cpu_limit(3.0, reason="実Gitの統合・検証失敗・候補の作り直し・再開の状態列を通す。")
def test_restart_review_accepts_candidate_without_previous_verified_head(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, manifest, state, base = _failed_merged_verification(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", base)
    own = _commit(worktree, "own", _WI)
    wi_entry_files.append_observation_resume(tmp_path / "notes", _WI, own)
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "main")
    reviewed = git_repository.git_output(worktree, "rev-parse", "HEAD")

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, reviewed), "--restart-review")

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
    repo, record, manifest, _state, base = _failed_merged_verification(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    target_before = git_repository.git_output(repo, "rev-parse", "HEAD")
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", base)
    _commit(worktree, "other", _OTHER)
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "main")
    reviewed = git_repository.git_output(worktree, "rev-parse", "HEAD")

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, reviewed), "--restart-review")

    assert code == 2
    assert "今回最終化するWIの成果を前回検証したHEAD" in stderr and _WI in stderr
    assert "そのWIを今回の最終化から外して" in stderr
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
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [{"name": _WI, "commands": []}],
                "verification": [[sys.executable, "-c", "raise SystemExit(5)"]],
            }
        ),
        encoding="utf-8",
    )

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, reviewed), "--no-merge")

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
    manifest = tmp_path / "integration.json"
    manifest.write_text(json.dumps({"plans": [], "wis": [{"name": _WI, "commands": []}], "verification": []}), encoding="utf-8")

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, reviewed), "--no-merge")

    assert code == 2
    assert "現在HEADがレビュー対象HEADと一致しない" in stderr
    assert "統合先にも統合済みの場合" in stderr


def test_ancestor_check_failure_reports_git_diagnostic_and_next_step(tmp_path: pathlib.Path) -> None:
    tree = git_repository.init_repository(tmp_path / "repo")
    head = _commit(tree, "own", _WI)
    missing = "0" * 40

    with pytest.raises(ValueError, match="祖先判定.*が終了128で失敗した") as restart:
        lane_integration._accept_restart_from(tree, missing, head, {"wis": []})
    with pytest.raises(ValueError, match="祖先判定.*が終了128で失敗した") as no_merge:
        lane_integration._reviewed_in_target(tree, tree, missing)

    for error in (restart, no_merge):
        assert missing in str(error.value) and "診断なし" not in str(error.value)
        assert "git cat-file -e <OID>" in str(error.value)


@pytest.mark.parametrize("change", [None, "restart-review", "moved", "reviewed-head", "manifest"])
@pytest.mark.cpu_limit(3.0, reason="実Gitの統合を検証で止め、割当の追加後に公開CLIで再開する状態列を通す。")
def test_resume_before_git_integration_keeps_accepted_wis(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str | None
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature.txt").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果")
    done, late = _WI, "20261023-000000-004.md"
    passed = tmp_path / "verification-passes"
    check = [sys.executable, "-c", "import pathlib,sys;sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)", str(passed)]
    manifest = tmp_path / "integration.json"
    accepted = {"plans": [], "wis": [{"name": done, "commands": []}], "verification": [check]}
    manifest.write_text(json.dumps(accepted), encoding="utf-8")
    args = (*_integration_args(record, repo, manifest, head), "--run-verification")
    code, stopped, stderr = _invoke(capsys, *args)
    assert code == 2 and stopped["phase"] == "verified" and stopped["failed_step"] == "verification-0", stderr

    notes = tmp_path / "notes"
    wi_entry_files.entry_path(notes, late, state="processing").write_bytes(
        wi_entry_files.entry_path(notes, done, state="processing").read_bytes()
    )
    assign_wis(record, *((late,) if change == "moved" else (done, late)))
    passed.touch()
    if change == "restart-review":
        args = (*args, "--restart-review")
    elif change == "reviewed-head":
        (worktree / "feature.txt").write_text("検証後の変更", encoding="utf-8")
        args = (
            *_integration_args(record, repo, manifest, git_repository.commit_all(worktree, "検証後の変更")),
            "--run-verification",
        )
    elif change == "manifest":
        manifest.write_text(json.dumps({**accepted, "verification": [check, check]}), encoding="utf-8")

    code, result, stderr = _invoke(capsys, *args)

    target_head = git_repository.git_output(repo, "rev-parse", "HEAD")
    if change is not None:
        assert code == 2 and target_head != head, stderr
        if change in {"restart-review", "moved"}:
            assert "WI集合" in stderr
        return
    assert code == 0 and result["phase"] == "finalized" and target_head == head, stderr
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert stored["processed_wis"] == [done]
    assert stored["wis"] == [done, late]


@pytest.mark.cpu_limit(3.0, reason="実Gitの統合を最終化で止め、公開CLIで--restart-reviewの有無を変えて再開する状態列を通す。")
def test_restart_review_stopped_after_git_integration_guides_resume_without_flag(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    head = _commit(pathlib.Path(record["worktree"]), "feature.txt", _WI)
    marker = tmp_path / "finalization-retried"
    finalize = [
        sys.executable,
        "-c",
        "import pathlib,sys; p=pathlib.Path(sys.argv[1]); seen=p.exists(); p.touch(); sys.exit(0 if seen else 1)",
        str(marker),
    ]
    manifest = tmp_path / "integration.json"
    manifest.write_text(json.dumps({"plans": [], "wis": [{"name": _WI, "commands": [finalize]}]}), encoding="utf-8")
    args = (*_integration_args(record, repo, manifest, head), "--restart-review")

    code, stopped, stderr = _invoke(capsys, *args)
    assert code == 2 and stopped["phase"] == "git-integrated", stderr
    assert "同じlane integrateで再開する" not in stderr and "--restart-reviewを付けていれば外し" in stderr

    code, _rejected, stderr = _invoke(capsys, *args)
    assert code == 2 and "Git統合後は同じ入力で未完了の最終化を再開する" in stderr
    assert stderr.count("--restart-reviewを付けていれば外し") == 2, stderr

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
    _integration_setup(tmp_path, monkeypatch, repo)
    notes, _remote, item = _notes_with_remote(tmp_path)
    head = _commit(pathlib.Path(record["worktree"]), "feature.txt", _WI)
    adopt = [sys.executable, "-m", "agent_toolkit.atk", "wi", "adopt", _WI, "--target-repo", str(repo), "--note=検収"]
    manifest = tmp_path / "integration.json"
    manifest.write_text(json.dumps({"plans": [], "wis": [{"name": _WI, "commands": [adopt]}]}), encoding="utf-8")
    args = _integration_args(record, repo, manifest, head)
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

    assert code == 2 and result["phase"] == "git-integrated", stderr


@pytest.mark.cpu_limit(3.0, reason="実Gitの統合と、private-notesへの採用の保存から、公開CLIで再開する状態列を通す。")
def test_resume_completes_adoption_whose_result_was_not_recorded(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """採用を保存した直後に統合のプロセスが止まっても、同じ引数の1回の再実行で終わる。  pyfltr: allow-comment"""
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    notes, _remote, item = _notes_with_remote(tmp_path)
    head = _commit(pathlib.Path(record["worktree"]), "feature.txt", _WI)
    adopt = [sys.executable, "-m", "agent_toolkit.atk", "wi", "adopt", _WI, "--target-repo", str(repo), "--note=検収"]
    manifest = tmp_path / "integration.json"
    manifest.write_text(json.dumps({"plans": [], "wis": [{"name": _WI, "commands": [adopt]}]}), encoding="utf-8")
    args = _integration_args(record, repo, manifest, head)
    execute = run_command.execute

    def stopped(*arguments: Any, **options: Any) -> Any:
        execute(*arguments, **options)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(run_command, "execute", stopped)
        _invoke(capsys, *args)
    assert "state: adopted" in (notes / item).read_text(encoding="utf-8")

    code, result, stderr = _invoke(capsys, *args)
    assert code == 0 and result["phase"] == "finalized", stderr
