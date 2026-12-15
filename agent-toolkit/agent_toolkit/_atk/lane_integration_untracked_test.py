from __future__ import annotations

import json
import pathlib
import shutil

import pytest

from agent_toolkit._atk import lane_integration_input
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _cleanup_integration_manifest,
    _integration_args,
    _integration_selection,
)
from agent_toolkit._testing.lane_support import _create, _create_in, _invoke, allow_lanes

pytestmark = pytest.mark.usefixtures("own_process_tree")


def _prepare(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: dict[str, str],
) -> tuple[pathlib.Path, dict, pathlib.Path, str, pathlib.Path]:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    for name, text in changed.items():
        path = worktree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    head = git_repository.commit_all(worktree, "統合する成果")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済み")
    return repo, record, worktree, head, manifest


def _put(root: pathlib.Path, name: str, text: str) -> pathlib.Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("changed", "untracked"),
    [
        pytest.param({"a/b": "成果\n"}, ["a/c"], id="sibling"),
        pytest.param({"a": "成果\n"}, ["abc"], id="prefix"),
        pytest.param({"tests/feature_test.py": "成果\n"}, ["tests/__pycache__/x.pyc"], id="pycache"),
    ],
)
def test_target_untracked_without_conflict_does_not_stop_integration(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: dict[str, str],
    untracked: list[str],
) -> None:
    repo, record, _worktree, head, manifest = _prepare(tmp_path, monkeypatch, capsys, changed)
    files = {name: _put(repo, name, f"担当外の{name}\n") for name in untracked}

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))

    assert code == 0 and result["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    saved = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert saved["integration"]["phase"] == "finalized" and saved["integration"]["integrated_head"] == head
    for name, path in files.items():
        assert path.read_text(encoding="utf-8") == f"担当外の{name}\n"


@pytest.mark.parametrize(
    ("changed", "untracked", "conflict"),
    [
        pytest.param({"a/b": "成果\n"}, "a/b", "a/b", id="same"),
        pytest.param({"a/b": "成果\n"}, "a", "a", id="ancestor"),
        pytest.param({"a": "成果\n"}, "a/b", "a/b", id="descendant"),
    ],
)
@pytest.mark.parametrize("force", [False, True])
def test_target_untracked_conflicting_with_diff_is_rejected_before_target_changes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: dict[str, str],
    untracked: str,
    conflict: str,
    force: bool,
) -> None:
    repo, record, _worktree, head, manifest = _prepare(tmp_path, monkeypatch, capsys, changed)
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    path = _put(repo, untracked, "担当外\n")
    extra = ("--force", "--reason", "誤判定の回避") if force else ()

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head), *extra)

    assert code == 2 and "統合の差分のパスと衝突する未追跡ファイル" in stderr and repr(conflict) in stderr, stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
    assert path.read_text(encoding="utf-8") == "担当外\n"
    saved = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert saved.get("integration", {}).get("phase") not in {"git-integrated", "finalized"}


def test_target_untracked_conflicting_with_rename_destination_is_rejected(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    _put(repo, "old.txt", "改名前\n")
    base = git_repository.commit_all(repo, "改名する対象")
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, "merge", "--ff-only", base)
    git_repository.run_git(worktree, "mv", "old.txt", "new.txt")
    head = git_repository.commit_all(worktree, "改名")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済み")
    path = _put(repo, "new.txt", "担当外\n")

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))

    assert code == 2 and "'new.txt'" in stderr, stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
    assert path.read_text(encoding="utf-8") == "担当外\n"


