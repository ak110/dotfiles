from __future__ import annotations

import asyncio
import pathlib
from typing import Any
from unittest.mock import Mock

import pytest

from agent_toolkit._agents_server import responses, runner_client, tool_commands
from agent_toolkit._atk import lane_workers
from agent_toolkit._common import agents_db, delivery_class, private_notes, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository, lane_support
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended
from agent_toolkit._testing.runner_support import _place as _place
from agent_toolkit._testing.wi_entry_files import write_awi, write_uwi

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "caller", "own_process_tree", "leaf_git_commands")

_FIRST, _WAITING, _NEW, _BLOCKED, _QUESTION = [f"20261229-120000-00{i}.md" for i in range(1, 6)]


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="初期状態")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args, **_kwargs: notes)
    monkeypatch.setenv("CLAUDECODE", "1")
    lane_support.allow_lanes(monkeypatch, 2)
    write_uwi(notes, _QUESTION)
    write_awi(notes, _FIRST)
    write_awi(notes, _NEW)
    for name in (_WAITING, _BLOCKED):
        write_awi(notes, name, depends_on=(_QUESTION,))
    git_repository.commit_all(notes, "WI")
    return notes


@pytest.fixture(name="repo")
def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", commit_message="初期状態", origin="https://github.com/example/repo.git"
    )


def _create(capsys: pytest.CaptureFixture[str], repo: pathlib.Path, *wis: str) -> dict[str, Any]:
    code, result, err = lane_support._invoke(capsys, *lane_support._create_args(repo, "lane-01", _FIRST, *wis))
    assert code == 0, err
    return result


