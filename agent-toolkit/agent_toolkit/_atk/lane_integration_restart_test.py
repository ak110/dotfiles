from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_judgment, lane_records, lane_treatments
from agent_toolkit._atk.wi import background_sync, partial_record
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_setup, _skip_adoption, _verify_with
from agent_toolkit._testing.lane_support import _create, _create_args, _invoke, allow_lanes, assign_wis

_WI = "20261023-000000-001.md"
_OTHER = "20261023-000000-099.md"


@pytest.mark.parametrize("fast_forward", [False, True], ids=["approved-head", "fast-forwarded"])
def test_composed_lane_verifies_once_and_both_lanes_finalize(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fast_forward: bool
) -> None:
    _skip_adoption(monkeypatch)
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
    _commit(first_tree, "first.txt", _WI)
    second_head = _commit(second_tree, "second.txt", _OTHER)
    git_repository.run_git(first_tree, "merge", "--quiet", "--no-edit", second_head)
    composed = git_repository.git_output(first_tree, "rev-parse", "HEAD")
    _record_partial(notes, _OTHER, composed)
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
    second_args = _integration_args(second, repo, composed if fast_forward else second_head, "--adopt", _OTHER)
    code, result, stderr = _invoke(capsys, *second_args)
    assert code == 0 and result["phase"] == "finalized", stderr
    assert "verification-0" not in result["results"]
    assert counter.exists() and git_repository.git_output(repo, "rev-parse", "HEAD") == composed


def _record_partial(notes: pathlib.Path, wi: str, head: str) -> None:
    path = wi_entry_files.entry_path(notes, wi, state="processing")
    source = path if path.exists() else wi_entry_files.entry_path(notes, _WI, state="processing")
    path.write_text(f"{source.read_text(encoding='utf-8')}\n{partial_record.body(head)}", encoding="utf-8")


def _commit(tree: pathlib.Path, name: str, wi: str) -> str:
    (tree / name).write_text(name, encoding="utf-8")
    return git_repository.commit_all(tree, f"{name}\n\nWI: {wi}")


def _failed_merged_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *options: str
) -> tuple[pathlib.Path, dict[str, Any], dict[str, Any], str]:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    worktree = pathlib.Path(record["worktree"])
    base = git_repository.git_output(worktree, "rev-parse", "HEAD")
    _commit(worktree, "own", _WI)
    reviewed = _commit(worktree, "other", _OTHER)
    _record_partial(tmp_path / "notes", _OTHER, reviewed)
    (repo / "upstream").write_text("先行取り込み", encoding="utf-8")
    git_repository.commit_all(repo, "先行取り込み")
    failing = _verify_with([sys.executable, "-c", "raise SystemExit(3)"])
    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed, *failing, *options))
    assert code == 2 and "verification-0" in stderr, stderr
    state = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]
    assert state["phase"] == "verified"
    return repo, record, state, base


@pytest.mark.cpu_limit(3.0, reason="実Gitの取り込み・検証失敗・候補の作り直し・再開の状態列を通す。")
def test_a_new_attempt_accepts_candidate_without_previous_verified_head(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _skip_adoption(monkeypatch)
    repo, record, state, base = _failed_merged_verification(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", base)
    own = _commit(worktree, "own", _WI)
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "main")
    reviewed = git_repository.git_output(worktree, "rev-parse", "HEAD")

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed))

    assert code == 0 and result["phase"] == "finalized", stderr
    assert "git merge-baseが終了1" not in stderr
    git_repository.run_git(repo, "merge-base", "--is-ancestor", own, "HEAD")
    assert (repo / "own").exists() and not (repo / "other").exists()
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert stored["previous_integration"]["new_head"] == state["new_head"]
    assert stored["integration"]["old_head"] == reviewed


