"""他会話リース（別ホスト・同一ホスト）の分離・縮小・回収・所有判定と、
手動統合後の公開前検査整合を検証する。  pyfltr: allow-comment
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import (
    lane,
    lane_activity,
    lane_publication,
    lane_records,
    place,
)
from agent_toolkit._atk.loop import snapshot as loop_snapshot
from agent_toolkit._atk.wi import lease as wi_lease
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import _integration_args
from agent_toolkit._testing.lane_support import _invoke

_WI_A = "20261216-100000-001.md"
_WI_B = "20261216-100000-002.md"
_LANE = "lane-20261216-100000-001"

pytestmark = pytest.mark.cpu_limit(3.0, reason="実Gitの隔離レーンで別ホスト・同一ホストのリース保護と縮小・統合を検証する。")


def _repo(tmp_path: pathlib.Path, *, with_origin: bool = False) -> pathlib.Path:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    if with_origin:
        head = git_repository.git_output(repo, "rev-parse", "HEAD")
        git_repository.run_git(repo, "remote", "add", "origin", "https://github.com/ak110/dotfiles.git")
        git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", head)
    return repo


def _mock_leases(monkeypatch: pytest.MonkeyPatch, holders: dict[str, tuple[str, str]]) -> None:
    """WI名 -> (session, host) のリース表へ差し替える。  pyfltr: allow-comment"""
    now = datetime.datetime.now(datetime.UTC)

    def current(_notes: pathlib.Path, names: Any) -> dict[str, wi_lease.Holder]:
        return {
            name: wi_lease.Owner(f"lease-{name}", host, wi_lease.Kind.DELEGATE, session, None, now)
            for name in names
            if name in holders
            for session, host in (holders[name],)
        }

    monkeypatch.setattr(wi_lease, "current_leases", current)
    monkeypatch.setattr(wi_lease, "held", lambda _session, _notes: {})


def _create_lane(capsys: pytest.CaptureFixture[str], repo: pathlib.Path, *extra: str) -> tuple[int, Any, str]:
    return _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, *extra)


def _setup_two_wi_lane(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    with_origin: bool = False,
) -> tuple[pathlib.Path, dict[str, Any]]:
    monkeypatch.setenv(lane.SESSION_ENV, "owner-session")
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_args, **_kwargs: 4)
    monkeypatch.setattr(lane_activity, "released_delegate_leftovers", lambda _worktree: [])
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)
    repo = _repo(tmp_path, with_origin=with_origin)
    code, created, stderr = _create_lane(capsys, repo, "--wi", _WI_A, "--wi", _WI_B)
    assert code == 0, stderr
    return repo, created


@pytest.mark.parametrize("phase", [None, "finalized"])
def test_remote_host_lease_allows_normal_shrink_and_guides_integrate(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str | None,
) -> None:
    """完成条件1: 別ホストリース中の通常縮小と統合時の終了2案内を検証する。  pyfltr: allow-comment"""
    repo, created = _setup_two_wi_lane(tmp_path, monkeypatch, capsys, with_origin=True)
    worktree = pathlib.Path(created["worktree"])
    record_path = pathlib.Path(created["record_path"])
    notes = tmp_path / "notes"
    wi_entry_files.entry_path(notes, _WI_A).write_text(
        "---\ntarget_repo: github.com/ak110/dotfiles\ntype: awi\nstate: processing\n---\n\n# A\n", encoding="utf-8"
    )
    wi_entry_files.entry_path(notes, _WI_B).write_text(
        "---\ntarget_repo: github.com/ak110/dotfiles\ntype: awi\nstate: processing\n---\n\n# B\n", encoding="utf-8"
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(lane_records.private_notes, "default_private_notes", lambda *_a, **_k: notes)

    if phase == "finalized":
        # 未送信の最終化記録を持ち、かつ未統合コミットが先行している状態を再現する。  # pyfltr: allow-comment
        (worktree / "prev.txt").write_text("前回成果\n", encoding="utf-8")
        prev_head = git_repository.commit_all(worktree, f"前回成果\n\nWI: {_WI_A}")
        base_before = git_repository.git_output(repo, "rev-parse", "main")
        git_repository.run_git(repo, "merge", "--ff-only", prev_head)
        rec = json.loads(record_path.read_text(encoding="utf-8"))
        rec["processed_wis"] = [_WI_A]
        rec["integration"] = {
            "input_digest": "prev-digest",
            "phase": "finalized",
            "new_head": prev_head,
            "integrated_head": prev_head,
            "verified_base": base_before,
            "input": {
                "reviewed_head": prev_head,
                "target": str(repo),
                "branch": "main",
                "no_merge": False,
                "manifest": {
                    "plans": [],
                    "wis": [{"name": _WI_A, "commands": [["atk", "wi", "adopt", _WI_A]]}, {"name": _WI_B, "commands": []}],
                    "processed_wis": [_WI_A],
                    "verification": [],
                },
            },
        }
        lane_records.save(record_path, rec)

    (worktree / "feature.txt").write_text("今回の成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, f"今回の成果\n\nWI: {_WI_A}")
    wi_entry_files.append_observation_resume(notes, _WI_A, head)

    local_host = wi_lease.host_name()
    _mock_leases(monkeypatch, {_WI_A: ("owner-session", local_host), _WI_B: ("remote-session", "other-host")})

    # 外さずに統合（--check-only、--force --reason含む）すると終了2で縮小手順を案内する。  # pyfltr: allow-comment
    manifest_both = tmp_path / "manifest-both.json"
    manifest_both.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [{"name": _WI_A, "commands": []}, {"name": _WI_B, "commands": []}],
                "processed_wis": [_WI_A],
                "verification": [],
            }
        ),
        encoding="utf-8",
    )
    for extra in (("--check-only",), ("--check-only", "--force", "--reason", "test")):
        code, _res, stderr = _invoke(capsys, *_integration_args(created, repo, manifest_both, head), *extra)
        assert code == 2, stderr
        assert "別の会話が所有して処理中" in stderr
        assert "atk lane create" in stderr and "--wi" in stderr

    # 別ホストリースWIを通常のcreate --wi <残り> でbranchを動かさずに外せる。  # pyfltr: allow-comment
    code, shrunk, stderr = _create_lane(capsys, repo, "--wi", _WI_A)
    assert code == 0 and shrunk["reused"] is True, stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD") == head
    saved = json.loads(record_path.read_text(encoding="utf-8"))
    assert saved["wis"] == [_WI_A]

    # 外した後は残りのWIを統合できる。  # pyfltr: allow-comment
    manifest_a = tmp_path / "manifest-a.json"
    manifest_a.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [{"name": _WI_A, "commands": []}],
                "processed_wis": [_WI_A],
                "verification": [],
            }
        ),
        encoding="utf-8",
    )
    code, integrated, stderr = _invoke(capsys, *_integration_args(created, repo, manifest_a, head))
    assert code == 0 and integrated["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("flag", ["--discard", "--force"])
def test_all_remote_host_leases_can_be_deleted_with_discard_or_force_but_kept_normally(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    """完成条件2: 別ホスト全WIリース時のdelete --discard/--force回収と通常delete保持を検証する。  pyfltr: allow-comment"""
    _repo_path, created = _setup_two_wi_lane(tmp_path, monkeypatch, capsys)
    _mock_leases(monkeypatch, {_WI_A: ("remote-1", "other-host"), _WI_B: ("remote-2", "other-host")})

    code, kept, _stderr = _invoke(capsys, "delete", "--lane", _LANE)
    assert code == 1 and "割当のWIが処理中" in kept["retained"][0]["reason"]

    code, deleted, stderr = _invoke(capsys, "delete", "--lane", _LANE, flag)
    assert code == 0 and deleted["removed"] == [_LANE], stderr
    assert not pathlib.Path(created["record_path"]).exists()


@pytest.mark.parametrize("phase", [None, "finalized"])
def test_local_host_foreign_lease_requires_force_and_idle_worktree_to_shrink(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str | None,
) -> None:
    """完成条件3: 同一ホスト他会話リース時の保護と稼働なし--force縮小を検証する。  pyfltr: allow-comment"""
    repo, created = _setup_two_wi_lane(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(created["worktree"])
    record_path = pathlib.Path(created["record_path"])
    if phase == "finalized":
        (worktree / "prev.txt").write_text("成果\n", encoding="utf-8")
        prev_head = git_repository.commit_all(worktree, "成果")
        git_repository.run_git(repo, "merge", "--ff-only", prev_head)
        rec = json.loads(record_path.read_text(encoding="utf-8"))
        rec["processed_wis"] = [_WI_A]
        rec["integration"] = {"phase": "finalized", "new_head": prev_head, "integrated_head": prev_head}
        lane_records.save(record_path, rec)
    (worktree / "next.txt").write_text("作業中\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "作業中")

    local_host = wi_lease.host_name()
    _mock_leases(monkeypatch, {_WI_A: ("owner-session", local_host), _WI_B: ("other-local-session", local_host)})

    # 通常の縮小・discard・force deleteはいずれも拒否する。  # pyfltr: allow-comment
    code, _res, stderr = _create_lane(capsys, repo, "--wi", _WI_A)
    assert code == 2 and "--force" in stderr
    code, kept, _stderr = _invoke(capsys, "delete", "--lane", _LANE, "--discard")
    assert code == 1 and "別の会話が所有して処理中" in kept["retained"][0]["reason"]
    code, kept_f, _stderr = _invoke(capsys, "delete", "--lane", _LANE, "--force")
    assert code == 1 and "別の会話が所有して処理中" in kept_f["retained"][0]["reason"]

    # 新--wiに他会話リースが残る場合は--forceでも拒否する。  # pyfltr: allow-comment
    code, _res, stderr = _create_lane(capsys, repo, "--wi", _WI_B, "--force")
    assert code == 2 and "別の会話が所有するWIが残る" in stderr

    # 作業ツリーが稼働中なら--force縮小も拒否する。  # pyfltr: allow-comment
    monkeypatch.setattr(lane_activity, "worktree_activity", lambda *_a, **_k: "別の担当が稼働中")
    code, _res, stderr = _create_lane(capsys, repo, "--wi", _WI_A, "--force", "--reason", "縮小理由")
    assert code == 2 and "稼働中" in stderr

    # 稼働がなければ--force --reasonでbranchを動かさずに外せる。  # pyfltr: allow-comment
    monkeypatch.setattr(lane_activity, "worktree_activity", lambda *_a, **_k: None)
    code, shrunk, stderr = _create_lane(capsys, repo, "--wi", _WI_A, "--force", "--reason", "縮小理由")
    assert code == 0 and shrunk["reused"] is True, stderr
    assert "縮小理由" in stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD") == head
    assert json.loads(record_path.read_text(encoding="utf-8"))["wis"] == [_WI_A]


@pytest.mark.parametrize("phase", ["prepared", "merging", "verified", "git-integrated"])
def test_shrink_rejected_during_unfinished_integration(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str,
) -> None:
    """統合途中のレーンからは別ホストリースでも縮小できない。  pyfltr: allow-comment"""
    repo, created = _setup_two_wi_lane(tmp_path, monkeypatch, capsys)
    record_path = pathlib.Path(created["record_path"])
    rec = json.loads(record_path.read_text(encoding="utf-8"))
    rec["integration"] = {"phase": phase}
    lane_records.save(record_path, rec)
    _mock_leases(monkeypatch, {_WI_A: ("owner-session", wi_lease.host_name()), _WI_B: ("remote", "other-host")})

    code, _res, stderr = _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, "--wi", _WI_A)
    assert code == 2 and f"統合の途中（{phase}）" in stderr


def test_ownership_and_snapshot_ignore_remote_host_leases(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """別ホストが一部・全WIをリースしてもlane_wi_ownershipとsnapshotの所有判定から外れない。  pyfltr: allow-comment"""
    _repo_path, created = _setup_two_wi_lane(tmp_path, monkeypatch, capsys)
    record = json.loads(pathlib.Path(created["record_path"]).read_text(encoding="utf-8"))
    callers = frozenset({"owner-session"})
    local_host = wi_lease.host_name()

    _mock_leases(monkeypatch, {_WI_A: ("owner-session", local_host), _WI_B: ("remote", "other-host")})
    assert lane_records.lane_wi_ownership(record, callers)[0] == "owned"
    assert lane_records.owned_lane_wis(record, callers) == [_WI_A, _WI_B]

    _mock_leases(monkeypatch, {_WI_A: ("remote-1", "other-host"), _WI_B: ("remote-2", "other-host")})
    assert lane_records.lane_wi_ownership(record, callers)[0] == "owned"
    assert lane_records.owned_lane_wis(record, callers) == [_WI_A, _WI_B]
    assert loop_snapshot._active_wis({**record, "integration": {"phase": "prepared"}}, callers, set()) == [_WI_A, _WI_B]

    _mock_leases(monkeypatch, {_WI_A: ("other-local", local_host)})
    assert lane_records.lane_wi_ownership(record, callers)[0] == "foreign"
    assert lane_records.owned_lane_wis(record, callers) is None
    assert loop_snapshot._active_wis({**record, "integration": {"phase": "prepared"}}, callers, set()) is None


def test_manual_integration_report_force_passes_check_lane_publication(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """完成条件4: 手作業統合後のlane report --forceでcheck-lane-publicationが通ることを検証する。  pyfltr: allow-comment"""
    repo, created = _setup_two_wi_lane(tmp_path, monkeypatch, capsys, with_origin=True)
    base_oid = git_repository.git_output(repo, "rev-parse", "refs/remotes/origin/main")
    worktree = pathlib.Path(created["worktree"])
    record_path = pathlib.Path(created["record_path"])

    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="notes init")
    wi_entry_files.entry_path(notes, _WI_A, state="adopted").write_text(
        "---\ntarget_repo: github.com/ak110/dotfiles\ntype: awi\nstate: adopted\n---\n\n# A\n",
        encoding="utf-8",
    )
    wi_entry_files.entry_path(notes, _WI_B, state="inbox").write_text(
        "---\ntarget_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox\n---\n\n# B\n",
        encoding="utf-8",
    )
    git_repository.commit_all(notes, "add wis")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(lane_publication.locations, "private_notes_root", lambda: notes)

    (worktree / "manual.txt").write_text("手作業統合\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, f"手作業統合\n\nWI: {_WI_A}")
    git_repository.run_git(repo, "merge", "--ff-only", head)

    report_file = tmp_path / "integrated-report.json"
    report_file.write_text(
        json.dumps(
            {
                "lane_id": _LANE,
                "phase": "integrated",
                "head": head,
                "summary": "手作業統合の報告",
                "plan_files": [],
                "integrated_head": head,
                "wis": [_WI_A],
                "uwi_drafts": [],
                "outcome": {
                    "plans": [],
                    "adopted": [_WI_A],
                    "rejected": [],
                    "deferred": [],
                    "agent_docs": [],
                    "agent_docs_total": [],
                },
            }
        ),
        encoding="utf-8",
    )
    code, _res, stderr = _invoke(
        capsys, "report", "--record", str(record_path), "--file", str(report_file), "--force", "--reason", "手動統合"
    )
    assert code == 0, stderr

    saved = json.loads(record_path.read_text(encoding="utf-8"))
    assert saved["integration"]["phase"] == "finalized"
    assert saved["integration"]["verified_base"] == base_oid
    assert saved["integration"]["input"]["target"] == str(repo)
    assert saved["integration"]["input"]["branch"] == "main"

    checked = lane_publication.check(
        argparse.Namespace(
            work_dir=repo,
            repository="github.com/ak110/dotfiles",
            branch="main",
            destination=None,
            destination_head=None,
            destination_absent=False,
            base=base_oid,
            candidate=head,
        )
    )
    assert checked["wis"] == [{"name": _WI_A, "settlement": "adopted"}]


def test_another_user_on_the_same_host_is_a_foreign_place(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """同じホスト名でも別のOSユーザーの所有は、手元の会話でなく別の場所の所有として数える。  pyfltr: allow-comment"""
    here = place.current()
    now = datetime.datetime.now(datetime.UTC)
    owners = {
        name: wi_lease.Owner(name, here.host, wi_lease.Kind.DELEGATE, "other", None, now, user, here.system)
        for name, user in ((_WI_A, here.user), (_WI_B, "another-user"))
    }
    monkeypatch.setattr(wi_lease, "current_leases", lambda _notes, _names: owners)
    monkeypatch.setattr(lane_records.private_notes, "default_private_notes", lambda: tmp_path)
    (local,) = lane_records.foreign_leases_for_wis([_WI_A, _WI_B], frozenset({"caller"}))
    assert local.startswith(_WI_A)
    everyone = lane_records.foreign_leases_for_wis([_WI_A, _WI_B], frozenset({"caller"}), local_only=False)
    assert len(everyone) == 2 and f"another-user@{here.host}" in everyone[1]
