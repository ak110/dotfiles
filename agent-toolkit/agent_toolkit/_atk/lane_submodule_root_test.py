from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._agents_server.launch_requests_materials import check_lane_owner_inputs
from agent_toolkit._agents_server.session_errors import LaunchInputError
from agent_toolkit._atk import lane, lane_activity, lane_records
from agent_toolkit._git import worktrees
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke, _selection

pytestmark = pytest.mark.usefixtures("leaf_git_commands", "own_process_tree")


@pytest.fixture
def submodule(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    source = git_repository.init_repository(tmp_path / "source", initial_branch="main", commit_message="基点")
    parent = git_repository.init_repository(tmp_path / "superproject", initial_branch="main", commit_message="親の基点")
    git_repository.run_git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(source), "child module")
    child = parent / "child module"
    git_repository.commit_all(parent, "サブモジュールを追加")
    common = pathlib.Path(git_repository.git_output(child, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return child.resolve(), common.resolve()


@pytest.mark.parametrize("absolute", [False, True])
def test_submodule_main_path_from_both_worktrees(
    tmp_path: pathlib.Path, submodule: tuple[pathlib.Path, pathlib.Path], absolute: bool
) -> None:
    child, common = submodule
    if absolute:
        git_repository.run_git(child, "config", "--local", "core.worktree", str(child))
    else:
        assert not pathlib.Path(git_repository.git_output(child, "config", "--local", "--get", "core.worktree")).is_absolute()
    linked = tmp_path / "linked"
    git_repository.run_git(child, "worktree", "add", "-b", "fixture-linked", str(linked))
    git_repository.run_git(child, "config", "--local", "extensions.worktreeConfig", "true")
    git_repository.run_git(linked, "config", "--worktree", "core.worktree", str(linked))
    for cwd in (child, linked):
        entries = worktrees.list_worktrees(cwd, strict_locations=True)
        assert [(entry.path.resolve(), entry.branch) for entry in entries] == [
            (child, "main"),
            (linked.resolve(), "fixture-linked"),
        ]
        assert all(entry.path.resolve() != common for entry in entries)


@pytest.mark.parametrize("legacy", [False, True])
def test_submodule_lane_uses_its_real_main_worktree_and_cleans_its_registered_path(
    tmp_path: pathlib.Path,
    submodule: tuple[pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    legacy: bool,
) -> None:
    child, common = submodule
    monkeypatch.setenv(lane.SESSION_ENV, "submodule-lane-fixture")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    args = ["create", "--repo", str(child), "--base-branch", "main", "--lane", "lane-01", "--selection-file", str(selected)]
    old = common / ".claude" / "worktrees" / "process-wi-lane-01"
    if legacy:
        args.extend(("--worktree", str(old)))
    code, record, stderr = _invoke(capsys, *args)
    assert code == 0, stderr
    area = pathlib.Path(record["worktree"]).resolve()
    if legacy:
        assert area == old
    else:
        assert area.is_relative_to(child / ".claude" / "worktrees")
        git_repository.git_output(child, "check-ignore", ".claude/worktrees/")
        assert lane_records.worktrees(child)[str(child)] == "main"
        assert lane_records.main_worktree(area) == child
        params = {
            "所有登録": record["record_path"],
            "レーン識別子": record["lane"],
            "統合先branch": record["base_branch"],
            "統合先worktree": str(child),
        }
        assert check_lane_owner_inputs(params, launch_cwd=str(area)) == params
        with pytest.raises(LaunchInputError, match="統合先worktree"):
            check_lane_owner_inputs({**params, "統合先worktree": str(common)}, launch_cwd=str(area))
    monkeypatch.setattr(lane_activity, "_external_process_paths", lambda **_kwargs: iter(((area, "fixture in use"),)))
    code, held, stderr = _invoke(capsys, "delete", "--lane", record["lane"])
    assert code == 1 and not held["removed"] and area.is_dir(), (stderr, held)
    assert "fixture in use" in str(held["retained"]), held
    monkeypatch.setattr(lane_activity, "_external_process_paths", lambda **_kwargs: iter(()))
    code, retired, stderr = _invoke(capsys, "delete", "--lane", record["lane"])
    assert code == 0 and retired["removed"] == [record["lane"]], (stderr, retired)
    assert not area.exists()
    assert not pathlib.Path(record["record_path"]).exists()
    assert child.is_dir() and common.is_dir()
