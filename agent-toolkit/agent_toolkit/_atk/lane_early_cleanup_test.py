from __future__ import annotations

import json
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_records, lane_worktree_cleanup, worktree_usage
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _finalize_lane_for_cleanup,
    _integration_args,
    _integration_setup,
)
from agent_toolkit._testing.lane_support import _create, _invoke

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.fixture(name="idle_lane")
def _idle_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worktree_usage, "process_activity", lambda _worktree: None)


@pytest.mark.parametrize("case", ["ignored", "late-ignored", "link", "pending", "live"])
def test_early_delete_discards_ignored_outputs_of_settled_lane(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    idle_lane: None,
    case: str,
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / ".gitignore").write_text("/generated/\n", encoding="utf-8")
    (worktree / "feature.txt").write_text("取り込み済み\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "統合対象")
    code, result, err = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 0 and result["phase"] == "finalized", err
    generated = worktree / "generated"
    (generated / "nested").mkdir(parents=True)
    (generated / "nested" / "output").write_bytes(b"generated")
    path = pathlib.Path(record["record_path"])
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"outside")
    if case == "link":
        if sys.platform == "win32":
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(generated / "link"), str(outside)], check=True, capture_output=True
            )
        else:
            (generated / "link").symlink_to(outside, target_is_directory=True)
    elif case == "pending":
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["wis"].append("20261023-000000-002.md")
        lane_records.save(path, saved)
    elif case == "live":
        monkeypatch.setattr(worktree_usage, "worktree_activity", lambda *_a, **_k: "使用中")
    elif case == "late-ignored":
        remove = lane_worktree_cleanup.remove_registered_worktree

        def late_write(*args: Any, **kwargs: Any) -> None:
            (generated / "late").write_bytes(b"late")
            remove(*args, **kwargs)

        monkeypatch.setattr(lane_worktree_cleanup, "remove_registered_worktree", late_write)

    code, result, err = _invoke(capsys, "delete", "--early", "--record", str(path))

    if case in {"pending", "live"}:
        assert code == 1 and result["retained"], (result, err)
        assert (generated / "nested" / "output").exists()
    else:
        assert code == 0 and result["removed"] == ["lane-01"], (result, err)
        assert not worktree.exists() and not path.exists()
    assert (outside / "keep.txt").read_bytes() == b"outside"


@pytest.mark.parametrize("name", ["feature.txt", "new.txt"])
@pytest.mark.parametrize("at_git", [False, True])
def test_early_delete_preserves_late_changes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    idle_lane: None,
    name: str,
    at_git: bool,
) -> None:
    _repo, record, worktree, _head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="feature.txt", feature_text="取り込み済み"
    )
    marker = worktree / name
    path = pathlib.Path(record["record_path"])
    remove = lane_worktree_cleanup.remove_registered_worktree
    eligibility = lane_worktree_cleanup.eligibility
    checks = 0

    def judge(*args: Any, **kwargs: Any) -> lane_worktree_cleanup.WorktreeData:
        nonlocal checks
        checks += 1
        if checks == 2 and not at_git:
            marker.write_text("新しい成果", encoding="utf-8")
        return eligibility(*args, **kwargs)

    def late_write(*args: Any, **kwargs: Any) -> None:
        assert at_git
        marker.write_text("新しい成果", encoding="utf-8")
        remove(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(lane_worktree_cleanup, "eligibility", judge)
        patch.setattr(lane_worktree_cleanup, "remove_registered_worktree", late_write)
        code, held, stderr = _invoke(capsys, "delete", "--early", "--record", str(path))
    assert code == 1 and held["retained"], stderr
    assert checks == 2
    assert marker.read_text(encoding="utf-8") == "新しい成果"
    assert path.exists()
    if name == "new.txt":
        marker.unlink()
    else:
        marker.write_text("取り込み済み", encoding="utf-8")
    code, deleted, stderr = _invoke(capsys, "delete", "--early", "--record", str(path))
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not worktree.exists() and not path.exists()


@pytest.mark.parametrize("flag", ["--force", "--discard", "--handoff-observation=20261023-000000-001.md"])
def test_early_delete_rejects_overrides(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    code, _, stderr = _invoke(capsys, "delete", "--early", "--record", record["record_path"], flag)
    assert pathlib.Path(record["record_path"]).exists()
    assert code == 2 and "--early" in stderr


@pytest.mark.parametrize("guard", ["共有", "利用中", "削除手順", "フック", "照会失敗"])
def test_early_delete_requires_exclusive_and_inspectable_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None, guard: str
) -> None:
    _repo, record, worktree, _head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="feature.txt", feature_text="取り込み済み"
    )
    path = pathlib.Path(record["record_path"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    if guard == "共有":
        lane_records.save(path.with_name("lane-02.json"), dict(saved, lane="lane-02"))
    elif guard == "利用中":
        monkeypatch.setattr(worktree_usage, "worktree_activity", lambda *_a, **_k: "使用中")
    elif guard == "照会失敗":
        monkeypatch.setattr(
            lane_worktree_cleanup, "inspect_worktree", lambda *_a, **_k: lane_worktree_cleanup.WorktreeData(["照会失敗"])
        )
    else:
        if guard == "削除手順":
            saved["commands"]["delete"] = [sys.executable, "-c", "open('ran', 'w').close()"]
        else:
            saved["project_hook"] = True
        lane_records.save(path, saved)

    code, held, stderr = _invoke(capsys, "delete", "--record", str(path), "--early")

    assert code == 1 and held["retained"], stderr
    assert (worktree / "feature.txt").read_text(encoding="utf-8") == "取り込み済み"
    assert path.exists() and not (worktree / "ran").exists()


@pytest.mark.parametrize("failure", ["ref", "retire"])
def test_retry_early_delete_only_finishes_the_original_resources(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None, failure: str
) -> None:
    repo, record, worktree, head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="feature.txt", feature_text="取り込み済み"
    )
    path = pathlib.Path(record["record_path"])
    ref = f"refs/heads/{record['branch']}"
    args = ("delete", "--early", "--record", str(path))
    git = lane_records.git

    def unavailable(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("一時的な障害")

    def fail_ref(root: pathlib.Path, *argv: str, **kwargs: Any) -> str:
        if argv[:3] == ("update-ref", "-d", ref):
            unavailable()
        return git(root, *argv, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "ref":
            patch.setattr(lane_records, "git", fail_ref)
        else:
            patch.setattr(lane_records, "retire_record", unavailable)
        code, held, stderr = _invoke(capsys, *args)
    assert code == 1 and held["retained"] and not worktree.exists() and path.exists(), stderr

    worktree.mkdir()
    marker = worktree / "other"
    marker.write_text("別の作業", encoding="utf-8")
    assert _invoke(capsys, *args)[0] == 1
    assert marker.read_text(encoding="utf-8") == "別の作業"
    marker.unlink()
    worktree.rmdir()

    replacement = git_repository.git_output(repo, "commit-tree", "HEAD^{tree}", "-m", "別用途")
    git_repository.run_git(repo, "update-ref", ref, replacement)
    assert _invoke(capsys, *args)[0] == 1
    assert git_repository.git_output(repo, "rev-parse", ref) == replacement
    if failure == "ref":
        git_repository.run_git(repo, "update-ref", ref, head, replacement)
    else:
        git_repository.run_git(repo, "update-ref", "-d", ref, replacement)
    code, deleted, stderr = _invoke(capsys, *args)
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not path.exists() and not worktree.exists()
    assert record["branch"] not in lane_records.branches(repo)
