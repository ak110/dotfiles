from __future__ import annotations

import json
import os
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import commands, session_listing, state
from agent_toolkit._common import delegated_session, session_registry, session_registry_state
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing import legacy_registry, manager_conversation, runner_support
from agent_toolkit._testing.agents_server_commands_support import _human_environment
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    _resume_test_manager,
    install_backend,
    strip_released_resume_info,
)

RELEASED = "0f3c3a52-7d4b-4a37-9f7e-6a3c2b1d0e01"


class _ConnectionBackend(FakeBackend):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.connections: list[str | None] = []

    async def resume(self, *args: Any, **kwargs: Any) -> state.SessionState:
        self.connections.append(kwargs.pop("connection_kind", None))
        return await super().resume(*args, **kwargs)


def _publish_released(*, connection: str | None = "subscription", cwd: str = "/worktree", session_id: str = RELEASED) -> None:
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        engine="claude",
        claude_connection=connection,
        cwd=cwd,
        turn_seq=2,
        owner_root_session_id="root-session",
        launch_info=session_registry.LaunchInfo(label="lane-01-exec-review"),
    )
    legacy_registry.release(session_id, reason="retention_expired")


@pytest.mark.usefixtures("session_environment")
def test_show_and_list_report_a_released_session_that_can_continue(capsys: pytest.CaptureFixture[str]) -> None:
    _publish_released()

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "show", RELEASED])
    shown = json.loads(capsys.readouterr().out)
    assert shown["session_id"] == RELEASED and shown["status"] == "completed"
    assert shown["released"]["reason"] == "retention_expired"
    assert shown["released"]["next_action"] == session_listing.RELEASED_NEXT_ACTION

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list", "--include-terminated"])
    listed = capsys.readouterr().out
    assert RELEASED in listed and listed.count(session_listing.RELEASED_ACTION) == 2

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])
    assert RELEASED not in capsys.readouterr().out, "終了を含めない一覧には出さない"


@pytest.mark.usefixtures("session_environment")
def test_watch_lists_the_same_released_sessions_as_the_list(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _publish_released()
    _human_environment(monkeypatch)
    monkeypatch.setattr(session_listing.session_activity, "living_root_session_ids", lambda: frozenset({"root-session"}))
    monkeypatch.setattr(commands.sys.stdout, "isatty", lambda: True)

    def interrupt(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(commands.time, "sleep", interrupt)
    shown = []
    for flags in (["--include-terminated"], ["--watch", "--include-terminated"], ["--watch"]):
        with pytest.raises(SystemExit, match="0"):
            atk.main(["agents", "list", *flags])
        shown.append("lane-01-exec-review" in capsys.readouterr().out)
    assert shown == [True, True, False]


@pytest.mark.parametrize("released", [False, True], ids=["collected", "released"])
@pytest.mark.usefixtures("session_environment")
def test_show_keeps_the_redacted_error_of_a_failed_session(capsys: pytest.CaptureFixture[str], released: bool) -> None:
    recorded = json.dumps({"message": "Not logged in password=fake-recorded", "apiErrorStatus": 401})
    legacy_registry.publish(
        RELEASED,
        state=legacy_registry.PublicationState.RESULT_FAILED,
        engine="claude",
        claude_connection="subscription",
        cwd="/worktree",
        turn_seq=2,
        owner_root_session_id="root-session",
        launch_info=session_registry.LaunchInfo(label="lane", prompt="依頼", terminal_error=recorded),
    )
    if released:
        legacy_registry.release(RELEASED, reason="stopped")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "show", RELEASED])
    out = capsys.readouterr().out
    shown = json.loads(out)
    assert shown["status"] == "failed" and ("released" in shown) is released
    assert shown["error"]["apiErrorStatus"] == 401 and "Not logged in" in shown["error"]["message"]
    assert "fake-recorded" not in out


@pytest.mark.usefixtures("session_environment")
def test_show_does_not_report_the_previous_error_while_running() -> None:
    legacy_registry.publish(
        RELEASED,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd="/worktree",
        turn_seq=3,
        launch_info=session_registry.LaunchInfo(label="lane", terminal_error='{"message": "前のターンの失敗"}'),
    )
    row = session_listing.registry_session(RELEASED, "root-session")
    assert row is not None and "error" not in row


