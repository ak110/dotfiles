from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._agents_server.launch_requests_materials import check_lane_owner_inputs
from agent_toolkit._agents_server.session_errors import LaunchInputError
from agent_toolkit._atk import lane
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke, _selection

pytestmark = pytest.mark.usefixtures("leaf_git_commands", "own_process_tree")


def test_lane_start_accepts_submodule_worktree_but_not_its_git_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = git_repository.init_repository(tmp_path / "source", initial_branch="main", commit_message="基点")
    parent = git_repository.init_repository(tmp_path / "parent", initial_branch="main", commit_message="親の基点")
    git_repository.run_git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(source), "sub")
    child = (parent / "sub").resolve()
    common = git_repository.git_output(child, "rev-parse", "--path-format=absolute", "--git-common-dir")
    monkeypatch.setenv(lane.SESSION_ENV, "submodule-owner-input-fixture")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    code, record, stderr = _invoke(
        capsys, "create", "--repo", str(child), "--base-branch", "main", "--lane", "lane-01", "--selection-file", str(selected)
    )
    assert code == 0, stderr
    params = {
        "所有登録": record["record_path"],
        "レーン識別子": record["lane"],
        "統合先branch": record["base_branch"],
        "統合先worktree": str(child),
    }
    assert check_lane_owner_inputs(params, launch_cwd=record["worktree"]) == params
    with pytest.raises(LaunchInputError, match="統合先worktree"):
        check_lane_owner_inputs({**params, "統合先worktree": common}, launch_cwd=record["worktree"])
