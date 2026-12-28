from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_records, lane_worktree_cleanup, worktree_usage
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_setup
from agent_toolkit._testing.lane_support import _create, _invoke
from agent_toolkit._testing.lane_template import LaneTemplate, _lane_tmp_path

__all__ = ["_lane_tmp_path"]

pytestmark = pytest.mark.usefixtures("own_process_tree")


@dataclasses.dataclass(frozen=True)
class _Settled:
    repo: pathlib.Path
    path: pathlib.Path
    worktree: pathlib.Path
    branch: str
    head: str


@pytest.fixture(name="lane_template", scope="module")
def _lane_template(tmp_path_factory: pytest.TempPathFactory) -> LaneTemplate[_Settled]:
    return LaneTemplate(tmp_path_factory.mktemp("cleanup"))


@pytest.fixture(name="settled")
def _settled(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lane_template: LaneTemplate[_Settled],
) -> _Settled:
    monkeypatch.setattr(worktree_usage, "process_activity", lambda _worktree: None)
    monkeypatch.setenv(lane_records.SESSION_ENV, "lane-test-session")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))

    def build() -> _Settled:
        repo, record = _create(tmp_path, monkeypatch, capsys)
        _integration_setup(tmp_path, monkeypatch, repo)
        worktree = pathlib.Path(record["worktree"])
        (worktree / ".gitignore").write_text("/generated/\n", encoding="utf-8")
        (worktree / "feature.txt").write_text("取り込み済み", encoding="utf-8")
        head = git_repository.commit_all(worktree, "統合対象")
        code, result, err = _invoke(capsys, *_integration_args(record, repo, head))
        assert code == 0 and result["phase"] == "finalized", err
        return _Settled(repo, pathlib.Path(record["record_path"]), worktree, record["branch"], head)

    return lane_template.prepare(build)


@pytest.mark.parametrize("case", ["ignored", "late-ignored", "link", "pending", "live"])
def test_delete_of_settled_lane_discards_ignored_outputs(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    settled: _Settled,
    case: str,
) -> None:
    worktree, path = settled.worktree, settled.path
    generated = worktree / "generated"
    (generated / "nested").mkdir(parents=True)
    (generated / "nested" / "output").write_bytes(b"generated")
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

    code, result, err = _invoke(capsys, "delete", "--record", str(path))

    if case in {"pending", "live"}:
        assert code == 1 and result["retained"], (result, err)
        assert (generated / "nested" / "output").exists()
    else:
        assert code == 0 and result["removed"] == ["lane-01"], (result, err)
        assert not worktree.exists() and not path.exists()
    assert (outside / "keep.txt").read_bytes() == b"outside"


@pytest.mark.parametrize("name", ["feature.txt", "new.txt"])
@pytest.mark.parametrize("at_git", [False, True])
def test_delete_of_settled_lane_preserves_late_changes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    settled: _Settled,
    name: str,
    at_git: bool,
) -> None:
    worktree, path = settled.worktree, settled.path
    marker = worktree / name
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
        code, held, stderr = _invoke(capsys, "delete", "--record", str(path))
    assert code == 1 and held["retained"], stderr
    assert checks == 2
    assert marker.read_text(encoding="utf-8") == "新しい成果"
    assert path.exists()
    if name == "new.txt":
        marker.unlink()
    else:
        marker.write_text("取り込み済み", encoding="utf-8")
    code, deleted, stderr = _invoke(capsys, "delete", "--record", str(path))
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not worktree.exists() and not path.exists()


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_delete_of_settled_lane_preserves_hidden_edits(
    capsys: pytest.CaptureFixture[str], settled: _Settled, flag: str
) -> None:
    git_repository.run_git(settled.worktree, "update-index", flag, "feature.txt")
    marker = settled.worktree / "feature.txt"
    marker.write_text("未保存", encoding="utf-8")

    code, result, stderr = _invoke(capsys, "delete", "--record", str(settled.path))

    assert code == 1 and result["retained"], (result, stderr)
    assert marker.read_text(encoding="utf-8") == "未保存"
    assert settled.path.exists()
    assert lane_records.worktrees(settled.repo)[str(settled.worktree)] == settled.branch