def test_composed_candidate_checks_target_untracked_against_candidate_diff(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, _worktree, source_head, manifest = _prepare(tmp_path, monkeypatch, capsys, {"work.txt": "成果\n"})
    allow_lanes(monkeypatch, 3)
    selected = tmp_path / "selection.yaml"
    code, candidate, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    tree = pathlib.Path(candidate["worktree"])
    git_repository.run_git(tree, "merge", "--ff-only", source_head)
    _put(tree, "composed/part.txt", "合成\n")
    head = git_repository.commit_all(tree, "合成")
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    args = (*_integration_args(record, repo, manifest, head), "--candidate-record", candidate["record_path"])
    blocking = _put(repo, "composed", "担当外\n")

    code, _result, stderr = _invoke(capsys, *args)

    assert code == 2 and "'composed'" in stderr, stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
    blocking.unlink()
    nested = git_repository.init_repository(repo / "composed", files={"own.txt": "別のリポジトリ\n"}, commit_message="入れ子")
    code, _result, stderr = _invoke(capsys, *args)
    assert code == 2 and "'composed/'" in stderr, stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
    assert not (nested / "part.txt").exists()
    shutil.move(nested, tmp_path / "moved-composed")
    unrelated = _put(repo, "composed.bak", "担当外\n")
    code, result, stderr = _invoke(capsys, *args)
    assert code == 0 and result["integrated_head"] == head, stderr
    assert unrelated.read_text(encoding="utf-8") == "担当外\n"


@pytest.mark.parametrize(("changed", "conflict"), [("vendor/new.txt", True), ("vendor2/x", False)])
def test_target_untracked_nested_repository_is_checked_as_directory(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: str,
    conflict: bool,
) -> None:
    repo, record, _worktree, head, manifest = _prepare(tmp_path, monkeypatch, capsys, {changed: "成果\n"})
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    nested = git_repository.init_repository(repo / "vendor", files={"own.txt": "別のリポジトリ\n"}, commit_message="入れ子")
    nested_head = git_repository.git_output(nested, "rev-parse", "HEAD")

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))

    if conflict:
        assert code == 2 and "'vendor/'" in stderr and "削除せず" in stderr, stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
        assert not (nested / "new.txt").exists()
    else:
        assert code == 0, stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert git_repository.git_output(nested, "rev-parse", "HEAD") == nested_head
    assert not git_repository.git_output(nested, "status", "--porcelain=v1", "--untracked-files=all")


def test_no_merge_ignores_target_untracked_files(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, _worktree, head, manifest = _prepare(tmp_path, monkeypatch, capsys, {"a/b": "成果\n"})
    git_repository.run_git(repo, "merge", "--ff-only", head)
    files = [_put(repo, name, "担当外\n") for name in ("a/c", "abc")]

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head), "--no-merge")

    assert code == 0 and result["phase"] == "finalized", stderr
    saved = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert saved["integration"]["phase"] == "finalized"
    assert all(path.read_text(encoding="utf-8") == "担当外\n" for path in files)


@pytest.mark.parametrize("change", ["modified", "staged"])
@pytest.mark.parametrize("no_merge", [False, True])
def test_target_tracked_and_staged_changes_are_still_rejected(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
    no_merge: bool,
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    _put(repo, "tracked.txt", "基準\n")
    base = git_repository.commit_all(repo, "追跡するファイル")
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, "merge", "--ff-only", base)
    _put(worktree, "feature", "成果\n")
    head = git_repository.commit_all(worktree, "統合する成果")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済み")
    if no_merge:
        git_repository.run_git(repo, "merge", "--ff-only", head)
    before = git_repository.git_output(repo, "rev-parse", "HEAD")
    if change == "modified":
        _put(repo, "tracked.txt", "未保存\n")
    else:
        _put(repo, "staged.txt", "ステージ済み\n")
        git_repository.run_git(repo, "add", "staged.txt")
    extra = ("--no-merge",) if no_merge else ()

    code, _result, stderr = _invoke(
        capsys, *_integration_args(record, repo, manifest, head), *extra, "--force", "--reason", "誤判定の回避"
    )

    assert code == 2 and f"統合作業ツリーに未commitまたは未追跡の変更がある: {repo}" in stderr, stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("no_merge", [False, True])
def test_lane_worktree_untracked_files_are_still_rejected(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_merge: bool
) -> None:
    repo, record, worktree, head, manifest = _prepare(tmp_path, monkeypatch, capsys, {"a/b": "成果\n"})
    if no_merge:
        git_repository.run_git(repo, "merge", "--ff-only", head)
    before = git_repository.git_output(repo, "rev-parse", "HEAD")
    _put(worktree, "unrelated.txt", "レーンの未追跡\n")
    extra = ("--no-merge",) if no_merge else ()

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head), *extra)

    assert code == 2 and f"統合作業ツリーに未commitまたは未追跡の変更がある: {worktree}" in stderr, stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == before


def test_worktree_status_separates_untracked_and_rename_origin(tmp_path: pathlib.Path) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={"? odd": "基準\n"}, commit_message="基点")
    assert not lane_integration_input.has_worktree_changes(repo)
    _put(repo, "new.txt", "未追跡\n")
    assert lane_integration_input.has_worktree_changes(repo)
    lane_integration_input.assert_quiescent_tree(repo, "main", untracked=False)
    with pytest.raises(ValueError, match="未commitまたは未追跡"):
        lane_integration_input.assert_quiescent_tree(repo, "main")
    (repo / "new.txt").unlink()
    git_repository.run_git(repo, "mv", "? odd", "renamed")
    assert lane_integration_input._worktree_status(repo) == (True, [])
    git_repository.run_git(repo, "reset", "--hard", "--quiet")
    assert not lane_integration_input.has_worktree_changes(repo)
