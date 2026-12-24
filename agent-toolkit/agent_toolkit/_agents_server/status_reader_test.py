"""投影に残った稼働行を、登録簿の同じか後のturnの確定済み終端・解放と突き合わせる。 pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import itertools
import json
import os
import pathlib

import pytest

from agent_toolkit._agents_server import (
    admission,
    progress_agents,
    runner_client,
    service_state,
    session_listing,
    shared_layout,
)
from agent_toolkit._agents_server.state import SessionResumeState
from agent_toolkit._atk.loop import orchestrator_identity
from agent_toolkit._common import agents_db, process_identity, session_registry, status_reader
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import legacy_registry, legacy_status_files
from agent_toolkit._testing.agents_server_support import strip_released_resume_info

_ROOT = "root-session"
# 2026-11-29に解放済みのまま稼働中と表示された担当の識別子。同名の別担当とはsession IDで区別する。 pyfltr: allow-comment
_RELEASED = "01a21f35-9c5b-7b43-87d2-feb5cb492ce2"
_SAME_LABEL_LIVE = "01a22303-b096-7d73-9c8c-35d9bafbfc4b"


@pytest.fixture(name="state_root")
def _state_root(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    return _state_paths.state_dir()


def _publish(
    session_id: str, publication: legacy_registry.PublicationState, turn_seq: int, root: pathlib.Path, *, prompt: str = "作業"
) -> None:
    legacy_registry.publish(
        session_id,
        state=publication,
        cwd=str(root),
        turn_seq=turn_seq,
        launch_info=session_registry.LaunchInfo(prompt=prompt),
        state_root=root,
    )


def _write_projection(root: pathlib.Path, rows: list[dict]) -> None:
    now = datetime.datetime.now(datetime.UTC).isoformat()
    directory = shared_layout.status_directory(_ROOT, root)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "heartbeat_at": now, "host_session_id": None, "sessions": rows}
    (directory / "root.json").write_text(json.dumps(payload), encoding="utf-8")


def _row(session_id: str, turn_seq: int | None, status: str = "running") -> dict:
    row: dict[str, object] = {
        "session_id": session_id,
        "status": status,
        "label": "publication",
        "updated_at": "2026-11-29T00:00:00+00:00",
    }
    if turn_seq is not None:
        row["turn_seq"] = turn_seq
    return row


@pytest.mark.parametrize(
    ("registry", "row_turn", "expected"),
    [
        ("released", 1, "completed"),
        ("released", None, "completed"),
        # 起動依頼も再開情報も持たない旧形式の解放記録は終了状態を残さないため、中断として扱う。 pyfltr: allow-comment
        ("released-bare", 1, "interrupted"),
        ("terminal", 1, "failed"),
        ("terminal", 0, "failed"),
        ("terminal-previous-turn", 2, None),
        ("running", 1, None),
        ("missing", 1, None),
        ("terminal", None, None),
    ],
)
def test_registry_end_status_prefers_same_or_later_terminal(
    state_root: pathlib.Path, registry: str, row_turn: int | None, expected: str | None
) -> None:
    if registry == "released":
        _publish("child", legacy_registry.PublicationState.RESULT_COMPLETED, 1, state_root)
        legacy_registry.release("child", reason="retention_expired", state_root=state_root)
    elif registry == "released-bare":
        _publish("child", legacy_registry.PublicationState.RESULT_COMPLETED, 1, state_root, prompt="")
        legacy_registry.release("child", reason="stopped", state_root=state_root)
        strip_released_resume_info("child", state_root)
    elif registry == "terminal":
        _publish("child", legacy_registry.PublicationState.RESULT_FAILED, 1, state_root)
    elif registry == "terminal-previous-turn":
        _publish("child", legacy_registry.PublicationState.RESULT_COMPLETED, 1, state_root)
    elif registry == "running":
        _publish("child", legacy_registry.PublicationState.PENDING_RUNNING, 1, state_root)

    assert status_reader.registry_end_status("child", row_turn, state_root) == expected


def test_load_root_resolves_stale_running_rows_without_dropping_owner(state_root: pathlib.Path) -> None:
    """現行heartbeatの投影に、解放済みの古い稼働行と正当な稼働行を混在させる。 pyfltr: allow-comment"""
    _publish(_RELEASED, legacy_registry.PublicationState.RESULT_COMPLETED, 3, state_root)
    legacy_registry.release(_RELEASED, reason="retention_expired", state_root=state_root)
    _publish(_SAME_LABEL_LIVE, legacy_registry.PublicationState.PENDING_RUNNING, 1, state_root)
    _publish("next-turn", legacy_registry.PublicationState.RESULT_COMPLETED, 1, state_root)
    _publish("finished-unread", legacy_registry.PublicationState.RESULT_COMPLETED, 1, state_root)
    _write_projection(
        state_root,
        [_row(_RELEASED, 3), _row(_SAME_LABEL_LIVE, 1), _row("next-turn", 2), _row("finished-unread", 1)],
    )
    result_path = shared_layout.results_directory(_ROOT, state_root) / "finished-unread.json"
    result_path.parent.mkdir(parents=True)
    legacy_status_files.publish_result(
        result_path, {"status": "completed", "turn_seq": 1, "finalized_at": "2026-11-29T00:00:01+00:00"}
    )

    sessions = status_reader.load_root(_ROOT, state_root).sessions

    assert sessions[_RELEASED]["status"] == "completed"
    assert sessions[_RELEASED]["owner_status_file"] == "root.json"
    assert sessions[_SAME_LABEL_LIVE]["status"] == "running"
    assert sessions["next-turn"]["status"] == "running"
    assert sessions["finished-unread"]["status"] == "completed"
    assert sessions["finished-unread"]["registry_superseded"] is True
    ownership = status_reader.load_root(_ROOT, state_root, reconcile_registry=False).sessions
    assert ownership[_RELEASED]["status"] == "running"
    assert {item: row["owner_status_file"] for item, row in ownership.items()} == {
        item: row["owner_status_file"] for item, row in sessions.items()
    }

    listed = session_listing.list_groups(human=False, root_session_id=_ROOT, include_terminated=False)
    shown = {session["session_id"]: session for _root, rows in listed for session in rows}
    # 解放済みの担当は一覧から消え、同名の稼働中の担当、新しいturn、未回収の終了時の結果は残る。 pyfltr: allow-comment
    assert set(shown) == {_SAME_LABEL_LIVE, "next-turn", "finished-unread"}
    assert shown["finished-unread"]["result_available"] is True
    assert shown["finished-unread"]["status"] == "completed"
    assert admission.observe(state_root).working_sessions == (_SAME_LABEL_LIVE, "next-turn")
    [screen_root] = session_listing.serve_agent_listing(include_terminated=False)
    assert {child["id"]: child["running"] for child in screen_root["children"]} == {
        _SAME_LABEL_LIVE: True,
        "next-turn": True,
        "finished-unread": False,
    }
    assert "name" not in screen_root and screen_root["status"] == "不明"
    # スーパーバイザーが起動した担当の根は、会話の記録がなくても何の根かを示す。 pyfltr: allow-comment
    directory = orchestrator_identity.supervisor_directory(state_root)
    directory.mkdir(parents=True)
    (directory / "state.json").write_text(json.dumps({"supervisor_id": _ROOT}), encoding="utf-8")
    [stopped] = session_listing.serve_agent_listing(include_terminated=False)
    assert (stopped.get("name"), stopped["status"]) == ("process-loop", "終了")
    process = process_identity.ProcessIdentity.of(os.getpid())
    assert process is not None
    (directory / "runner.json").write_text(json.dumps({"process": process.payload()}), encoding="utf-8")
    [running] = session_listing.serve_agent_listing(include_terminated=False)
    assert (running.get("name"), running["status"]) == ("process-loop", "稼働中")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["send", "replace"])
async def test_ended_agent_waiting_to_continue_is_running_everywhere(state_root: pathlib.Path, kind: str) -> None:
    """終わった担当が、追送か交代を頼まれて同時稼働数の空きを待つ間も、どの画面でも動作中と示す。  pyfltr: allow-comment"""
    _write_projection(state_root, [])
    now = agents_db.now()
    row = {"turn_seq": 1, "status": "completed", "label": "作業", "engine": "claude", "started_at": now, "updated_at": now}

    resume = service_state._StateCodec().encode(SessionResumeState("first", "/work", None, None, engine="claude"))

    def seen() -> set[str]:
        (listed,) = progress_agents.read()
        found = {str((agents_db.read("a2-one") or {})["status"]), str(listed.row["status"])}
        for ended in (False, True):
            groups = session_listing.list_groups(human=False, root_session_id=_ROOT, include_terminated=ended)
            found.update(str(session["status"]) for _root, rows in groups for session in rows)
            screen = [
                child for root in session_listing.serve_agent_listing(include_terminated=ended) for child in root["children"]
            ]
            found.update("running" if child["running"] else "completed" for child in screen)
            assert len(screen) == sum(len(rows) for _root, rows in groups) == int(ended or "running" in found)
        return found

    with agents_db.connect() as connection:
        opening = agents_db.create(
            connection,
            agent_id="a2-one",
            owner_root=_ROOT,
            owner_writer="root.json",
            launcher=_ROOT,
            parent_id=None,
            cwd="/work",
            caller={"environment": {}},
            plugin_root="/plugin",
            launch={},
            row=row,
        )
        agents_db.update(connection, "a2-one", state="active", conv_id="first", resume=resume)
        agents_db.finish_turn(connection, "a2-one", turn_seq=1, row=row, result=None, answers={opening: {}})
        assert seen() == {"completed"}
        request = (
            agents_db.post(connection, "a2-one", "send", {"prompt": "続き"})
            if kind == "send"
            else agents_db.request_replacement(
                connection,
                "a2-one",
                {},
                owner_root=_ROOT,
                owner_writer="root.json",
                launcher=_ROOT,
                parent_id=None,
                caller=None,
                plugin_root="/plugin",
            )
        )
        assert request is not None
        assert seen() == {"running"}
        with pytest.raises(ActionableError, match="running turn"):
            await runner_client.stop("a2-one")
        assert [waiting["kind"] for waiting in agents_db.open_requests(connection, "a2-one")] == [kind]
        agents_db.answer(connection, request, {})
        assert seen() == {"completed"}


def test_registry_end_status_over_all_publication_orders(state_root: pathlib.Path) -> None:
    """同じIDの次のturn、終端と解放の公開順を有界に列挙する。 pyfltr: allow-comment

    後の正当な稼働は稼働中のまま残し、古い稼働だけを終端と判定することを確かめる。

    古い版の管理サービスは、古いturnの公開と、解放済みの同じturnの公開を拒否したので、その順は書かない。
    """
    events = (("terminal", 1), ("running", 2), ("terminal", 2), ("release", None))
    cases = 0
    for length in range(len(events) + 1):
        for order in itertools.permutations(events, length):
            identifier = f"order-{cases}"
            cases += 1
            _publish(identifier, legacy_registry.PublicationState.PENDING_RUNNING, 1, state_root)
            version, turn, kind = 2, 1, "running"
            for event, event_turn in order:
                if event == "release":
                    legacy_registry.release(identifier, reason="retention_expired", state_root=state_root)
                    version = 3
                    continue
                assert event_turn is not None
                publication = (
                    legacy_registry.PublicationState.PENDING_RUNNING
                    if event == "running"
                    else legacy_registry.PublicationState.RESULT_COMPLETED
                )
                if not (turn > event_turn or version == 3 and turn == event_turn):
                    _publish(identifier, publication, event_turn, state_root)
                    version, turn, kind = 2, event_turn, event
            for row_turn in (1, 2, 3):
                ended = (version == 3 or kind == "terminal") and turn >= row_turn
                observed = status_reader.registry_end_status(identifier, row_turn, state_root)
                assert (observed is not None) == ended, (order, row_turn, observed)
    assert cases == 65