@pytest.mark.parametrize("guard", ["共有", "利用中", "照会失敗"])
def test_delete_of_settled_lane_requires_exclusive_and_inspectable_worktree(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], settled: _Settled, guard: str
) -> None:
    worktree, path = settled.worktree, settled.path
    saved = json.loads(path.read_text(encoding="utf-8"))
    if guard == "共有":
        lane_records.save(path.with_name("lane-02.json"), dict(saved, lane="lane-02"))
    elif guard == "利用中":
        monkeypatch.setattr(worktree_usage, "worktree_activity", lambda *_a, **_k: "使用中")
    else:
        monkeypatch.setattr(
            lane_worktree_cleanup, "inspect_worktree", lambda *_a, **_k: lane_worktree_cleanup.WorktreeData(["照会失敗"])
        )

    code, held, stderr = _invoke(capsys, "delete", "--record", str(path))

    assert code == 1 and held["retained"], stderr
    assert (worktree / "feature.txt").read_text(encoding="utf-8") == "取り込み済み"
    assert path.exists()


@pytest.mark.parametrize("failure", ["ref", "retire"])
def test_retry_delete_only_finishes_the_original_resources(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], settled: _Settled, failure: str
) -> None:
    repo, worktree, path = settled.repo, settled.worktree, settled.path
    ref = f"refs/heads/{settled.branch}"
    args = ("delete", "--record", str(path))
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

    empty = git_repository.git_output(repo, "hash-object", "-t", "tree", "-w", os.devnull)
    replacement = git_repository.git_output(repo, "commit-tree", empty, "-m", "別用途")
    git_repository.run_git(repo, "update-ref", ref, replacement)
    assert _invoke(capsys, *args)[0] == 1
    assert git_repository.git_output(repo, "rev-parse", ref) == replacement
    if failure == "ref":
        git_repository.run_git(repo, "update-ref", ref, settled.head, replacement)
    else:
        git_repository.run_git(repo, "update-ref", "-d", ref, replacement)
    code, deleted, stderr = _invoke(capsys, *args)
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not path.exists() and not worktree.exists()
    assert settled.branch not in lane_records.branches(repo)


@pytest.mark.parametrize("case", ["clean", "dirty", "preparing"])
def test_delete_of_settled_lane_with_submodule_keeps_only_unsaved_work(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], settled: _Settled, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = git_repository.init_repository(tmp_path / "child", files={"sub.txt": "original"}, commit_message="submodule")
    git_repository.run_git(settled.worktree, "-c", "protocol.file.allow=always", "submodule", "add", str(child), "sub")
    head = git_repository.commit_all(settled.worktree, "gitlink")
    git_repository.run_git(settled.repo, "merge", "--ff-only", head)
    dirty = case != "clean"
    if case == "preparing":
        record = json.loads(settled.path.read_text(encoding="utf-8"))
        record["ready"] = False
        record.pop("integration")
        lane_records.save(settled.path, record)
        remove = lane_worktree_cleanup.remove_registered_worktree

        def late_write(*args: Any, **kwargs: Any) -> None:
            (settled.worktree / "sub" / "sub.txt").write_text("未保存", encoding="utf-8")
            remove(*args, **kwargs)

        monkeypatch.setattr(lane_worktree_cleanup, "remove_registered_worktree", late_write)
    elif dirty:
        (settled.worktree / "sub" / "sub.txt").write_text("未保存", encoding="utf-8")

    code, result, stderr = _invoke(capsys, "delete", "--record", str(settled.path))

    assert code == int(dirty) and bool(result["retained"]) is dirty, stderr
    assert settled.worktree.exists() is dirty
    if dirty:
        assert (settled.worktree / "sub" / "sub.txt").read_text(encoding="utf-8") == "未保存"