@pytest.mark.usefixtures("session_environment")
def test_a_released_session_without_resume_information_stays_unknown(capsys: pytest.CaptureFixture[str]) -> None:
    _publish_released(connection=None)
    strip_released_resume_info(RELEASED)
    resolution = session_registry.resolve(RELEASED)
    assert resolution.state is session_registry.Resolution.RELEASED
    assert not session_registry_state.resumable_after_release(resolution)

    with pytest.raises(SystemExit, match="2"):
        atk.main(["agents", "show", RELEASED])
    assert capsys.readouterr().err.startswith(f"失敗: unknown session: {RELEASED}\n{Check.MISTAKE}\n{NEXT_ACTION_PREFIX}")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list", "--include-terminated"])
    assert RELEASED not in capsys.readouterr().out


@pytest.mark.usefixtures("session_environment")
@pytest.mark.parametrize("columns", [80, 160])
def test_watch_omits_the_oldest_released_sessions_to_fit_the_screen(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], columns: int
) -> None:
    sessions = [f"0f3c3a52-7d4b-4a37-9f7e-6a3c2b1d{index:04x}" for index in range(session_listing.ENDED_LIMIT)]
    for session_id in sessions:
        _publish_released(session_id=session_id)
    lines = 11
    monkeypatch.setattr(commands.shutil, "get_terminal_size", lambda *_args, **_kwargs: os.terminal_size((columns, lines)))
    monkeypatch.setattr(commands.sys.stdout, "isatty", lambda: True)

    def stop(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(commands.time, "sleep", stop)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list", "--watch", "--include-terminated"])
    frame = capsys.readouterr().out.split(commands._CLEAR_SCREEN)[1].removesuffix("\n")
    shown = [session_id for session_id in sessions if session_id in frame]
    assert shown and shown == sessions[-len(shown) :], "解放が新しいものを残す"
    assert f"終了が古い担当{len(sessions) - len(shown)}件を省いた" in frame
    used = sum(max(commands._line_count(line, columns), 1) for line in frame.split("\n"))
    assert used == (lines - 1 if columns == 80 else lines), "80桁は1件が2行のため1行余る"
    assert all("lane-01" in line for line in frame.split("\n") if any(item in line for item in shown))


@pytest.mark.usefixtures("session_environment")
def test_list_keeps_only_the_recently_released_sessions(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = [f"0f3c3a52-7d4b-4a37-9f7e-6a3c2b1d{index:04x}" for index in range(session_listing.ENDED_LIMIT + 5)]
    for session_id in sessions:
        _publish_released(session_id=session_id)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list", "--include-terminated"])
    out = capsys.readouterr().out
    assert [session_id for session_id in sessions if session_id in out] == sessions[5:], "解放が新しいものを残す"
    assert f"終了が古い担当5件を省いた。{session_listing.ENDED_OMITTED_NEXT_ACTION}" in out

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    monkeypatch.setenv("AI_AGENT", "1")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list", "--include-terminated"])
    listed = json.loads(capsys.readouterr().out)
    assert sorted(row["session_id"] for row in listed["sessions"] if "released" in row) == sessions[5:]
    assert listed["ended_omitted"] == {"count": 5, "next_action": session_listing.ENDED_OMITTED_NEXT_ACTION}


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_a_released_claude_session_continues_by_send_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    async with _resume_test_manager(monkeypatch, tmp_path) as (manager, _):
        backend = _ConnectionBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        _publish_released(cwd=str(tmp_path))
        manager_conversation.adopt(manager, RELEASED)
        response = await manager.send_message(RELEASED, "続行")
        assert response["delivery"] == "reply_started"
        assert backend.resume_calls == [RELEASED] and backend.connections == ["subscription"]
        await manager.close()


def test_subject_sees_only_its_own_sessions(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    runner_support.add_child("a2-child", None, status="completed", label="親の結果")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "subject")
    with monkeypatch.context() as subject:
        subject.setenv(delegated_session.EVALUATION_SUBJECT_ENV, "1")
        with pytest.raises(SystemExit, match="^0$"):
            atk.main(["agents", "list", "--include-terminated"])
        assert "a2-child" not in capsys.readouterr().out
        with pytest.raises(SystemExit, match="^2$"):
            atk.main(["agents", "show", "a2-child"])
        assert not capsys.readouterr().out
        with pytest.raises(SystemExit, match="^4$"):
            atk.main(["agents", "wait", "--root-session-id", "root-session"])
        assert "評価の被験" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="^0$"):
        atk.main(["agents", "show", "a2-child"])
    assert json.loads(capsys.readouterr().out)["result_available"]
