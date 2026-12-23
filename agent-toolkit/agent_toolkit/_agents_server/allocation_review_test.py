from __future__ import annotations

import asyncio
import itertools
import json
import os
import time
import uuid
from unittest.mock import Mock

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import allocation_review, caller_credentials, mcp_tools, runner_client, service_transport
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_context import ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._atk import usage_control, usage_materials
from agent_toolkit._atk.loop import periodic_notices
from agent_toolkit._common import agents_db, delegated_session, runtime_environment, usage_allocation, usage_observation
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


def _save_again(tmp_path):
    """確認担当と同じく`--reset-check`で所有を取り、判断を保存し直す。  pyfltr: allow-comment"""
    result = usage_control.review("claim", None, reset_check=True)
    saved = usage_control.local_store().snapshot().last_decision
    assert result["claim"] is not None and saved is not None
    decision = saved.decision.model_dump(mode="json", exclude={"basis"})
    decision["next_review_at"] = time.time() + 900
    path = tmp_path / "decision-again.json"
    path.write_text(json.dumps({"claim": result["claim"], "decision": decision}))
    return usage_control.review("commit", path)


def _review_saves(tmp_path):
    """見直し担当が判断を保存する。  pyfltr: allow-comment

    保存済みの判断が新しい間も保存できるよう、2回目からは確認担当と同じ所有を使う。
    """
    if usage_control.local_store().snapshot().last_decision is None:
        return _save(tmp_path)
    return _save_again(tmp_path)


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


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_submitted_start_keeps_its_request_id_when_a_review_is_due(tmp_path, monkeypatch):
    """要求IDから決まる担当のIDを、同時に始まる見直しの担当が先に使わない。  pyfltr: allow-comment"""
    caller = runtime_environment.CallerContext(
        {
            "CODEX_THREAD_ID": str(uuid.uuid4()),
            **dict.fromkeys(("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"), str(tmp_path)),
        },
        tmp_path,
    )
    target = {
        "epoch": 1,
        "generation": "one",
        "process": service_transport.process_identity(os.getpid()),
        "server_instance": "test",
    }
    agents: dict[str, str] = {}
    reviewed = asyncio.Event()

    async def start(_manager, _mode, _prompt, _cwd, *, startup_document=None, **_kwargs):
        if startup_document is None:
            # 見直しが先に担当を作る順序にする。  pyfltr: allow-comment
            await asyncio.wait_for(reviewed.wait(), timeout=5)
        submitted = runner_client.REQUEST_ID.get()
        agent_id = agents_db.new_agent_id() if submitted is None else runner_client.submitted_agent_id(submitted)
        assert agent_id not in agents, "見直しと頼まれた起動が同じIDの担当を作る"
        agents[agent_id] = "requested" if startup_document is None else startup_document.name
        reviewed.set()
        return {"session_id": agent_id, "status": "completed", "label": "test"}

    monkeypatch.setattr(runner_client, "start", start)
    request_id = str(uuid.uuid4())
    submit = CallToolRequestParams(
        name="start_submit",
        arguments={
            "request_id": request_id,
            "arguments": {"cwd": str(tmp_path), "mode": "explore", "prompt": "調査"},
        },
    )
    with runtime_environment.bind(caller):
        async with ServiceManagers(state_root=tmp_path) as managers:
            service = ServiceCoordinator(target, tmp_path / "services" / "agents-server", managers, Mock(), Mock())
            monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", managers)
            managers.review_on_start = allocation_review.on_start(service.start_requests, service.call_tool)
            monkeypatch.setattr(service, "_current", lambda: target)
            assert usage_control.review_due()
            assert not (await service.call_tool(None, submit)).is_error
            while service.start_requests.tasks:
                await asyncio.gather(*service.start_requests.tasks)
            status = await service.call_tool(
                None, CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
            )
    assert status.structured_content["request_status"] == "started", status
    assert agents[status.structured_content["session_id"]] == "requested"
    assert "allocation-review.subagent.md" in agents.values()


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