async def _start(record: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> str:
    header = task_documents.task_prompt_header(pathlib.Path("/plugin/exec.subagent.md"))
    prompt = f"{header}\n担当種別: レーン担当\n所有登録: {record['record_path']}"
    async with conversation(pathlib.Path(record["worktree"]), monkeypatch) as asker:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", HAIKU)
        started = await runner_client.start(asker, "delegate", prompt, record["worktree"], label=None, model_type="execute")
        return started["session_id"]


@pytest.mark.parametrize("add", [True, False])
def test_started_wis_reach_the_registered_worker(
    repo: pathlib.Path,
    notes: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    place: Place,
    add: bool,
) -> None:
    wis = [_WAITING, _BLOCKED]
    record = _create(capsys, repo, *wis)
    assert "notification" not in record
    worker = asyncio.run(_start(record, monkeypatch))
    assert "notification" not in _create(capsys, repo, *wis)
    write_awi(notes, _WAITING)
    git_repository.commit_all(notes, "待ちを解く")
    if add:
        wis.append(_NEW)
        send = tool_commands.send_message

        def after_exit(**kwargs: Any) -> dict[str, Any]:
            place.release.set()
            asyncio.run(ended(worker))
            return send(**kwargs)

        monkeypatch.setattr(tool_commands, "send_message", after_exit)
    result = _create(capsys, repo, *wis)
    notice = result["notification"]
    assert notice["status"] == "届いた" and notice["session_id"] == worker and notice["next_action"], notice
    assert [row["wi"] for row in result["not_started_wis"]] == [_BLOCKED]
    _, message = place.prompts
    assert _WAITING in message and (_NEW in message) == add
    assert _FIRST not in message and _BLOCKED not in message


def test_only_a_confirmed_other_worker_receives_a_message(
    repo: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, place: Place
) -> None:
    record = _create(capsys, repo)
    lane = lane_workers.Lane(pathlib.Path(record["record_path"]), record)
    with lane_workers.reserve(lane):
        notice = _create(capsys, repo, _NEW)["notification"]
        assert notice["status"] == "判定不能" and "担当" in notice["reason"] and "atk agents list" in notice["next_action"]
    worker = asyncio.run(_start(record, monkeypatch))
    with monkeypatch.context() as own:
        own.setenv(agents_db.AGENT_ENV, worker)
        result = _create(capsys, repo, _NEW, _WAITING)
        assert "notification" not in result
        write_awi(notes, _WAITING)
        git_repository.commit_all(notes, "待ちを解く")
        notice = _create(capsys, repo, _NEW, _WAITING)["notification"]
        assert notice["status"] == "届かなかった" and "実行者" in notice["reason"]
    place.release.set()
    asyncio.run(ended(worker))
    write_awi(notes, _BLOCKED)
    git_repository.commit_all(notes, "次の待ちを解く")
    notice = _create(capsys, repo, _NEW, _WAITING, _BLOCKED)["notification"]
    assert notice["status"] == "届かなかった" and notice["reason"] == "担当なし" and "起動" in notice["next_action"]
    assert "atk agents show" in notice["next_action"] and "record_path" in notice["next_action"]
    assert len(place.prompts) == 1


@pytest.mark.usefixtures("notes")
def test_another_registration_in_the_same_worktree_is_not_the_target(
    repo: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, place: Place
) -> None:
    record = _create(capsys, repo)
    other = pathlib.Path(record["record_path"]).with_name("other.json")
    asyncio.run(_start({**record, "record_path": str(other)}, monkeypatch))
    code, _, _ = lane_support._invoke(capsys, *lane_support._create_args(repo, "lane-01", _FIRST, _NEW), "--force")
    assert code == 2
    notice = _create(capsys, repo, _NEW)["notification"]
    assert notice["status"] == "判定不能" and len(place.prompts) == 1
    assert all(word in notice["next_action"] for word in ("atk agents show", "prompt", "所有登録", "record_path"))


@pytest.mark.parametrize(
    "delivery", ["queued", "reply_queued", "reply_ambiguous", "refused", "unknown", "reply_failed", "reply_handoff_required"]
)
@pytest.mark.usefixtures("notes", "place")
def test_failed_or_pending_delivery_preserves_the_claim(
    repo: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    record = _create(capsys, repo)
    worker = asyncio.run(_start(record, monkeypatch))
    send = Mock(return_value={"delivery": delivery, "next_action": responses.REPLY_NEXT_ACTIONS.get(delivery)})
    if delivery == "refused":
        send.side_effect = delivery_class.mark(ActionableError("交代済み", next_action="後任を確認"), delivery_class.RESENDABLE)
    if delivery == "unknown":
        send.side_effect = ActionableError("応答なし", next_action="受信記録を確認")
    monkeypatch.setattr(tool_commands, "send_message", send)
    result = _create(capsys, repo, _NEW)
    assert result["started_wis"] == [_NEW]
    notice = result["notification"]
    if delivery in {"reply_failed", "reply_handoff_required"}:
        action = notice["next_action"]
        assert notice["status"] == "届かなかった" and notice["reason"]
        assert responses.REPLY_NEXT_ACTIONS[delivery] in action
        assert all(word in action for word in ("着手", "started_wis", "atk agents send-message", "所有登録", "record_path"))
        if delivery == "reply_handoff_required":
            assert action.index("担当の不在") < action.index("atk agents start --handoff-from")
            assert action.count("atk agents start --handoff-from") == 1 and "レーン担当を起動する" not in action
    elif delivery == "refused":
        assert notice["status"] == "届かなかった" and "atk agents send-message" in notice["next_action"]
        assert "後任を確認" in notice["next_action"] and "着手" in notice["next_action"]
    else:
        action = notice["next_action"]
        query = f"atk agents show {worker} --delivery-id {send.call_args.kwargs['delivery_id']}"
        assert notice["status"] == "判定不能" and query in action
        assert ("次のターン" in action) == (delivery == "queued")
        if delivery == "queued":
            assert action.index("返却") < action.index(query)
        assert "到達" in notice["reason"] and ("保存済み" in notice["reason"]) == (delivery in {"queued", "reply_queued"})
        if delivery == "unknown":
            assert "受信記録を確認" in notice["next_action"] and "着手" in notice["next_action"]
    assert "notification" not in _create(capsys, repo, _NEW)
    send.assert_called_once()