@pytest.mark.cpu_limit(3.0, reason="実Gitの取り込み・検証失敗・候補の作り直しで、最終化するWIの成果を外した再開の拒否を通す。")
def test_a_new_attempt_rejects_candidate_dropping_finalized_wi(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, _state, base = _failed_merged_verification(tmp_path, monkeypatch, capsys, "--adopt", _WI)
    worktree = pathlib.Path(record["worktree"])
    target_before = git_repository.git_output(repo, "rev-parse", "HEAD")
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", base)
    _commit(worktree, "other", _OTHER)
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "main")
    reviewed = git_repository.git_output(worktree, "rev-parse", "HEAD")

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed))

    assert code == 2
    assert "採用するWIの成果を前回検証したHEAD" in stderr and _WI in stderr
    assert "`--leave <WI>`" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_before


@pytest.mark.cpu_limit(3.0, reason="実Gitで他レーンの取り込みとレーンの次の作業を作り、採否だけを終える。")
def test_submit_finalizes_a_head_integrated_by_another_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    reviewed = _commit(worktree, "own", _WI)
    git_repository.run_git(repo, "merge", "--quiet", "--no-ff", "--no-edit", reviewed)
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "main")
    current = git_repository.git_output(worktree, "rev-parse", "HEAD")
    target_before = git_repository.git_output(repo, "rev-parse", "HEAD")
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, reviewed))

    assert code == 0 and result["phase"] == "finalized", stderr
    assert result["old_head"] == current != reviewed
    assert "verification-0" not in result["completed"]
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_before


def test_ancestor_check_failure_reports_git_diagnostic_and_next_step(tmp_path: pathlib.Path) -> None:
    tree = git_repository.init_repository(tmp_path / "repo")
    head = _commit(tree, "own", _WI)
    missing = "0" * 40

    with pytest.raises(ValueError, match="祖先判定.*が終了128で失敗した") as restart:
        lane_judgment.accept_restart_from(tree, missing, head, [])
    assert missing in str(restart.value) and "診断なし" not in str(restart.value)
    assert "git cat-file -e <OID>" in str(restart.value)


@pytest.mark.parametrize("change", [None, "added", "moved"])
@pytest.mark.cpu_limit(3.0, reason="実Gitの取り込みを検証で止め、割当の変更後に公開CLIで再開する状態列を通す。")
def test_resume_before_git_integration_follows_the_allocation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str | None
) -> None:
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

    code, result, stderr = _invoke(capsys, *args)
    if change == "moved":
        assert code == 2 and f"- {_WI}（状態 processing）: {head}" in stderr, "割当から外れたWIのコミットは記録なしで入らない"
        _record_partial(notes, _WI, head)
        code, result, stderr = _invoke(capsys, *args)

    target_head = git_repository.git_output(repo, "rev-parse", "HEAD")
    assert code == 0 and result["phase"] == "finalized" and target_head == head, stderr
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    expected = {None: {_WI: "adopt"}, "added": {_WI: "adopt", late: "untouched"}, "moved": {late: "untouched"}}[change]
    assert {row["name"]: row["treatment"] for row in result["input"]["wis"]} == expected
    assert stored.get("treatments", {}) == {name: value for name, value in expected.items() if value != "untouched"}


