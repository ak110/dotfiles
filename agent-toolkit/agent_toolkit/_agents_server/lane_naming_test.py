from __future__ import annotations

import json
import pathlib
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import lane_naming, mcp_tools, result_projection, session_handoff
from agent_toolkit._atk import lane_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.agents_server_support import _observed_input_params
from agent_toolkit._testing.launch_requests_support import TaskManager


def _register(worktree: pathlib.Path, lane: str, display: str | None, *, session: str = "owner") -> pathlib.Path:
    worktree.mkdir(parents=True, exist_ok=True)
    path = lane_records.session_directory(session) / f"{lane}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "lane": lane,
        "worktree": str(worktree.resolve()),
        "record_path": str(path),
        "common_dir": "/repo/.git",
        "base_branch": "develop",
    }
    if display is not None:
        record["display_lane"] = display
    lane_records.save(path, record)
    return path


def test_role_label_uses_display_number_of_the_owner_record(tmp_path: pathlib.Path) -> None:
    record = _register(tmp_path / "wt", "lane-20261201-100000-001", "lane-03")
    inputs = {"所有登録": str(record), "レーン識別子": "lane-20261201-100000-001"}
    assert lane_naming.role_label(str(tmp_path / "elsewhere"), "exec-review", inputs) == "lane-03-exec-review"
    legacy = _register(tmp_path / "legacy", "lane-02", None)
    assert lane_naming.role_label(str(tmp_path), "exec", {"所有登録": str(legacy)}) == "lane-02-exec"


def test_role_label_finds_lane_from_worktree_and_keeps_other_roles(tmp_path: pathlib.Path) -> None:
    _register(tmp_path / "wt", "lane-20261201-100000-001", "lane-01")
    inside = tmp_path / "wt" / "src"
    inside.mkdir()
    assert lane_naming.role_label(str(inside), "reader-fit-review", {}) == "lane-01-reader-fit-review"
    assert lane_naming.role_label(str(inside), "add-wi", {}) is None
    assert lane_naming.role_label(str(tmp_path / "other"), "usability-review", {"レーン識別子": "lane-05"}) == (
        "lane-05-usability-review"
    )
    assert lane_naming.role_label(str(tmp_path / "other"), "exec", {}) is None


def test_recovered_record_is_not_a_lane(tmp_path: pathlib.Path) -> None:
    path = _register(tmp_path / "wt", "lane-01", "lane-01")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["recovery"] = {"phase": "done"}
    lane_records.save(path, record)
    assert lane_naming.write_label(str(tmp_path / "wt")) is None


def test_handoff_label_keeps_role_and_takes_current_number(tmp_path: pathlib.Path) -> None:
    _register(tmp_path / "wt", "lane-01", "lane-04")
    assert session_handoff.successor_label(str(tmp_path / "wt"), "lane-01-exec") == "lane-04-exec"
    assert session_handoff.successor_label(str(tmp_path / "wt"), "設計レビュー") == "設計レビュー"
    assert session_handoff.successor_label(str(tmp_path / "outside"), "lane-01-exec") == "lane-01-exec"


@pytest.mark.asyncio
async def test_public_start_names_lane_role_from_owner_record_even_with_explicit_label(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="develop", commit_message="初期状態")
    worktree = tmp_path / "wt"
    git_repository.run_git(repo, "worktree", "add", "-b", "lane-02", str(worktree))
    record = _register(worktree, "lane-20261201-100000-001", "lane-02")
    data = json.loads(record.read_bytes())
    data.update(branch="lane-02", common_dir=lane_records.common(repo), ready=True)
    lane_records.save(record, data)
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "s", "status": "running", "label": "x"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
    inputs = {**_observed_input_params("exec.subagent.md", tmp_path), "所有登録": str(record)}
    inputs["レーン識別子"] = "lane-20261201-100000-001"
    inputs["統合先worktree"] = str(repo)
    await mcp_tools.start(str(worktree), subagent_md_path="exec", extra_params=inputs, label="次の三件")
    assert manager.start.await_args.kwargs["label"] == "lane-02-exec"


@pytest.mark.parametrize(
    ("in_lane", "given", "expected"),
    [
        (True, "premr-security-review", "lane-02-premr-security-review"),
        (True, "lane-07-sec-review", "lane-02-sec-review"),
        (True, None, "lane-02-exec"),
        (True, "20261201-100000-001", "20261201-100000-001"),
        (False, "premr-security-review", "premr-security-review"),
    ],
)
@pytest.mark.asyncio
async def test_public_delegate_in_lane_worktree_keeps_the_given_name_with_the_lane_number(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, in_lane: bool, given: str | None, expected: str
) -> None:
    """レーンでの自由本文の委譲は、付けた名前に今の表示番号を付け、省けば`lane-NN-exec`にする。  pyfltr: allow-comment"""
    worktree = tmp_path / "wt"
    if in_lane:
        _register(worktree, "lane-20261201-100000-001", "lane-02")
    else:
        worktree.mkdir()
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "s", "status": "running", "label": "x"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
    await mcp_tools.start(str(worktree), mode="delegate", prompt="実装する", model_type="execute", label=given)
    assert manager.start.await_args.kwargs["label"] == expected


def test_named_lane_delegates_keep_their_name_and_guidance_across_handoff(tmp_path: pathlib.Path) -> None:
    """名前を付けたレーンの委譲は後任でも役割の部分を保つ。  pyfltr: allow-comment

    `-review`で終わる名前には、レビューの採否を確定する案内が付く。
    """
    _register(tmp_path / "wt", "lane-01", "lane-04")
    assert session_handoff.successor_label(str(tmp_path / "wt"), "lane-02-premr-security-review") == (
        "lane-04-premr-security-review"
    )
    completed = {"status": "completed", "agent_message": "指摘なし"}
    review = result_projection.result_guidance(completed, "lane-04-premr-security-review")
    assert [action for action, _ in review] == [result_projection.REVIEW_RESULT_NEXT_ACTION]
    assert result_projection.result_guidance(completed, "lane-04-sec-check") == [], (
        "レビューでもexecでもない名前に案内を付けない"
    )


def test_wi_name_label_is_kept_for_model_evidence() -> None:
    assert lane_naming.choose("lane-02-exec", "20261201-100000-001") == "20261201-100000-001"
    assert lane_naming.choose("lane-02-exec", "次の三件") == "lane-02-exec"
    assert lane_naming.choose(None, "次の三件") == "次の三件"