@pytest.mark.asyncio
async def test_rejected_start_keeps_the_rejection_reason(tmp_path):
    from mcp.types import CallToolResult, TextContent

    caller = runtime_environment.CallerContext({"CODEX_THREAD_ID": str(uuid.uuid4()), "HOME": str(tmp_path)}, tmp_path)
    requests = []

    async def dispatch(_context, request):
        requests.append(request)
        return CallToolResult(
            content=[TextContent(type="text", text="起動できる候補がない:\n  claude: Claude週次枠の保護（閾値=50%）")],
            is_error=True,
        )

    with runtime_environment.bind(caller):
        result = await allocation_review._run(dispatch)  # noqa: SLF001
    assert [request.name for request in requests] == ["start"]
    assert result.reason == "見直しのstart要求が拒否された: 起動できる候補がない: claude: Claude週次枠の保護（閾値=50%）"


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_review_does_not_belong_to_the_agent_whose_start_triggered_it(tmp_path, monkeypatch):
    """契機になった起動の親の担当、オーケストレーターの印、接続の認証を引き継がない。  pyfltr: allow-comment"""
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: True)
    inherited = {
        agents_db.AGENT_ENV: "a2-parent",
        agents_db.RUN_ENV: "run",
        delegated_session.RERUN_CALLER: "orchestrator",
        "ANTHROPIC_API_KEY": "dummy-connection-key",
    }
    caller = runtime_environment.CallerContext({"HOME": str(tmp_path), **inherited}, tmp_path)
    seen = []

    async def dispatch(_context, _request):
        seen.append(inherited.keys() & runtime_environment.environment().keys())
        return CallToolResult(content=[], is_error=True)

    with runtime_environment.bind(caller):
        await allocation_review._run(dispatch)  # noqa: SLF001
    assert seen == [set()]


_W = 2_000_000_000.0


