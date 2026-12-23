from __future__ import annotations

import asyncio
import json
import os
import pathlib
import threading
import time
import types

import pytest

from agent_toolkit._agents_server import effort_control
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._common import effort_requests, session_layout, session_registry
from agent_toolkit._testing import legacy_service_requests


@pytest.mark.parametrize("engine", ["agy", "opencode"])
@pytest.mark.parametrize("initially_visible", [True, False])
@pytest.mark.asyncio
async def test_cli_without_conversation_environment_resolves_only_own_executor(engine, initially_visible, monkeypatch):
    session = _session()
    session.engine = engine
    session.attach_executor(os.getpid())
    session.publish_registration()
    legacy_service_requests.declare_effort_receiver("child")
    directory = session_layout.status_directory("test-root")
    directory.mkdir(parents=True)
    projection = directory / "root.json"
    visible = json.dumps({"sessions": [{"session_id": "child"}]})
    projection.write_text(visible if initially_visible else '{"sessions": []}', encoding="utf-8")
    environment = {"AGENT_TOOLKIT_OWNER_SESSION": "test-root", "AGENT_TOOLKIT_DELEGATED_SESSION": "1"}
    waiting = threading.Event()
    sleep = time.sleep

    def observe_wait(seconds):
        waiting.set()
        sleep(seconds)

    monkeypatch.setattr(effort_requests.time, "sleep", observe_wait)
    request = asyncio.create_task(asyncio.to_thread(effort_requests.request, "up", None, environment))
    try:
        if not initially_visible:
            assert await asyncio.to_thread(waiting.wait, 3)
            assert not legacy_service_requests.pending("effort")
            projection.write_text(visible, encoding="utf-8")
        while not (pending := await asyncio.to_thread(legacy_service_requests.pending, "effort")):
            await asyncio.sleep(0)
        packet = json.loads(pending[0].read_text(encoding="utf-8"))
        assert (packet["session_id"], packet["actor"], packet["direction"]) == ("child", "child", "up")
        legacy_service_requests.answer(pending[0], {"session_id": "child", "effort": "medium"})
        assert await asyncio.shield(request) == {"session_id": "child", "effort": "medium"}
    finally:
        await asyncio.gather(request, return_exceptions=True)
    other = SessionState("other", "/work", engine=engine, model_type="review", publish_registry=True)
    other.attach_executor(os.getpid())
    other.publish_registration()
    (directory / "root.json").write_text(
        json.dumps({"sessions": [{"session_id": "child"}, {"session_id": "other"}]}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="呼出元の会話ID"):
        effort_requests.request("up", None, environment)
    with pytest.raises(ValueError, match="呼出元の会話ID"):
        effort_requests.request("up", None, {"AGENT_TOOLKIT_OWNER_SESSION": "unrelated-root"})


def _session(cwd="/work"):
    session = SessionState(session_id="child", cwd=cwd, model="test-model", effort="low", model_type="review", turn_seq=1)
    session.publish_registry = True
    session.launcher_session_id = "parent"
    session.publish_registration()
    legacy_service_requests.declare_effort_receiver("child")
    return session


async def _catalog(_engine):
    return [
        {
            "model": "test-model",
            "supportedReasoningEfforts": [{"reasoningEffort": value} for value in ("low", "medium", "high")],
        }
    ]


@pytest.mark.parametrize(
    ("launch_kind", "model_type"),
    [("explore", "chores"), ("shell", "chores"), ("write", "write"), ("delegate", "cli")],
)
@pytest.mark.asyncio
async def test_levels_are_refused_outside_the_supported_launches(launch_kind, model_type):
    session = _session()
    session.launch_kind, session.model_type = launch_kind, model_type
    with pytest.raises(ValueError, match="task/delegate"):
        await effort_control.supported_levels(session, _catalog, time.monotonic() + 30)


@pytest.mark.asyncio
async def test_failed_application_does_not_change_effort():
    session = _session()

    async def fail(_session, _value):
        raise LookupError("SDK control refused")

    levels = await effort_control.supported_levels(session, _catalog, time.monotonic() + 30)
    with pytest.raises(LookupError, match="SDK control refused"):
        await effort_control.change(session, "up", "parent", levels, fail, time.monotonic() + 30)
    assert session.effort == "low" and not session.effort_history


def test_persistent_read_denial_is_reported_with_path_and_error(monkeypatch):
    """応答の読取拒否が期限まで続けば、期限切れに応答のパスと最後のOSエラーを加え、現在値の確認と再送しない案内を残す。"""
    _session()
    original_read = pathlib.Path.read_text
    denied: list[pathlib.Path] = []

    def read_text(self, *args, **kwargs):
        if self.name.endswith(".effort-request-result"):
            denied.append(self)
            raise PermissionError(13, "modeled permanent EACCES", str(self))
        return original_read(self, *args, **kwargs)

    ticks = iter(range(10_000))
    clock = types.SimpleNamespace(monotonic=lambda: float(next(ticks)), sleep=lambda _seconds: None)
    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    monkeypatch.setattr(effort_requests, "time", clock)
    with pytest.raises(TimeoutError) as raised:
        effort_requests.request("up", "child", {"CODEX_THREAD_ID": "parent"})
    message = str(raised.value)
    (request,) = session_registry.registry_directory().glob("*.effort-*")
    assert set(denied) == {request.with_suffix(".effort-request-result")}
    assert f"応答ファイル{denied[0]}を読めなかった" in message and "modeled permanent EACCES" in message
    assert "atk agents show" in message and "再送しない" in message
    packet = json.loads(original_read(request, encoding="utf-8"))
    assert request.suffix == ".effort-request" and packet["request_id"] == request.stem and "result" not in packet


@pytest.mark.parametrize("actor", ["sibling", "grandparent"])
def test_cli_refuses_nonowners_before_writing_request(actor):
    _session()
    with pytest.raises(ValueError, match="直接の親"):
        effort_requests.request("up", "child", {"CODEX_THREAD_ID": actor})
    assert not list(session_registry.registry_directory().glob("*.effort-request"))


@pytest.mark.asyncio
async def test_self_change_resumes_only_once_after_turn_end():
    session = _session()
    session.reserve_effort_resume(session.turn_seq)
    sent = []

    async def send(current, body):
        assert not current.result_available
        sent.append((current.session_id, body))
        return {"delivery": "reply_started"}

    await effort_control.resume_changed({"child": session}, send)
    assert not sent
    session.status = "completed"
    session.record_turn_completed()
    assert not session.result_available
    await effort_control.resume_changed({"child": session}, send)
    await effort_control.resume_changed({"child": session}, send)
    assert len(sent) == 1 and sent[0][0] == "child"
    assert session.effort_resume_turn is None


@pytest.mark.asyncio
async def test_independent_next_turn_consumes_self_resume_reservation():
    session = _session()
    session.reserve_effort_resume(0)

    async def unexpected(_session, _prompt):
        raise AssertionError("別経路で開始したturnへ重複送信した")

    await effort_control.resume_changed({"child": session}, unexpected)
    assert session.effort_resume_turn is None


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_effort_resume_releases_result_after_interrupt_or_send_failure(interrupted):
    session = _session()
    session.reserve_effort_resume(session.turn_seq)
    session.status = "completed"
    session.record_turn_completed()
    session.interrupt_requested = interrupted
    sent = []

    async def unavailable(current, _body):
        assert not current.result_available
        sent.append(current.session_id)
        raise RuntimeError("再開の送信に失敗")

    await effort_control.resume_changed({"child": session}, unavailable)
    await effort_control.resume_changed({"child": session}, unavailable)

    assert sent == ([] if interrupted else ["child"])
    assert session.effort_resume_turn is None and not session.effort_resuming
    assert session.result_available
    # 予約の取消で結果が公開できる状態になったturnは、公開に使う終了時刻を持つ。  pyfltr: allow-comment
    assert session.finalized_at is not None
    if not interrupted:
        assert session.error["message"] == "再開の送信に失敗"


@pytest.mark.parametrize("fault", ["missing", "version", "owner", "generation"])
def test_cli_refuses_unverified_receiver_without_saving(fault):
    _session()
    path = session_registry.registry_directory() / "child.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    if fault == "missing":
        payload.pop("effort_receiver")
    elif fault == "version":
        payload["effort_receiver"]["version"] = 2
    elif fault == "owner":
        payload["effort_receiver"]["process"]["pid"] += 1
    else:
        payload["processes"][0]["create_time"] += 1
        payload["processes"][0].pop("start_id", None)
        payload["effort_receiver"]["process"] = payload["processes"][0]
    before = json.dumps(payload)
    path.write_text(before, encoding="utf-8")
    result = effort_requests.request("up", "child", {"CODEX_THREAD_ID": "parent"})
    assert result["request_sent"] is False and result["error"] and result["next_action"]
    assert path.read_text(encoding="utf-8") == before
    assert not list(path.parent.glob("*.effort-request"))
