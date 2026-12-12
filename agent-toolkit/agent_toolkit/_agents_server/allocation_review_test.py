from __future__ import annotations

import asyncio
import itertools
import json
import os
import time
import uuid
from unittest.mock import Mock

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import allocation_review, mcp_tools, service_transport
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_context import ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._atk import usage_control
from agent_toolkit._atk.loop import periodic, supervisor_lines
from agent_toolkit._common import runtime_environment, usage_allocation, usage_observation
from agent_toolkit._hooks import rules_context
from agent_toolkit._testing.config_support import _isolate_platformdirs

__all__ = ["_isolate_platformdirs"]


def _save(tmp_path):
    result = usage_control.review("claim", None)
    decision = {
        "reason": "短い枠の回復後に使う",
        "next_review_at": time.time() + 900,
        "concurrency": 2,
        "limits": [{"engine": "codex", "wait": "five-hour"}, {"engine": "claude", "wait": "always", "reserve_percent": 5}],
    }
    path = tmp_path / "decision.json"
    path.write_text(json.dumps({"claim": result["claim"], "decision": decision}))
    return usage_control.review("commit", path)


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_start_keeps_running_while_one_review_is_pending(tmp_path, monkeypatch):
    caller = runtime_environment.CallerContext(
        {
            "CODEX_THREAD_ID": str(uuid.uuid4()),
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "LOCALAPPDATA": str(tmp_path),
            "APPDATA": str(tmp_path),
        },
        tmp_path,
    )
    pending = asyncio.Event()
    release = asyncio.Event()
    launches = []
    due_calls = Mock(wraps=usage_control.review_due)
    target = {
        "epoch": 1,
        "generation": "one",
        "process": service_transport.process_identity(os.getpid()),
        "server_instance": "test",
    }

    async def start(_manager, model_type, prompt, _cwd, **kwargs):
        role = kwargs.get("startup_document")
        if role is not None:
            launches.append(role.name)
            assert model_type == "review_fast" and "atk config allocation claim" in prompt
            pending.set()
            await release.wait()
            assert {row["origin"] for row in _save(tmp_path)["limits"]} == {"decision"}
        return {"session_id": str(uuid.uuid4()), "status": "completed", "label": "test"}

    monkeypatch.setattr(AgentsServerManager, "start", start)
    with runtime_environment.bind(caller):
        async with ServiceManagers(state_root=tmp_path) as managers:
            service = ServiceCoordinator(target, tmp_path / "services" / "agents-server", managers, Mock(), Mock())
            monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", managers)
            managers.review_on_start = allocation_review.on_start(service.start_requests, service.call_tool)
            monkeypatch.setattr(service, "_current", lambda: target)
            request = CallToolRequestParams(name="start", arguments={"cwd": str(tmp_path), "mode": "explore", "prompt": "調査"})
            assert usage_control.review_due()
            monkeypatch.setattr(usage_control, "review_due", due_calls)
            try:
                rejected = await service.call_tool(None, CallToolRequestParams(name="start", arguments={}))
                assert rejected.is_error and not service.start_requests.tasks
                results = await asyncio.gather(*(service.call_tool(None, request) for _ in range(3)))
                assert all(not result.is_error for result in results), results
                await asyncio.wait_for(pending.wait(), timeout=5)
                assert launches == ["allocation-review.subagent.md"]
            finally:
                release.set()
                await asyncio.gather(*service.start_requests.tasks)
            assert launches == ["allocation-review.subagent.md"]
            assert due_calls.call_count == 3
            assert not usage_control.review_due()
            assert usage_control.projection()["automatic_review"]["failures"] == 0


def test_stopped_only_until_observation_changes(monkeypatch):
    now = [time.time()]
    store = usage_allocation.Store(usage_observation.state_dir(), "fixture", clock=lambda: now[0])
    monkeypatch.setattr(usage_control, "local_store", lambda: store)

    def check(stopped):
        for message in (
            rules_context.compose_session_start("startup", delegated=False, host="codex"),
            supervisor_lines.periodic_line(periodic.Job("queue"), None),
        ):
            assert message and "allocation claim" not in message
            assert ("直すAWIを起こす" in message) is stopped

    def begin():
        snapshot = store.snapshot()
        return store.begin_review(usage_control.review_inputs(snapshot), "process", lambda _: True, snapshot)

    check(False)
    for index in range(3):
        assert begin()
        store.finish_review("process", usage_control.review_inputs(store.snapshot()), "保存なし")
        now[0] += 1799
        assert not begin()
        now[0] += 1
        check(index == 2)
    assert not begin()
    assert usage_control.projection()["automatic_review"]["failure_reason"] == "保存なし"
    observation = usage_allocation.Observation(engine="codex", account="test", observed_at=now[0], windows=())
    assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=(observation,))
    check(False)
    assert begin()


def test_short_sequences(tmp_path):
    for index, sequence in enumerate(itertools.product(("受付", "終了", "更新"), repeat=3)):
        now = [0.0]
        store = usage_allocation.Store(tmp_path, str(index), clock=lambda now=now: now[0])
        active = False
        failures = 0
        inputs = "initial"

        def begin(store=store, inputs=inputs):
            return store.begin_review(inputs, "live", lambda _: True, store.snapshot())

        for _ in range(2):
            assert begin()
            store.finish_review("live", inputs, "保存なし")
            now[0] += 1800
            failures += 1
        for event in sequence:
            if event == "受付":
                expected = not active and failures < 3
                assert begin(inputs=inputs) is expected
                active |= expected
            elif event == "終了":
                if active:
                    store.finish_review("live", inputs, "保存なし")
                    failures += 1
                    active = False
            else:
                inputs += "x"
                if failures >= 3:
                    failures = 0
            now[0] += 1800
        assert begin(inputs=inputs) is (not active and failures < 3)


def test_active_claim_and_review_owner_fence(tmp_path):
    now = [100.0]
    store = usage_allocation.Store(tmp_path, "env", clock=lambda: now[0])
    snapshot = store.snapshot()
    claim = store.claim(ttl=300, basis="old")
    assert claim
    assert not store.begin_review("new", "first", lambda _: True, snapshot)
    now[0] += 300
    assert store.begin_review("new", "first", lambda _: True, snapshot)
    now[0] += 1800
    assert not store.begin_review("new", "second", lambda _: True, snapshot)
    assert store.begin_review("new", "second", lambda _: False, snapshot)
    store.finish_review("first", "new", "旧世代")
    assert store.automatic_review().process == "second"
    assert store.automatic_review().failures == 1


def test_reject_missing_limits(tmp_path):
    ticket = usage_control.review("claim", None)["claim"]
    path = tmp_path / "incomplete.json"
    path.write_text(
        json.dumps({"claim": ticket, "decision": {"reason": "維持", "next_review_at": time.time() + 900, "concurrency": 1}})
    )
    with pytest.raises(ValueError, match="配分のJSON"):
        usage_control.review("commit", path)
    assert usage_control.local_store().snapshot().last_decision is None
