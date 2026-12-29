from __future__ import annotations

import json
import pathlib
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import agent_operations, lane_naming, result_projection, session_handoff
from agent_toolkit._atk import lane_records
from agent_toolkit._testing import agent_calls, git_repository, manager_conversation
from agent_toolkit._testing.agents_server_support import _manager_with_fake, _observed_input_params, _recording_candidates
from agent_toolkit._testing.launch_requests_support import TaskManager


def _register(worktree: pathlib.Path, lane: str, display: str | None) -> pathlib.Path:
    worktree.mkdir(parents=True, exist_ok=True)
    path = lane_records.record_directory("/repo/.git", "develop") / f"{lane}.json"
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
    assert lane_naming.role_label(str(tmp_path / "other"), "ui-ux-review", {"レーン識別子": "lane-05"}) == (
        "lane-05-ui-ux-review"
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
    _register(tmp_path / "imp", "lane-20261229-100000-001", "improvement-lane-01")
    assert session_handoff.successor_label(str(tmp_path / "imp"), "improvement-lane-02-exec") == "improvement-lane-01-exec"
    assert session_handoff.successor_label(str(tmp_path / "imp"), "improvement-lane-02-exec-review") == (
        "improvement-lane-01-exec-review"
    )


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
    manager_conversation.use(monkeypatch, manager)
    inputs = {**_observed_input_params("exec.subagent.md", tmp_path), "所有登録": str(record)}
    inputs["レーン識別子"] = "lane-20261201-100000-001"
    inputs["統合先worktree"] = str(repo)
    await agent_operations.start(str(worktree), subagent_md_path="exec", extra_params=inputs, label="次の三件")
    assert manager.start.await_args.kwargs["label"] == "lane-02-exec"


@pytest.mark.parametrize(
    ("in_lane", "given", "expected"),
    [
        (True, "premr-security-review", "lane-02-premr-security-review"),
        (True, "a" * 25, "lane-02-" + "a" * 25),
        (True, "あ" * 32, "lane-02-" + "あ" * 32),
        (True, "lane-07-sec-review", "lane-02-sec-review"),
        (True, None, "lane-02-exec"),
        (True, "20261201-100000-001", "20261201-100000-001"),
        (False, "premr-security-review", "premr-security-review"),
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_public_delegate_in_lane_worktree_keeps_the_given_name_with_the_lane_number(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, in_lane: bool, given: str | None, expected: str
) -> None:
    worktree = tmp_path / "wt"
    if in_lane:
        _register(worktree, "lane-20261201-100000-001", "lane-02")
    else:
        worktree.mkdir()
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, _):
        manager_conversation.use(monkeypatch, manager)
        started = await agent_operations.start(
            str(worktree), mode="delegate", prompt="実装する", model_type="execute", label=given
        )
        rows = (await agent_calls.listing())["sessions"]
        assert [(row["session_id"], row["label"]) for row in rows] == [(started["session_id"], expected)]


def test_named_lane_delegates_keep_their_name_and_guidance_across_handoff(tmp_path: pathlib.Path) -> None:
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
    assert result_projection.result_guidance(completed, "improvement-lane-01-exec") == (
        result_projection.result_guidance(completed, "lane-01-exec")
    )


@pytest.mark.parametrize("display", ["lane-01", "improvement-lane-01"])
def test_freeform_unnamed_delegate_names_lane_owner_and_leaves_same_lane_child_unnamed(
    tmp_path: pathlib.Path, display: str
) -> None:
    worktree = tmp_path / display
    _register(worktree, f"lane-20261229-100000-{display[-2:]}", display)
    assert lane_naming.write_label(str(worktree)) == f"{display}-exec"
    assert lane_naming.write_label(str(worktree), caller_in_same_lane=True) is None
    assert lane_naming.write_label(str(worktree), "comparison-a", caller_in_same_lane=True) == f"{display}-comparison-a"
    assert lane_naming.write_label(str(worktree), f"{display}-review", caller_in_same_lane=True) == f"{display}-review"
    assert lane_naming.caller_in_same_lane(str(worktree), None, caller_cwd=str(worktree), delegated=True) is True
    assert lane_naming.caller_in_same_lane(str(worktree), None, caller_cwd=str(worktree), delegated=False) is False
    assert lane_naming.caller_in_same_lane(str(worktree), None, caller_cwd=str(tmp_path), delegated=True) is False


@pytest.mark.parametrize(
    "lane_arg", ["improvement-lane-01", "improvement-lane-20261229-100000-001", "lane-20261229-100000-001"]
)
def test_improvement_lane_record_filename_is_visible_to_lane_naming(tmp_path: pathlib.Path, lane_arg: str) -> None:
    worktree = tmp_path / lane_arg
    path = _register(worktree, lane_arg, "improvement-lane-01")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["subscription_only"] = "claude"
    lane_records.save(path, record)
    assert lane_naming.write_label(str(worktree)) == "improvement-lane-01-exec"
    assert lane_naming.subscription_only(str(worktree)) == "claude"


@pytest.mark.parametrize("display", ["lane-01", "improvement-lane-01"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_public_freeform_unnamed_delegate_separates_lane_owner_and_child_trial(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, display: str
) -> None:
    from agent_toolkit._common import delegated_session, runtime_environment

    worktree = tmp_path / display
    _register(worktree, f"lane-20261229-100000-{display[-2:]}", display)
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, _):
        manager_conversation.use(monkeypatch, manager)
        owner = await agent_operations.start(str(worktree), mode="delegate", prompt="本体", model_type="execute")
        env = {**runtime_environment.environment(), delegated_session.DELEGATED_SESSION_ENV: "1"}
        with runtime_environment.bind(runtime_environment.CallerContext(env, worktree)):
            trial = await agent_operations.start(str(worktree), mode="delegate", prompt="比較試行", model_type="execute")
        rows = {row["session_id"]: row for row in (await agent_calls.listing())["sessions"]}
        assert rows[owner["session_id"]]["label"] == f"{display}-exec"
        assert rows[trial["session_id"]]["label"] == "delegate"


def test_wi_name_label_is_kept_for_model_evidence() -> None:
    assert lane_naming.choose("lane-02-exec", "20261201-100000-001") == "20261201-100000-001"
    assert lane_naming.choose("lane-02-exec", "次の三件") == "lane-02-exec"
    assert lane_naming.choose(None, "次の三件") == "次の三件"
