"""最終化済み・未送信の全WI処置済みレーンをatk lane recoverで中断し、公開後に回収する契約を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

import pytest

from agent_toolkit._atk import lane_publication, lane_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke, allow_lanes, hold_leases

pytestmark = pytest.mark.usefixtures("own_process_tree")

_WI_1 = "20261023-000000-001.md"
_WI_2 = "20261023-000000-002.md"
_STAMP = "Co-Authored-By: テスト用モデル <noreply@example.com>"


_REPO_URL = "https://github.com/example/sample.git"
_REPO_ID = "github.com/example/sample"


def _setup_repo_with_origin(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    init_oid = git_repository.commit_all(repo, "init")
    git_repository.run_git(repo, "remote", "add", "origin", _REPO_URL)
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", init_oid)
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main")
    for wi in (_WI_1, _WI_2):
        entry = notes / "2026" / "10" / wi
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text(
            f"---\ntarget_repo: {_REPO_ID}\ntype: awi\nstate: adopted\n---\n\n# {wi}\n",
            encoding="utf-8",
        )
    git_repository.commit_all(notes, "add wis")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_SESSION_ID", "lane-test-session")
    hold_leases(monkeypatch, {})
    return repo, notes


def _commands_file(tmp_path: pathlib.Path, external_dir: pathlib.Path) -> pathlib.Path:
    helper = tmp_path / "ext_delete.py"
    helper.write_text(
        "import pathlib, sys\ntarget = pathlib.Path(sys.argv[1]) / sys.argv[2]\nif target.exists():\n    target.unlink()\n",
        encoding="utf-8",
    )
    path = tmp_path / "lane-commands.json"
    path.write_text(
        json.dumps({"delete": [sys.executable, str(helper), str(external_dir), "{lane}"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _finalize_unsent(repo: pathlib.Path, record: dict, wi: str) -> str:
    worktree = pathlib.Path(record["worktree"])
    (worktree / f"{wi}.txt").write_text("成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, f"fix: 成果\n\nWI: {wi}\n{_STAMP}")
    base_before = git_repository.git_output(repo, "rev-parse", "HEAD")
    git_repository.run_git(repo, "merge", "--ff-only", head)
    path = pathlib.Path(record["record_path"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["processed_wis"] = [wi]
    saved["integration"] = {
        "phase": "finalized",
        "old_head": base_before,
        "new_head": head,
        "integrated_head": head,
        "verified_base": base_before,
        "input": {
            "target": str(repo),
            "branch": "main",
            "reviewed_head": head,
            "no_merge": False,
            "manifest": {"plans": [], "wis": [{"name": wi, "commands": [["atk", "wi", "adopt", wi]]}]},
        },
    }
    lane_records.save(path, saved)
    integration_dir = lane_records.integration_directory(saved)
    integration_dir.mkdir(parents=True, exist_ok=True)
    (integration_dir / "evidence.json").write_text('{"ok": true}\n', encoding="utf-8")
    return head


def _pub_check(repo: pathlib.Path, record_path: pathlib.Path, base: str, candidate: str) -> dict:
    args = argparse.Namespace(
        work_dir=repo,
        repository=_REPO_ID,
        branch="main",
        base=base,
        candidate=candidate,
        record=[record_path],
        destination=None,
        destination_head=None,
        destination_absent=False,
        ci_fix=[],
        published_part=[],
        wi=[_WI_1],
    )
    return lane_publication.check(args)


@pytest.mark.parametrize("with_delete_procedure", [False, True], ids=["plain", "external-delete"])
@pytest.mark.cpu_limit(3.0, reason="実Gitで最終化済み未送信レーンの中断・公開前検査・再利用・公開後回収を確かめる。")
def test_recover_finalized_unsent_lane_frees_slot_preserves_publication_and_safe_cleanup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], with_delete_procedure: bool
) -> None:
    repo, _notes = _setup_repo_with_origin(tmp_path, monkeypatch)
    allow_lanes(monkeypatch, 1)
    base_oid = git_repository.git_output(repo, "rev-parse", "refs/remotes/origin/main")
    external_dir = tmp_path / "external"
    external_dir.mkdir()
    extra_args: list[str] = []
    if with_delete_procedure:
        extra_args = ["--commands-file", str(_commands_file(tmp_path, external_dir))]

    lane1 = "lane-20261023-000000-001"
    code, rec1, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane1, "--wi", _WI_1, *extra_args
    )
    assert code == 0, stderr
    ext1 = external_dir / lane1
    ext1.write_text("old-ext\n", encoding="utf-8")
    head1 = _finalize_unsent(repo, rec1, _WI_1)
    rec1_path = pathlib.Path(rec1["record_path"])

    lane2 = "lane-20261023-000000-002"
    code, _, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane2, "--wi", _WI_2, *extra_args
    )
    assert code == 2 and "atk lane recover" in stderr

    before_pub = _pub_check(repo, rec1_path, base_oid, head1)

    code, recovered, stderr = _invoke(capsys, "recover", "--lane", lane1)
    assert code == 0 and recovered["recovered"][0]["phase"] == "done", stderr
    assert not pathlib.Path(rec1["worktree"]).exists()
    assert rec1_path.is_file()
    assert lane_records.integration_directory(rec1).is_dir()
    assert git_repository.git_output(repo, "rev-parse", f"refs/heads/{rec1['branch']}") == head1
    if with_delete_procedure:
        assert not ext1.exists()

    after_pub = _pub_check(repo, rec1_path, base_oid, head1)
    assert after_pub == before_pub

    code, held, _stderr = _invoke(capsys, "delete", "--lane", lane1)
    assert code == 0 and held["recovered"] and not held["removed"]
    assert rec1_path.is_file()

    code, rec2, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane2, "--wi", _WI_2, *extra_args
    )
    assert code == 0, stderr
    assert rec2["display_lane"] == rec1["display_lane"]
    assert rec2["worktree"] == rec1["worktree"]
    new_worktree = pathlib.Path(rec2["worktree"])
    (new_worktree / "wip.txt").write_text("未commitの変更\n", encoding="utf-8")
    ext2 = external_dir / lane2
    ext2.write_text("new-ext\n", encoding="utf-8")

    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", head1)
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", lane1)
    assert code == 0 and deleted["removed"] == [lane1], stderr
    assert not rec1_path.exists()
    assert rec1["branch"] not in lane_records.branches(repo)
    assert pathlib.Path(rec2["record_path"]).is_file()
    assert rec2["branch"] in lane_records.branches(repo)
    assert (new_worktree / "wip.txt").read_text(encoding="utf-8") == "未commitの変更\n"
    assert ext2.read_text(encoding="utf-8") == "new-ext\n"


@pytest.mark.parametrize("reuse_then_delete", [False, True], ids=["unused-slot", "after-new-lane-deleted"])
@pytest.mark.cpu_limit(3.0, reason="番号未再利用時と新レーン回収済みの時の公開後回収を確かめる。")
def test_recover_finalized_unsent_lane_cleanup_without_active_successor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reuse_then_delete: bool
) -> None:
    repo, _notes = _setup_repo_with_origin(tmp_path, monkeypatch)
    allow_lanes(monkeypatch, 1)
    lane1 = "lane-20261023-000000-001"
    code, rec1, stderr = _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane1, "--wi", _WI_1)
    assert code == 0, stderr
    head1 = _finalize_unsent(repo, rec1, _WI_1)
    code, _, stderr = _invoke(capsys, "recover", "--lane", lane1)
    assert code == 0, stderr

    if reuse_then_delete:
        lane2 = "lane-20261023-000000-002"
        code, rec2, stderr = _invoke(
            capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane2, "--wi", _WI_2
        )
        assert code == 0, stderr
        code, _, stderr = _invoke(capsys, "delete", "--lane", lane2, "--discard")
        assert code == 0, stderr
        assert not pathlib.Path(rec2["record_path"]).exists()

    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", head1)
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", lane1)
    assert code == 0 and deleted["removed"] == [lane1], stderr
    assert not pathlib.Path(rec1["record_path"]).exists()
    assert rec1["branch"] not in lane_records.branches(repo)