@pytest.mark.cpu_limit(3.0, reason="実Gitの取り込みを最終化で止め、公開CLIで再開する状態列を通す。")
def test_a_stopped_finalization_is_resumed_by_the_same_command(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    head = _commit(pathlib.Path(record["worktree"]), "feature.txt", _WI)
    marker = tmp_path / "finalization-retried"
    finalize = [sys.executable, "-c", "import pathlib,sys; sys.exit(not pathlib.Path(sys.argv[1]).exists())", str(marker)]
    monkeypatch.setattr(lane_treatments, "commands", lambda *_args: [finalize])
    args = _integration_args(record, repo, head)

    code, stopped, stderr = _invoke(capsys, *args)
    assert code == 2 and stopped["phase"] == "git-integrated", stderr
    assert "同じ`atk lane submit`を再実行する" in stderr

    path, worktree = pathlib.Path(record["record_path"]), pathlib.Path(record["worktree"])
    saved = path.read_text(encoding="utf-8")
    code, checked, stderr = _invoke(capsys, *args, "--check-only")
    assert code == 0 and checked["treatments"] == [f"{_WI}: 採用"], stderr
    following = _integration_args(record, repo, _commit(worktree, "following.txt", _WI), "--check-only")
    code, checked, stderr = _invoke(capsys, *following)
    assert code == 0 and checked["target_contained"], f"入った変更の後に足したコミットも確かめる: {stderr}"
    unassigned = _integration_args(record, repo, _commit(worktree, "unassigned.txt", _OTHER), "--check-only")
    code, _, stderr = _invoke(capsys, *unassigned)
    assert code == 2 and _OTHER in stderr
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", head)
    assert path.read_text(encoding="utf-8") == saved

    marker.touch()
    code, result, stderr = _invoke(capsys, *args)
    assert code == 0 and result["phase"] == "finalized", stderr


def _notes_with_remote(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, str]:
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
    3.0, reason="実Gitの取り込みと、ベアリモートを持つprivate-notesへの採用の保存から、公開CLIで再開する状態列を通す。"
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
        _, status = background_sync._files(notes)
        status.parent.mkdir(parents=True, exist_ok=True)
        status.write_text(
            json.dumps({"state": "failed", "at": 0, "last_fetch": None, "reason": "プッシュ拒否"}), encoding="utf-8"
        )
        code, stopped, stderr = _invoke(capsys, *args)
        assert code == 0 and stopped["phase"] == "finalized", stderr
        assert "state: adopted" in (notes / item).read_text(encoding="utf-8")
        return
    entry = notes / item
    entry.write_text(entry.read_text(encoding="utf-8").replace("state: processing", "state: adopted"), encoding="utf-8")
    git_repository.commit_all(notes, "他の主体の採用")
    git_repository.run_git(notes, "push", "--quiet")
    assert "state: adopted" in (notes / item).read_text(encoding="utf-8")

    code, result, stderr = _invoke(capsys, *args)

    assert code == 0 and result["phase"] == "finalized", stderr
    assert [row["treatment"] for row in result["input"]["wis"]] == ["done"]


@pytest.mark.parametrize("registered", [False, True], ids=["wi-only", "wi-and-lane"])
def test_recorded_partial_result_prevents_adoption_during_restart(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], registered: bool
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    assign_wis(record, _WI, _OTHER)
    tree = pathlib.Path(record["worktree"])
    _commit(tree, "first", _WI)
    head = _commit(tree, "partial", _OTHER)
    notes = tmp_path / "notes"
    entry = wi_entry_files.entry_path(notes, _OTHER, state="processing")
    if registered:
        _record_partial(notes, _OTHER, head)
    else:
        entry.write_bytes(wi_entry_files.entry_path(notes, _WI, state="processing").read_bytes())
        _notes_with_remote(tmp_path)
    key = f"partial-record:{_OTHER}"
    save = lane_records.save

    def interrupt(path: pathlib.Path, data: dict[str, Any]) -> None:
        if key in data.get("integration", {}).get("completed", []):
            raise RuntimeError(key)
        save(path, data)

    with monkeypatch.context() as patch:
        args = _integration_args(record, repo, head, "--continue", _OTHER)
        if registered:
            patch.setattr(lane_treatments, "commands", lambda *_args: [[sys.executable, "-c", "raise SystemExit(1)"]])
            code, _, err = _invoke(capsys, *args)
            assert code == 2, err
        else:
            patch.setattr(lane_records, "save", interrupt)
            with pytest.raises(RuntimeError, match=key):
                _invoke(capsys, *args)
    path = pathlib.Path(record["record_path"])
    before = path.read_bytes()
    stopped = json.loads(before)["integration"]
    assert stopped["phase"] == "git-integrated" and (key in stopped["completed"]) is registered
    saved = entry.read_text(encoding="utf-8")
    assert head in partial_record.heads(saved)
    successor = _commit(tree, "following", _OTHER)
    code, _, err = _invoke(capsys, *_integration_args(record, repo, successor, "--adopt", _OTHER))
    assert code == 2 and _OTHER in err and "扱いを変えられない" in err, err
    assert entry.read_text(encoding="utf-8") == saved
    assert path.read_bytes() == before and git_repository.git_output(repo, "rev-parse", "HEAD") == head