@pytest.mark.parametrize(
    ("checked", "after", "launched"),
    [
        (None, ("a", _W, False), True),
        (None, ("a", _W, True), True),
        (("a", _W, False), ("a", _W, True), True),
        (("a", _W, True), ("a", _W, False), True),
        (("a", _W, False), ("a", _W + 86400, False), True),
        (("a", _W, False), ("b", _W, False), True),
        (("a", _W, True), ("a", _W, True), False),
        (("a", _W, False), ("a", _W, False), False),
        (("a", _W, True), ("a", _W + 1, True), False),
        (("a", _W, False), ("a", _W - 1, False), False),
        (None, None, False),
    ],
    ids=[
        "週窓の最初の判断が使う",
        "週窓の最初の判断が温存",
        "温存を選んだ",
        "温存をやめた",
        "全体リセットで週窓が変わった",
        "アカウントが替わった",
        "温存を保った",
        "使うを保った",
        "温存を保ち解除予定が1秒揺れた",
        "使うを保ち解除予定が1秒揺れた",
        "確かめる判断が無い",
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_reset_check_runs_for_the_first_and_changed_choice_of_a_window(tmp_path, monkeypatch, checked, after, launched):
    """週窓ごとの最初の判断と、温存の選択が変わった判断だけを別の会話で確かめる。  pyfltr: allow-comment"""
    allocation_review._record_checked(checked)  # noqa: SLF001
    roles = []

    async def run(_dispatch, role="allocation-review"):
        roles.append(role)
        _review_saves(tmp_path)
        return allocation_review._Result("判断を保存せずに終了（completed）")  # noqa: SLF001

    async def dispatch(_context, _request):
        raise AssertionError("_runを置き換えたので起動要求は送らない")

    monkeypatch.setattr(allocation_review, "_begin", lambda _process: True)
    monkeypatch.setattr(allocation_review, "_finish", lambda _process, _reason, _session: None)
    monkeypatch.setattr(allocation_review, "_run", run)
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: after)
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == (["allocation-review", "allocation-reset-check"] if launched else ["allocation-review"])
    assert allocation_review._checked() == (after if launched else checked)  # noqa: SLF001


@pytest.mark.parametrize("status", ["failed", "killed"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_failed_reset_check_is_retried_by_the_next_review(tmp_path, monkeypatch, status):
    """確認担当が完了しなければ確かめ終えたと記録せず、次の見直しで確かめ直す。  pyfltr: allow-comment"""
    roles = []

    async def run(_dispatch, role="allocation-review"):
        roles.append(role)
        _review_saves(tmp_path)
        return allocation_review._Result(f"判断を保存せずに終了（{status if role != 'allocation-review' else 'completed'}）")  # noqa: SLF001

    async def dispatch(_context, _request):
        raise AssertionError("_runを置き換えたので起動要求は送らない")

    monkeypatch.setattr(allocation_review, "_begin", lambda _process: True)
    monkeypatch.setattr(allocation_review, "_finish", lambda _process, _reason, _session: None)
    monkeypatch.setattr(allocation_review, "_run", run)
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: ("a", _W, False))
    for _ in range(2):
        await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == ["allocation-review", "allocation-reset-check"] * 2
    assert allocation_review._checked() is None  # noqa: SLF001


@pytest.mark.parametrize(
    ("saves", "window_after"),
    [(False, _W), (True, _W + 86400)],
    ids=["確認担当が保存せずに終了", "確認中に週窓が変わった"],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_reset_check_is_recorded_only_when_the_checker_confirmed_the_window(tmp_path, monkeypatch, saves, window_after):
    """確認担当が今の週窓の判断を保存し直した時だけ確かめ終えたと記録する。  pyfltr: allow-comment

    それ以外は記録せず、次の見直しで起動し直す。
    """
    roles = []
    choice = {"value": ("a", _W, False)}

    async def run(_dispatch, role="allocation-review"):
        roles.append(role)
        if role == "allocation-review":
            _review_saves(tmp_path)
        else:
            if saves:
                _save_again(tmp_path)
            choice["value"] = ("a", window_after, False)
        return allocation_review._Result("判断を保存せずに終了（completed）")  # noqa: SLF001

    async def dispatch(_context, _request):
        raise AssertionError("_runを置き換えたので起動要求は送らない")

    monkeypatch.setattr(allocation_review, "_begin", lambda _process: True)
    monkeypatch.setattr(allocation_review, "_finish", lambda _process, _reason, _session: None)
    monkeypatch.setattr(allocation_review, "_run", run)
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: choice["value"])
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert allocation_review._checked() is None  # noqa: SLF001
    choice["value"] = ("a", _W, False)
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == ["allocation-review", "allocation-reset-check"] * 2


@pytest.mark.parametrize("outcome", ["拒否", "保存せずに終了"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_review_that_saved_nothing_keeps_its_failure_and_starts_no_check(tmp_path, monkeypatch, outcome):
    """前の判断があっても、この見直しが保存しなければ確認担当を起動せず、見直しの失敗を数える。  pyfltr: allow-comment"""
    _save(tmp_path)
    roles = []
    store = usage_control.local_store()

    def begin(process):
        snapshot = store.snapshot()
        return store.begin_review(usage_control.review_inputs(snapshot), process, lambda _: True, snapshot)

    async def run(_dispatch, role="allocation-review"):
        roles.append(role)
        return allocation_review._Result(
            "見直しのstart要求が拒否された" if outcome == "拒否" else "判断を保存せずに終了（completed）"
        )  # noqa: SLF001

    async def dispatch(_context, _request):
        raise AssertionError("_runを置き換えたので起動要求は送らない")

    monkeypatch.setattr(allocation_review, "_begin", begin)
    monkeypatch.setattr(allocation_review, "_run", run)
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: ("a", _W, False))
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == ["allocation-review"]
    assert allocation_review._checked() is None  # noqa: SLF001
    review = store.automatic_review()
    assert review.failures == 1
    assert review.failure_reason is not None


def test_reset_check_claims_while_the_saved_decision_is_fresh(tmp_path):
    """確認担当は保存直後の有効な判断にも所有を取れ、通常の見直しは取れない。  pyfltr: allow-comment"""
    _save(tmp_path)
    assert usage_control.review("claim", None)["claim"] is None
    assert usage_control.review("claim", None, reset_check=True)["claim"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["success", "refused", "exception"])
@pytest.mark.parametrize(
    ("status", "saved", "confirmed", "expected"),
    [
        ("completed", True, True, ["allocation-review", "allocation-reset-check"]),
        ("completed", True, False, ["allocation-review"]),
        ("completed", False, False, []),
        ("failed", True, True, []),
        ("interrupted", True, True, []),
    ],
)
async def test_discard_saved_review_by_its_owner(tmp_path, monkeypatch, status, saved, confirmed, expected, stop):
    from mcp.types import CallToolResult

    choice = ("a", _W, False)
    revisions = iter([0, int(saved)])
    finished = []
    owners = {}
    stops = []
    checked = []
    monkeypatch.setattr(allocation_review, "_begin", lambda _process: True)
    monkeypatch.setattr(allocation_review, "_revision", lambda: next(revisions))
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: choice)
    monkeypatch.setattr(allocation_review, "_checked", lambda: None)
    monkeypatch.setattr(allocation_review, "_confirmed", lambda *_: choice if confirmed else None)
    monkeypatch.setattr(allocation_review, "_record_checked", checked.append)
    monkeypatch.setattr(allocation_review, "_finish", lambda *args: finished.append(args))

    async def dispatch(_context, request):
        caller = runtime_environment.current()
        assert caller is not None
        owner = caller.environment["CODEX_THREAD_ID"]
        if request.name == "start":
            role = request.arguments["subagent_md_path"]
            owners[role] = owner
            return CallToolResult(content=[], structured_content={"status": status, "session_id": role})
        stops.append((request.name, request.arguments["session_id"], owner))
        if stop == "exception":
            raise ConnectionRefusedError
        return CallToolResult(content=[], is_error=stop == "refused")

    with runtime_environment.bind(runtime_environment.CallerContext({"CODEX_THREAD_ID": "original"}, tmp_path)):
        await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert list(owners) == (["allocation-review", "allocation-reset-check"] if saved else ["allocation-review"])
    assert "original" not in owners.values()
    assert len(set(owners.values())) == len(owners)
    assert stops == [("stop", role, owners[role]) for role in expected]
    assert checked == ([choice] if confirmed and status == "completed" else [])
    assert finished == [("process", f"判断を保存せずに終了（{status}）", "allocation-review")]


def _fail_reviews(monkeypatch, outcomes):
    """(理由, 会話ID)の順に見直しを失敗させる。理由が無ければ管理サービスが途中で終了したことにする。  pyfltr: allow-comment"""
    now = [time.time() - 7200]
    store = usage_control.local_store()
    monkeypatch.setattr(store, "_clock", lambda: now[0])
    monkeypatch.setattr(usage_control, "local_store", lambda: store)
    for index, (reason, session) in enumerate(outcomes):
        snapshot = store.snapshot()
        inputs = usage_control.review_inputs(snapshot)
        assert store.begin_review(inputs, str(index), lambda _: False, snapshot)
        if reason is not None:
            store.finish_review(str(index), inputs, reason, session)
        now[0] += 1800
    return store, now


def _queue_notice():
    return periodic_notices.periodic_notice("queue")[1]


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_notice_tells_each_failure_before_and_after_the_stop(tmp_path, monkeypatch):
    first = "見直しのstart要求が拒否された: api_key=hidden-value " + "x" * 3000
    store, now = _fail_reviews(monkeypatch, [(first, None)])
    notice = _queue_notice()
    assert "1回続けて失敗している" in notice and "start要求が拒否された" in notice
    assert "hidden-value" not in notice and "x" * 200 not in notice
    assert usage_control.review_notice() is None
    for reason, session in (("判断を保存せずに終了（completed）", "session-2"), (None, None)):
        snapshot = store.snapshot()
        inputs = usage_control.review_inputs(snapshot)
        assert store.begin_review(inputs, "second", lambda _: False, snapshot)
        if reason:
            store.finish_review("second", inputs, reason, session)
        now[0] += 1800
    snapshot = store.snapshot()
    assert not store.begin_review(usage_control.review_inputs(snapshot), "third", lambda _: False, snapshot)
    notice = _queue_notice()
    assert "3回続けて失敗して止まっている" in notice and "再開する" in notice
    parts = [
        notice.index(text) for text in ("start要求が拒否された", "（completed）」（会話 session-2）", "管理サービスが終了」")
    ]
    assert parts == sorted(parts)
    assert "hidden-value" not in notice
    startup = usage_control.review_notice()
    assert startup and startup in notice


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_a_reason_saved_by_an_older_version_is_redacted_everywhere(monkeypatch):
    """旧版は理由の原文だけを保存し、各回の理由の表を持たない。  pyfltr: allow-comment"""
    store, _now = _fail_reviews(monkeypatch, [("理由", None)] * 3)
    raw = "見直しのstart要求が拒否された:\n api_key=hidden-value " + "x" * 3000
    with usage_observation.allocation_database(store._root, write=True) as db:  # noqa: SLF001
        assert db is not None
        db.execute("DELETE FROM review_failures")
        old = store._automatic(db).model_copy(update={"failure_reason": raw})  # noqa: SLF001
        store._save_automatic(db, old)  # noqa: SLF001
    shown = usage_control.projection()["automatic_review"]["failure_reason"]
    for text in (_queue_notice(), usage_control.review_notice(), shown):
        assert text and "start要求が拒否された" in text
        assert "hidden-value" not in text and "x" * 200 not in text
    assert shown is not None and len(shown) <= 200


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_the_saved_reason_is_redacted(monkeypatch):
    store, _now = _fail_reviews(monkeypatch, [("拒否: api_key=hidden-value " + "x" * 3000, None)])
    saved = store.automatic_review().failure_reason
    assert saved and "拒否" in saved and "hidden-value" not in saved and len(saved) <= 200


@pytest.mark.parametrize("resolution", ["入力の変化", "判断の保存"])
@pytest.mark.usefixtures("_isolate_platformdirs")
def test_notice_disappears_when_the_stop_is_resolved(tmp_path, monkeypatch, resolution):
    store, now = _fail_reviews(monkeypatch, [(f"理由{index}", f"session-{index}") for index in range(3)])
    assert "止まっている" in _queue_notice()
    if resolution == "入力の変化":
        row = usage_allocation.Observation(engine="codex", account="test", observed_at=now[0], windows=())
        assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=(row,))
    else:
        _save(tmp_path)
    assert "失敗" not in _queue_notice()
    assert usage_control.review_notice() is None
    snapshot = store.snapshot()
    inputs = usage_control.review_inputs(snapshot)
    now[0] += 1800
    assert store.begin_review(inputs, "next", lambda _: False, snapshot)
    store.finish_review("next", inputs, "解除後の失敗", "session-next")
    notice = _queue_notice()
    assert "1回続けて失敗している" in notice and "解除後の失敗" in notice and "理由2" not in notice


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_saved_review_clears_the_failures(tmp_path, monkeypatch):
    store, _ = _fail_reviews(monkeypatch, [("理由", "session")])
    snapshot = store.snapshot()
    inputs = usage_control.review_inputs(snapshot)
    assert store.begin_review(inputs, "next", lambda _: False, snapshot)
    _save(tmp_path)
    store.finish_review("next", inputs, "判断を保存せずに終了（completed）", "session-next")
    assert store.review_failures() == ()


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_failures_keep_the_state_readable_by_older_versions(monkeypatch):
    """旧版は未知の欄を拒むため、連続失敗の記録で`automatic_review`の欄を増やさない。  pyfltr: allow-comment"""
    store, _ = _fail_reviews(monkeypatch, [("旧版の理由", "session")])
    root = usage_observation.state_dir()
    with usage_observation.allocation_database(root, write=True) as db:
        assert db is not None
        (state,) = db.execute("SELECT state FROM automatic_review").fetchone()
        db.execute("DROP TABLE review_failures")
    assert set(json.loads(state)) == {
        "started_at",
        "retry_after",
        "process",
        "failures",
        "failure_reason",
        "stopped_on",
        "revision",
        "checked_until",
    }
    assert store.review_failures() == ()
    assert "旧版の理由" in _queue_notice()


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_claim_includes_active_wis_at_top_level(tmp_path, monkeypatch):
    notes = tmp_path / "notes"
    wi_dir = notes / "2026" / "12"
    wi_dir.mkdir(parents=True)
    (wi_dir / "20261221-100000-001.md").write_text(
        "---\ntarget_repo: github.com/ak110/dotfiles\ntype: awi\nstate: processing\n---\n\n# 進行中の重要修正\n",
        encoding="utf-8",
    )
    (wi_dir / "20261221-100000-002.md").write_text(
        "---\ntarget_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox\n---\n\n# 未着手の項目\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CODEX_THREAD_ID", str(uuid.uuid4()))
    claimed = usage_control.save_claim(work_revision=None, reset_check=False)
    assert claimed["materials"] is not None
    with open(claimed["materials"], encoding="utf-8") as stream:
        materials = json.load(stream)
    assert {"snapshot", "demand", "catalogs", "model_observations", "codex_global_resets", "active_wis"} <= set(materials)
    assert materials["active_wis"] == [
        {
            "filename": "20261221-100000-001.md",
            "target_repo": "github.com/ak110/dotfiles",
            "type": "awi",
            "summary": "# 進行中の重要修正",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_retry_refreshes_inputs_and_records_missing_input_detail(tmp_path, monkeypatch):
    from mcp.types import CallToolResult

    refreshed = []
    monkeypatch.setattr(usage_materials, "refresh_review_inputs", lambda: refreshed.append(True))
    monkeypatch.setattr(service_transport, "process_alive", lambda _: False)
    now = [time.time()]
    store = usage_control.local_store()
    monkeypatch.setattr(store, "_clock", lambda: now[0])
    monkeypatch.setattr(usage_control, "local_store", lambda: store)

    async def dispatch(_context, _request):
        return CallToolResult(
            content=[],
            structured_content={
                "status": "completed",
                "session_id": "review-1",
                "result": "状態: completed\n続行できない区分: inaccessible_input\n続行できない理由: catalogs.codexが未取得",
            },
        )

    caller = runtime_environment.CallerContext(
        {
            "CODEX_THREAD_ID": "caller",
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "LOCALAPPDATA": str(tmp_path),
            "APPDATA": str(tmp_path),
        },
        tmp_path,
    )
    with runtime_environment.bind(caller):
        await allocation_review._review("proc-1", dispatch)  # noqa: SLF001
        assert refreshed == []
        failures = store.review_failures()
        assert len(failures) == 1
        assert "inaccessible_input" in failures[0].reason and "catalogs.codex" in failures[0].reason
        now[0] += 1800
        await allocation_review._review("proc-2", dispatch)  # noqa: SLF001
        assert refreshed == [True]
        assert len(store.review_failures()) == 2
        notice = _queue_notice()
        assert "2回続けて失敗している" in notice and "inaccessible_input" in notice
