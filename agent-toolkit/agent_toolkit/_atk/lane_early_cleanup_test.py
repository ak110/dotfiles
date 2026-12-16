from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_activity, lane_records, lane_worktree_cleanup
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _cleanup_integration_manifest,
    _finalize_lane_for_cleanup,
    _integration_args,
    _integration_selection,
)
from agent_toolkit._testing.lane_support import _create, _invoke

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.fixture(name="idle_lane")
def _idle_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)


_GENERATE_HYPOTHESIS_CACHE = """\
import fractions

from hypothesis.configuration import storage_directory
from hypothesis.database import DirectoryBasedExampleDatabase
from hypothesis.internal.charmap import charmap, intervals_from_codec
from hypothesis.internal.constants_ast import constants_from_module

examples = storage_directory("examples")
examples.create_if_missing()
DirectoryBasedExampleDatabase(examples.path).save(b"toy-key", b"toy-value")
charmap()
intervals_from_codec("ascii")
constants_from_module(fractions)
"""


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "signature",
        "short-signature",
        "extra-signature",
        "unreadable-signature",
        "legacy",
        "invalid-legacy",
        "legacy-extra",
        "legacy-unrecognized",
        "legacy-empty-dir",
        "entry-limit",
        "file-limit",
        "tree-limit",
        "manifest-limit",
        "manifest-duplicate-root",
        "manifest-duplicate-files",
        "manifest-duplicate-entry",
        "manifest-nonfinite",
        "manifest-extra-field",
        "example-dir",
        "unicode-leaf",
        "unicode-data",
        "link",
        "junction",
        "dirty",
        "pending",
        "live",
        "other",
        "late-ignored",
    ],
)
def test_early_delete_hypothesis_cache(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    idle_lane: None,
    case: str,
) -> None:
    repo, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    assert worktree.resolve().is_relative_to(tmp_path.resolve())
    (worktree / ".gitignore").write_text("/.hypothesis/\n/another-cache/\n", encoding="utf-8")
    (worktree / "feature.txt").write_text("統合済み\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "統合対象")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済み")
    code, result, err = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert code == 0 and result["phase"] == "finalized", err
    cache = worktree / ".hypothesis"
    subprocess.run(
        [sys.executable, "-c", _GENERATE_HYPOTHESIS_CACHE],
        check=True,
        cwd=worktree,
        env={**os.environ, "HYPOTHESIS_STORAGE_DIRECTORY": str(cache)},
    )
    assert (cache / ".gitignore").is_file() and (cache / "constants").is_dir() and (cache / "unicode_data").is_dir()
    path = pathlib.Path(record["record_path"])
    signature = cache / ".gitignore"
    if case == "signature":
        signature.write_bytes(b"*\n")
    elif case == "short-signature":
        signature.write_bytes(signature.read_bytes().splitlines()[0] + b"\n")
    elif case == "extra-signature":
        signature.write_bytes(signature.read_bytes() + b"manual\n")
    elif case == "unreadable-signature":
        opened = pathlib.Path.open

        def open_file(self: pathlib.Path, *args: Any, **kwargs: Any) -> Any:
            if self == signature:
                raise PermissionError("権限なし")
            return opened(self, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "open", open_file)
    elif case.startswith("legacy") or case.startswith("manifest-") or case == "invalid-legacy":
        if case == "legacy-empty-dir":
            (cache / "examples" / "0000000000000000").mkdir()
        if case == "legacy-unrecognized":
            (cache / "another").write_bytes(b"keep")
        files = {p.relative_to(cache): (p.read_bytes(), 0o644) for p in cache.rglob("*") if p.is_file()}
        marker = cache / lane_worktree_cleanup.PROJECTION_MANIFEST
        marker.write_bytes(lane_worktree_cleanup.projection_manifest(cache.name, files)[0])
        if case == "invalid-legacy":
            marker.write_bytes(b"{}")
        elif case == "legacy-extra":
            (cache / "another").write_bytes(b"keep")
        elif case == "manifest-limit":
            monkeypatch.setattr(lane_worktree_cleanup, "_HYPOTHESIS_MANIFEST_BYTES", marker.stat().st_size - 1)
        elif case == "manifest-duplicate-root":
            marker.write_bytes(b'{"root":"other",' + marker.read_bytes()[1:])
        elif case == "manifest-duplicate-files":
            marker.write_bytes(b'{"files":{},' + marker.read_bytes()[1:])
        elif case == "manifest-duplicate-entry":
            raw = marker.read_bytes()
            marker.write_bytes(raw.replace(b'"files": {', b'"files": {".gitignore":"not a digest",'))
        elif case == "manifest-nonfinite":
            marker.write_bytes(b'{"unknown":NaN,' + marker.read_bytes()[1:])
        elif case == "manifest-extra-field":
            marker.write_bytes(b'{"unknown":0,' + marker.read_bytes()[1:])
    elif case == "entry-limit":
        monkeypatch.setattr(lane_worktree_cleanup, "_HYPOTHESIS_MAX_ENTRIES", 3)
    elif case == "file-limit":
        monkeypatch.setattr(lane_worktree_cleanup, "_HYPOTHESIS_FILE_BYTES", 32)
    elif case == "tree-limit":
        monkeypatch.setattr(lane_worktree_cleanup, "_HYPOTHESIS_TREE_BYTES", 32)
    elif case == "example-dir":
        (cache / "examples" / "manual").mkdir()
        (cache / "examples" / "manual" / "manual").write_bytes(b"keep")
    elif case == "unicode-leaf":
        (version,) = (cache / "unicode_data").iterdir()
        (version / "project-notes.json.gz").write_bytes(b"keep")
    elif case == "unicode-data":
        (version,) = (cache / "unicode_data").iterdir()
        (version / "charmap.json.gz").write_bytes(b"wrong content")
    elif case == "link":
        outside = tmp_path / "keep.txt"
        outside.write_bytes(b"outside")
        try:
            (cache / "constants" / "0000000000000000").symlink_to(outside)
        except OSError:
            if sys.platform == "win32":
                pytest.skip("Windowsでシンボリックリンクを作成できない")
            raise
    elif case == "junction":
        if sys.platform != "win32":
            pytest.skip("Windowsのjunctionだけを対象にする")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_bytes(b"outside")
        junction = cache / "examples" / "0000000000000000"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)], check=True, capture_output=True)
        assert junction.is_junction()
    elif case == "dirty":
        (worktree / "feature.txt").write_bytes(b"uncommitted")
    elif case == "pending":
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["selection_file"] = None
        saved["wis"].append("20261023-000000-002.md")
        lane_records.save(path, saved)
    elif case == "live":
        monkeypatch.setattr(lane_activity, "worktree_activity", lambda *_a, **_k: "使用中")
    elif case == "other":
        (worktree / "another-cache").mkdir()
        (worktree / "another-cache" / "keep").write_bytes(b"keep")
    elif case == "late-ignored":
        eligibility = lane_worktree_cleanup.eligibility
        checks = 0

        def judge(*args: Any, **kwargs: Any) -> lane_worktree_cleanup.WorktreeData:
            nonlocal checks
            checks += 1
            if checks == 2:
                (cache / "manual").write_bytes(b"late")
            return eligibility(*args, **kwargs)

        monkeypatch.setattr(lane_worktree_cleanup, "eligibility", judge)

    before = path.read_bytes()
    if case == "valid":
        saved = json.loads(before)
        default = lane_worktree_cleanup.inspect_registered_worktree(saved, worktree, lane_records.worktrees(repo))
        assert ".hypothesis" in str(default.reason)
    code, result, err = _invoke(capsys, "delete", "--early", "--record", str(path))
    if case in {"valid", "legacy"}:
        assert code == 0 and result["removed"] == ["lane-01"], (result, err)
        assert not worktree.exists() and not path.exists()
    else:
        assert code == 1 and result["retained"], (result, err)
        assert path.read_bytes() == before and cache.is_dir() and worktree.exists()
        if case == "link":
            assert (tmp_path / "keep.txt").read_bytes() == b"outside"
        if case == "junction":
            assert (tmp_path / "outside" / "keep.txt").read_bytes() == b"outside"
        if case == "late-ignored":
            assert (cache / "manual").read_bytes() == b"late"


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
        tmp_path, monkeypatch, capsys, feature_name="feature.txt", feature_text="統合済み"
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
        marker.write_text("統合済み", encoding="utf-8")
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
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    code, _, stderr = _invoke(capsys, "delete", "--early", "--record", record["record_path"], flag)
    assert pathlib.Path(record["record_path"]).exists()
    assert code == 2 and "--early" in stderr


@pytest.mark.parametrize("guard", ["共有", "利用中", "削除手順", "フック", "照会失敗"])
def test_early_delete_requires_exclusive_and_inspectable_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None, guard: str
) -> None:
    _repo, record, worktree, _head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="feature.txt", feature_text="統合済み"
    )
    path = pathlib.Path(record["record_path"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    if guard == "共有":
        lane_records.save(path.with_name("lane-02.json"), dict(saved, lane="lane-02"))
    elif guard == "利用中":
        monkeypatch.setattr(lane_activity, "worktree_activity", lambda *_a, **_k: "使用中")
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
    assert (worktree / "feature.txt").read_text(encoding="utf-8") == "統合済み"
    assert path.exists() and not (worktree / "ran").exists()


@pytest.mark.parametrize("failure", ["ref", "retire"])
def test_retry_early_delete_only_finishes_the_original_resources(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None, failure: str
) -> None:
    repo, record, worktree, head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="feature.txt", feature_text="統合済み"
    )
    path = pathlib.Path(record["record_path"])
    ref = f"refs/heads/{record['branch']}"
    args = ("delete", "--early", "--record", str(path))
    git = lane_records.git

    def unavailable(*_args: Any) -> None:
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
