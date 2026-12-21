"""延期adoptの確定と、戻ったWIの選定をローカルGitで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import json
import pathlib
from functools import partial

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane, lane_activity, lane_deferred
from agent_toolkit._atk.loop import judgment, snapshot
from agent_toolkit._atk.wi import deferred_merge, frontmatter, lease, readiness, sync
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_selection, _plan_operation
from agent_toolkit._testing.lane_support import _create, _invoke

_WI = "20261023-000000-001.md"
_OTHER = "20261023-000000-002.md"
_BRANCH = "fix/observed"
_WAIT = "2096-01-02T12:00:00+09:00"
_FUTURE = datetime.datetime.fromisoformat(_WAIT)
_LATE = "2096-01-02T11:00:00+00:00"


def _test_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "isolated-observation-owner")


def _own(text: str, *, kind: lease.Kind = lease.Kind.CONVERSATION) -> str:
    parsed = frontmatter.parse_frontmatter(text)
    assert parsed is not None
    data, body = parsed
    data[lease.KEY] = lease.Owner(
        "snapshot-owner",
        lease.host_name(),
        kind,
        "isolated-observation-owner",
        None,
        datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC),
    ).to_frontmatter()
    return frontmatter.serialize_frontmatter(data, body)


def _context(notes: pathlib.Path, head: str) -> tuple[lane_deferred.ObservationFinalization, dict[str, str]]:
    receipts: dict[str, str] = {}
    return lane_deferred.ObservationFinalization(
        "github.com/example/repo",
        head,
        "main",
        lane_deferred.freeze_observation_intents(notes, {_WI: head}),
        "local-test-operation",
        receipts,
        False,
    ), receipts


def _wi(capsys: pytest.CaptureFixture[str], home: pathlib.Path, *args: str) -> str:
    with pytest.raises(SystemExit) as ended:
        atk.main(["wi", *args], home=home)
    output = capsys.readouterr()
    assert ended.value.code == 0, output.err
    return output.out


def _listed(capsys: pytest.CaptureFixture[str], home: pathlib.Path, *args: str) -> set[str]:
    return {
        json.loads(line)["filename"]
        for line in _wi(
            capsys, home, "list", "--jsonl", "--skip-pull", f"--target-repo={home / 'repo'}", "--state=processable", *args
        ).splitlines()
    }


def _queue(notes: pathlib.Path, now: datetime.datetime) -> snapshot.QueueSummary:
    queue = snapshot.scan_queue(notes, now.timestamp(), snapshot.scan_entries(notes))
    assert queue is not None
    return queue


def _unassigned(queue: snapshot.QueueSummary) -> int:
    return sum(row["divisions"]["未割当"] for row in queue["repositories"] or [])


@pytest.mark.parametrize(
    ("selected", "interruption", "already_integrated"),
    [
        (True, None, False),
        (False, None, False),
        (False, "before-save", False),
        (False, "after-commit", False),
        (False, None, True),
    ],
)
def test_finalize_observation_before_both_handoffs(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    selected: bool,
    interruption: str | None,
    already_integrated: bool,
) -> None:
    selection: pathlib.Path | None = None
    if selected:
        repo, selection, record = _create(tmp_path, monkeypatch, capsys)
        _integration_selection(selection, monkeypatch, repo)
    else:
        repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
        _integration_selection(tmp_path / "unused-selection.yaml", monkeypatch, repo)
        monkeypatch.setenv(lane.SESSION_ENV, "lane-test-session")
        code, record, stderr = _invoke(
            capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--wi", _WI
        )
        assert code == 0, stderr
    _test_owner(monkeypatch)
    monkeypatch.setattr(judgment, "lane_wis", dict)
    monkeypatch.setattr(lane_activity, "process_activity", lambda _tree: None)
    notes = tmp_path / "notes"
    wi_path = wi_entry_files.entry_path(notes, _WI)
    later = wi_entry_files.entry_path(notes, _OTHER)
    front = wi_path.read_text(encoding="utf-8").replace(
        "source: test\n",
        f"source: test\nmerge_branch: {_BRANCH}\nmerge_local_verification: passed\nmerge_ci_workflow: CI\n",
    )
    wi_path.write_text(_own(front), encoding="utf-8")
    later.write_text(front.replace(_BRANCH, "fix/not-integrated"), encoding="utf-8")
    work = pathlib.Path(record["worktree"])
    (work / "observed.txt").write_text("済\n", encoding="utf-8")
    head = git_repository.commit_all(work, f"延期成果\n\nWI: {_WI}")
    if not already_integrated:
        git_repository.run_git(work, "branch", _BRANCH, head)
    wi_entry_files.append_observation_resume(notes, _WI, head)
    with wi_path.open("a", encoding="utf-8") as output:
        output.write(f"- 観測できる最も早い時刻: {_WAIT}\n")
    parsed_before = frontmatter.parse_frontmatter(wi_path.read_text(encoding="utf-8"))
    assert parsed_before is not None
    if interruption == "after-commit":
        bare = git_repository.init_bare_repository(tmp_path / "notes.git")
        git_repository.init_repository(notes, initial_branch="main", origin=str(bare), commit_message="初回")
        git_repository.run_git(notes, "push", "-u", "origin", "main")
    else:
        git_repository.init_repository(notes, initial_branch="main", commit_message="初回")
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps({"plans": [], "wis": [{"name": _WI, "commands": []}], "processed_wis": []}), encoding="utf-8"
    )
    before = _FUTURE - datetime.timedelta(seconds=1)
    assert _queue(notes, before)["merge"] == {"processing": 2, "ready": 0, "hold": 0}

    args = _integration_args(record, repo, manifest, head)
    if already_integrated:
        git_repository.run_git(repo, "merge", "--ff-only", head)
        args = (*args, "--no-merge")
    if interruption is not None:
        original_finalize = lane_deferred.finalize_observation_metadata

        def interrupt(*actual_args, now, record_receipts):
            def before_save(outputs):
                record_receipts(outputs)
                if interruption == "before-save":
                    raise ValueError("保存が中断した")

            original_finalize(*actual_args, now=now, record_receipts=before_save)
            raise ValueError("保存が中断した")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(lane_deferred, "finalize_observation_metadata", interrupt)
            code, _, error = _invoke(capsys, *args)
        assert code == 2 and "保存が中断した" in error
        phase = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]
        assert phase["phase"] == "git-integrated"
        assert "deferred-owner-transfer" not in phase["completed"] and "deferred-observation-metadata" not in phase["completed"]
        assert phase["deferred_observations"]["receipts"]
        if interruption == "after-commit":
            assert "merge_branch:" not in wi_path.read_text(encoding="utf-8")
        else:
            assert f"merge_branch: {_BRANCH}" in wi_path.read_text(encoding="utf-8")

    code, result, error = _invoke(capsys, *args)
    assert code == 0 and result["phase"] == "finalized", error
    assert result["results"]["deferred-observation-metadata"]["removed_merge_branches"] == {_WI: _BRANCH}
    parsed_after = frontmatter.parse_frontmatter(wi_path.read_text(encoding="utf-8"))
    assert parsed_after is not None
    assert parsed_after[1] == parsed_before[1]
    assert {"merge_branch", "merge_local_verification", "merge_ci_workflow"}.isdisjoint(parsed_after[0])
    assert parsed_after[0]["state"] == "processing"
    assert parsed_after[0]["cooldown_until"] == _WAIT
    assert _queue(notes, before)["merge"] == {"processing": 1, "ready": 0, "hold": 0}

    if selection is not None:
        _plan_operation(
            capsys,
            "pick-wi-check",
            str(selection),
            "--handoff-observation",
            _WI,
            "--work-dir",
            str(repo),
            "--output",
            str(selection),
        )
    else:
        code, _, error = _invoke(capsys, "delete", "--record", record["record_path"], "--handoff-observation", _WI)
        assert code == 0, error
    assert frontmatter.parse_frontmatter(wi_path.read_text(encoding="utf-8")) == parsed_after

    _wi(capsys, tmp_path, "return-to-inbox", _WI, "--target-repo=github.com/test/repo")
    _wi(capsys, tmp_path, "return-to-inbox", _OTHER, "--target-repo=github.com/test/repo")
    assert _listed(capsys, tmp_path, "--merge-branch", "yes") == {_OTHER}
    assert _listed(capsys, tmp_path, "--selection-candidates") == {_OTHER}
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({str(repo): {"edit": "allow", "path": str(repo), "process_loop": True}})
    )
    assert _unassigned(_queue(notes, before)) == 1
    assert _unassigned(_queue(notes, _FUTURE)) == 2
    assert _queue(notes, _FUTURE)["merge"] == {"processing": 0, "ready": 1, "hold": 0}
    monkeypatch.setattr(readiness, "calculate_readiness", partial(readiness.calculate_readiness, now=_FUTURE))
    assert _listed(capsys, tmp_path, "--selection-candidates") == {_WI, _OTHER}


@pytest.mark.parametrize(
    ("time_lines", "existing", "expected"),
    [
        ([f"- 観測できる最も早い時刻: {_WAIT}"], None, _WAIT),
        ([f"- 観測できる最も早い時刻: {_WAIT}"], _LATE, _LATE),
        (["- 観測できる最も早い時刻: 不明"], None, None),
        (["- 観測できる最も早い時刻: 2000-01-01T00:00:00+00:00"], None, None),
        (["- 観測できる最も早い時刻: 2096-01-01T00:00:00"], None, None),
        ([f"- 観測できる最も早い時刻: {_WAIT}"] * 2, None, None),
    ],
)
def test_finalize_uses_latest_unambiguous_future_only(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, time_lines: list[str], existing: str | None, expected: str | None
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="分岐点")
    head = git_repository.commit_all(repo, "実装")
    git_repository.run_git(repo, "branch", _BRANCH, head)
    notes = tmp_path / "notes"
    wi_entry_files.write_awi(notes, _WI, state="processing", target_repo="github.com/example/repo", cooldown_until=existing)
    path = wi_entry_files.entry_path(notes, _WI)
    text = path.read_text(encoding="utf-8").replace("---\n", f"---\nmerge_branch: {_BRANCH}\n", 1)
    if existing is not None:
        text = text.replace("cooldown_until: ", "cooldown_reason: 別の理由\ncooldown_until: ", 1)
    _test_owner(monkeypatch)
    path.write_text(_own(text), encoding="utf-8")
    wi_entry_files.append_observation_resume(notes, _WI, head)
    with path.open("a", encoding="utf-8") as output:
        output.write(f"- 観測できる最も早い時刻: {_WAIT}\n")
    wi_entry_files.append_observation_resume(notes, _WI, head)
    with path.open("a", encoding="utf-8") as output:
        output.write("\n".join(time_lines) + "\n")
    git_repository.init_repository(notes, initial_branch="main", commit_message="初回")
    metadata, receipts = _context(notes, head)
    now = datetime.datetime(2095, 12, 31, tzinfo=datetime.UTC)
    assert lane_deferred.finalize_observation_metadata(notes, repo, metadata, now=now, record_receipts=receipts.update) == {
        _WI: _BRANCH
    }
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None and parsed[0].get("cooldown_until") == expected
    if existing is not None:
        assert parsed[0]["cooldown_reason"] == "別の理由"
    after = git_repository.git_output(notes, "rev-parse", "HEAD")
    assert lane_deferred.finalize_observation_metadata(notes, repo, metadata, now=now, record_receipts=receipts.update) == {
        _WI: _BRANCH
    }
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == after


@pytest.mark.parametrize(
    ("competing_update", "before_sync"), [("new-branch", True), ("new-branch", False), ("new-record", False)]
)
def test_concurrent_notes_update_invalidates_old_observation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, competing_update: str, *, before_sync: bool
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="分岐点")
    head = git_repository.commit_all(repo, "統合済み")
    git_repository.run_git(repo, "branch", _BRANCH, head)
    notes = tmp_path / "notes"
    wi_entry_files.write_awi(notes, _WI, state="processing", target_repo="github.com/example/repo")
    path = wi_entry_files.entry_path(notes, _WI)
    initial = path.read_text(encoding="utf-8").replace("---\n", f"---\nmerge_branch: {_BRANCH}\n", 1)
    _test_owner(monkeypatch)
    path.write_text(_own(initial), encoding="utf-8")
    wi_entry_files.append_observation_resume(notes, _WI, head)
    original = path.read_bytes()
    bare = git_repository.init_bare_repository(tmp_path / "notes.git")
    git_repository.init_repository(notes, initial_branch="main", origin=str(bare), commit_message="初回")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    other = tmp_path / "other"
    git_repository.run_git(tmp_path, "clone", str(bare), str(other))
    relative = path.relative_to(notes)
    competing = other / relative
    if competing_update == "new-branch":
        git_repository.run_git(repo, "branch", "fix/reassigned", head)
        competing.write_text(competing.read_text(encoding="utf-8").replace(_BRANCH, "fix/reassigned"), encoding="utf-8")
    else:
        with competing.open("a", encoding="utf-8") as output:
            output.write("\n## 反映後の観測の再開記録\n\n- 再開区分: 再実装へ戻す\n")
    new_head = git_repository.commit_all(other, "観測の前提が変化")
    commit = sync.Mutation.commit_guarded

    def competing_save(self, message, paths, verify_upstream):
        git_repository.run_git(other, "push")
        commit(self, message, paths, verify_upstream)

    metadata, receipts = _context(notes, head)
    now = datetime.datetime(2095, 12, 31, tzinfo=datetime.UTC)
    if before_sync:
        git_repository.run_git(other, "push")
    else:
        with monkeypatch.context() as during:
            during.setattr(sync.Mutation, "commit_guarded", competing_save)
            with pytest.raises(ValueError, match="延期adoptの原本が変わった"):
                lane_deferred.finalize_observation_metadata(notes, repo, metadata, now=now, record_receipts=receipts.update)
        assert path.read_bytes() == original
    assert git_repository.git_output(other, "ls-remote", "origin", "main").split()[0] == new_head
    assert not lane_deferred.finalize_observation_metadata(notes, repo, metadata, now=now, record_receipts=receipts.update)
    assert path.read_bytes() == competing.read_bytes()


@pytest.mark.parametrize(
    "proof", ["exact-transfer", "no-owner", "changed-branch", "new-owner", "transfer-with-branch-edit", "second-transfer"]
)
def test_replay_old_finalization_only_with_original_owned_observation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], proof: str
) -> None:
    repo, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, repo)
    notes = tmp_path / "notes"
    wi_path = wi_entry_files.entry_path(notes, _WI)
    source = wi_path.read_text(encoding="utf-8").replace("source: test\n", f"source: test\nmerge_branch: {_BRANCH}\n")
    if proof != "no-owner":
        wi_path.write_text(_own(source, kind=lease.Kind.DELEGATE), encoding="utf-8")
    else:
        wi_path.write_text(source, encoding="utf-8")
    _test_owner(monkeypatch)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "original-approver")
    work = pathlib.Path(record["worktree"])
    head = git_repository.commit_all(work, f"延期成果\n\nWI: {_WI}")
    git_repository.run_git(work, "branch", _BRANCH, head)
    wi_entry_files.append_observation_resume(notes, _WI, head)
    wi_path.write_text(wi_path.read_text(encoding="utf-8") + f"- 観測できる最も早い時刻: {_WAIT}\n", encoding="utf-8")
    git_repository.init_repository(notes, initial_branch="main", commit_message="初回")
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps({"plans": [], "wis": [{"name": _WI, "commands": []}], "processed_wis": []}), encoding="utf-8"
    )
    args = _integration_args(record, repo, manifest, head)
    transfer = lease.transfer_deferred_owners

    def delayed_transfer(*actual_args, now, **kwargs):
        return transfer(*actual_args, now=now + datetime.timedelta(seconds=5), **kwargs)

    with monkeypatch.context() as legacy:
        legacy.setattr(lease, "transfer_deferred_owners", delayed_transfer)
        legacy.setattr("agent_toolkit._atk.lane_integration._freeze_observations", lambda *_a, **_kw: None)
        legacy.setattr("agent_toolkit._atk.lane_integration._finalize_observations", lambda *_a, **_kw: None)
        code, result, stderr = _invoke(capsys, *args)
    assert code == 0 and result["phase"] == "finalized", stderr
    assert "deferred_observations" not in result and "deferred-observation-metadata" not in result["completed"]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "original-approver")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION")
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION")

    if proof == "changed-branch":
        git_repository.run_git(work, "branch", "fix/reassigned", head)
        newer = wi_path.read_text(encoding="utf-8").replace(_BRANCH, "fix/reassigned")
        wi_path.write_text(newer, encoding="utf-8")
        git_repository.commit_all(notes, "新しいマージ指定")
    if proof == "transfer-with-branch-edit":
        git_repository.run_git(work, "branch", "fix/reassigned", head)
        newer = wi_path.read_text(encoding="utf-8").replace(_BRANCH, "fix/reassigned")
        wi_path.write_text(newer, encoding="utf-8")
        git_repository.run_git(notes, "add", "--", str(wi_path))
        git_repository.run_git(notes, "commit", "--amend", "--no-edit")
    if proof == "second-transfer":
        wi_path.write_text(_own(wi_path.read_text(encoding="utf-8"), kind=lease.Kind.DELEGATE), encoding="utf-8")
        git_repository.commit_all(notes, "別の着手")
        assert lease.transfer_deferred_owners(notes, [_WI], now=datetime.datetime.now(datetime.UTC)) == (_WI,)
    if proof == "new-owner":
        parsed = frontmatter.parse_frontmatter(wi_path.read_text(encoding="utf-8"))
        assert parsed is not None
        data, body = parsed
        data[lease.KEY]["id"] = "reassigned-owner"
        wi_path.write_text(frontmatter.serialize_frontmatter(data, body), encoding="utf-8")
        git_repository.commit_all(notes, "再着手")

    before = frontmatter.parse_frontmatter(wi_path.read_text(encoding="utf-8"))
    assert before is not None
    refs = git_repository.git_output(repo, "show-ref")
    code, replay, stderr = _invoke(capsys, *args)
    assert code == 0 and replay["phase"] == "finalized", stderr
    after = frontmatter.parse_frontmatter(wi_path.read_text(encoding="utf-8"))
    assert after is not None
    if proof == "exact-transfer":
        assert replay["results"]["deferred-observation-metadata"]["removed_merge_branches"] == {_WI: _BRANCH}
        assert "merge_branch" not in after[0] and after[0]["cooldown_until"] == _WAIT
        assert before[0][lease.KEY] == after[0][lease.KEY]
    else:
        assert before == after
    assert git_repository.git_output(repo, "show-ref") == refs
    notes_head = git_repository.git_output(notes, "rev-parse", "HEAD")
    code, again, stderr = _invoke(capsys, *args)
    assert code == 0 and again == replay, stderr
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == notes_head


def test_selection_and_new_allocation_recheck_deleted_merge_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="統合済みの実装")
    selected = tmp_path / "selection.yaml"
    _integration_selection(selected, monkeypatch, repo)
    _test_owner(monkeypatch)
    head = git_repository.run_git(repo, "rev-parse", "HEAD").stdout.strip()
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", head)
    git_repository.run_git(repo, "branch", "--set-upstream-to", "origin/main", "main")
    notes = tmp_path / "notes"
    wi = wi_entry_files.entry_path(notes, _WI)
    wi.write_text(
        _own(wi.read_text(encoding="utf-8").replace("source: test", f"source: test\nmerge_branch: {_BRANCH}")), encoding="utf-8"
    )
    wi_entry_files.append_observation_resume(notes, _WI, head)
    original = wi.read_bytes()
    git_repository.init_repository(notes, initial_branch="main", commit_message="観測待ち")
    assert _WI not in _listed(capsys, tmp_path, "--selection-candidates")
    code, _record, error = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--selection-file", str(selected)
    )
    assert code != 0 and "統合済みで観測だけが残る" in error
    assert wi.read_bytes() == original
    git_repository.run_git(repo, "update-ref", f"refs/remotes/origin/{_BRANCH}", head)
    assert _WI in _listed(capsys, tmp_path, "--selection-candidates")
    code, _record, error = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--selection-file", str(selected)
    )
    assert code == 0, error


def test_missing_promisor_commit_stays_a_candidate_without_lazy_fetch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="手元の実装")
    _integration_selection(tmp_path / "selection.yaml", monkeypatch, repo)
    local = git_repository.run_git(repo, "rev-parse", "HEAD").stdout.strip()
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", local)
    git_repository.run_git(repo, "branch", "--set-upstream-to", "origin/main", "main")
    provider = git_repository.init_repository(tmp_path / "provider", initial_branch="main", commit_message="リモートだけの実装")
    missing = git_repository.run_git(provider, "rev-parse", "HEAD").stdout.strip()
    git_repository.run_git(provider, "config", "uploadpack.allowFilter", "true")
    git_repository.run_git(repo, "remote", "add", "cache", provider.as_uri())
    git_repository.run_git(repo, "config", "remote.cache.promisor", "true")
    git_repository.run_git(repo, "config", "remote.cache.partialclonefilter", "blob:none")
    notes = tmp_path / "notes"
    wi = wi_entry_files.entry_path(notes, _WI)
    wi.write_text(
        _own(wi.read_text(encoding="utf-8").replace("source: test", f"source: test\nmerge_branch: {_BRANCH}")), encoding="utf-8"
    )
    wi_entry_files.append_observation_resume(notes, _WI, missing)
    git_repository.init_repository(notes, initial_branch="main", commit_message="観測待ち")
    objects = repo / ".git" / "objects"
    before = {path.relative_to(objects): path.read_bytes() for path in objects.rglob("*") if path.is_file()}
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    assert _WI in _listed(capsys, tmp_path, "--selection-candidates")
    assert before == {path.relative_to(objects): path.read_bytes() for path in objects.rglob("*") if path.is_file()}
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert not any("fetch" in row.get("argv", []) for row in events)


@pytest.mark.parametrize("view", ["replace", "grafts"])
def test_observation_uses_committed_parentage(tmp_path: pathlib.Path, view: str) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="分岐点")
    base = git_repository.run_git(repo, "rev-parse", "HEAD").stdout.strip()
    git_repository.run_git(repo, "switch", "-c", "side")
    separate = git_repository.commit_all(repo, "別系統")
    git_repository.run_git(repo, "switch", "main")
    main = git_repository.commit_all(repo, "統合先")
    if view == "replace":
        git_repository.run_git(repo, "replace", "--graft", main, base, separate)
    else:
        (repo / ".git" / "info" / "grafts").write_text(f"{main} {base} {separate}\n", encoding="ascii")
        git_repository.run_git(repo, "config", "advice.graftFileDeprecated", "false")
    git_repository.run_git(repo, "merge-base", "--is-ancestor", separate, main)
    assert not deferred_merge.integrated(repo, separate, _BRANCH, "main", main)
    assert deferred_merge.integrated(repo, base, _BRANCH, "main", main)
