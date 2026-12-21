from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import os
import pathlib
import subprocess
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from typing import Any

import pytest

# MCPの起動・終了境界と共有状態を通す結合試験。
from agent_toolkit._agents_server import (
    agents_wait,
    launch_requests,
    manager_resume,
    mcp_tools,
    notify,
    retained_results,
    shared_layout,
    shared_roots,
    shared_sweep,
    state,
    status_file,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import creation
from agent_toolkit._common import registry_index, session_registry, state_paths
from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    _complete,
    _use_real_plugin_preflight,
    install_backend,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture(name="recovery_log")
def _recovery_log(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    logger = logging.getLogger("agent-toolkit.agents-server.mcp")
    logger.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        logger.removeHandler(caplog.handler)


class _RecoveryBackend(FakeBackend):
    on_resume: Callable[[state.SessionState], Awaitable[None]] | None = None
    root_session_id: str | None = None

    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        session = await super().start(*args, **kwargs)
        session.publish_registry = True
        if session.engine == "claude":
            session.claude_connection = "subscription"
            session.claude_role = "delegate"
        return session

    async def resume(self, *args: Any, **kwargs: Any) -> state.SessionState:
        connection = kwargs.pop("connection_kind", None)
        session = await super().resume(*args, **kwargs)
        session.claude_connection = connection
        if session.engine == "claude":
            session.claude_role = "orchestrator" if session.model_type == "orchestrate" else "delegate"
        session.owner_root_session_id = self.root_session_id
        if self.on_resume is None:
            _complete(session, message="復旧後の成果")
        else:
            await self.on_resume(session)
        return session


@pytest.mark.parametrize("previous_outcome", ["interrupted", "completed", "stopped"])
@pytest.mark.parametrize("engine", ["claude", "codex", "agy", "opencode"])
@pytest.mark.asyncio
async def test_parent_mcp_restart_recovers_same_child_and_uncollected_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, previous_outcome: str, engine: str
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [(engine, "model", "high")])

    async def ready(_cwd: str) -> None:
        pass

    monkeypatch.setattr(launch_requests, "check_plugin_commands", ready)
    old_writer = status_file.StatusFileWriter(
        {},
        shared_roots.StatusFileIdentity("old-root", "parent.json", "parent"),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    old = AgentsServerManager(old_writer)
    first_backend = _RecoveryBackend(old.sessions, engine)
    first_backend.publish_registry = True
    install_backend(old, engine, first_backend)
    monkeypatch.setattr(mcp_tools, "_MANAGER", old)
    async with mcp_tools._mcp_lifespan(mcp_tools.mcp):
        started = await mcp_tools.start(
            str(tmp_path), mode="explore", prompt="保存済みの作業を完遂せよ", model_type="chores_fast"
        )
        identifier = started["session_id"]
        before = old.sessions[identifier]
        child_notes = creation.resolve_session_temp(identifier) / "handoff.md"
        parent_notes = creation.resolve_session_temp("parent") / "work-contract.md"
        child_notes.write_text("子の保存成果と未完了操作", encoding="utf-8")
        parent_notes.write_text("親の現行要求", encoding="utf-8")
        assert registry_index.child_session_ids("parent", state_root=tmp_path) == (identifier,)
        if previous_outcome in {"completed", "stopped"}:
            _complete(before, message="再起動前の成果")
            await old_writer.flush_async()
            if previous_outcome == "stopped":
                await mcp_tools.stop_session(identifier)
    now = datetime.datetime.now(datetime.UTC)
    stamp = (now - datetime.timedelta(days=8)).timestamp()
    for area in (tmp_path / "agents-server", child_notes.parent, parent_notes.parent):
        for item in sorted(area.rglob("*"), reverse=True):
            os.utime(item, (stamp, stamp))
        os.utime(area, (stamp, stamp))
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now.timestamp())
    swept = managed_temp.sweep_managed_temp(now=now)
    assert not swept.failed
    if previous_outcome != "stopped":
        assert child_notes.read_text(encoding="utf-8") == "子の保存成果と未完了操作"
        assert parent_notes.read_text(encoding="utf-8") == "親の現行要求"
    new_writer = status_file.StatusFileWriter(
        {},
        shared_roots.StatusFileIdentity("new-root", "parent.json", "parent"),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    recovered = AgentsServerManager(new_writer)
    backend = _RecoveryBackend(recovered.sessions, engine)
    backend.root_session_id = "new-root"
    backend.publish_registry = True
    install_backend(recovered, engine, backend)
    monkeypatch.setattr(mcp_tools, "_MANAGER", recovered)
    async with mcp_tools._mcp_lifespan(mcp_tools.mcp):
        response = await recovered.wait()
        while response["status"] == "running":
            response = await recovered.wait()
        if previous_outcome == "stopped":
            assert not backend.resume_calls
            assert response["status"] == "expired"
        else:
            assert (response.get("session_id"), response["status"]) == (identifier, "completed")
            assert response["agent_message"] == ("復旧後の成果" if previous_outcome == "interrupted" else "再起動前の成果")
            assert backend.resume_calls == ([identifier] if previous_outcome == "interrupted" else [])
            assert not (shared_layout.results_directory("old-root", tmp_path) / f"{identifier}.json").exists()
            assert first_backend.start_calls == [("model", "high", "explore")]
            if previous_outcome == "interrupted":
                resumed = recovered.sessions[identifier]
                assert (resumed.cwd, resumed.model, resumed.effort, resumed.prompt, resumed.created_at) == (
                    before.cwd,
                    before.model,
                    before.effort,
                    before.prompt,
                    before.created_at,
                )
                assert resumed.claude_connection == before.claude_connection
                assert resumed.claude_role == before.claude_role


@contextlib.asynccontextmanager
async def _mcp_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    root: str,
    parent: str,
    engine: str,
    *,
    on_resume: Callable[[state.SessionState], Awaitable[None]] | None = None,
    ready_for_requests: bool = False,
) -> AsyncGenerator[tuple[AgentsServerManager, _RecoveryBackend]]:
    writer = status_file.StatusFileWriter(
        {},
        shared_roots.StatusFileIdentity(root, f"{parent}.json", parent),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    manager = AgentsServerManager(writer)
    backend = _RecoveryBackend(manager.sessions, engine)
    backend.publish_registry = True
    backend.root_session_id = root
    backend.on_resume = on_resume
    install_backend(manager, engine, backend)
    with monkeypatch.context() as patch:
        patch.setattr(mcp_tools, "_MANAGER", manager)
        patch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [(engine, "model", "high")])
        lifespan = (
            mcp_tools._manager_lifespan(manager, ready_for_requests=True)
            if ready_for_requests
            else mcp_tools._mcp_lifespan(mcp_tools.mcp)
        )
        async with lifespan:
            yield manager, backend


@pytest.mark.asyncio
async def test_parent_retries_recovery_after_result_collection_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    async with _mcp_owner(monkeypatch, tmp_path, "old-root", "parent", "claude") as (old, _):
        started = await mcp_tools.start(str(tmp_path), mode="explore", prompt="中断した作業", model_type="chores_fast")
        identifier = started["session_id"]
        old.sessions[identifier].agent_message = "中断前の本文"

    directory = shared_layout.results_directory("old-root", tmp_path)
    original = directory / f"{identifier}.json"
    async with contextlib.AsyncExitStack() as owners:
        with retained_results._locked(directory / f".{identifier}.claim.lock"):
            owner, backend = await owners.enter_async_context(
                _mcp_owner(monkeypatch, tmp_path, "new-root", "parent", "claude", ready_for_requests=True)
            )
            response = await owner.wait()
            assert response["status"] == "running" and "notices" not in response
            assert not backend.resume_calls
            assert json.loads(original.read_text(encoding="utf-8"))["agent_message"] == "中断前の本文"

            writer = owner._status_writer
            assert writer is not None
            (row,) = json.loads(writer.path.read_text(encoding="utf-8"))["sessions"]
            assert (row["session_id"], row["status"], row["turn_seq"]) == (identifier, "interrupted", 1)
        # 先行CLIが受領せずに終われば、残った中断結果を引き取って再開する。  pyfltr: allow-comment
        async with asyncio.timeout(20):
            while not backend.resume_calls:
                await asyncio.sleep(0.05)
        capsys.readouterr()
        code = await asyncio.to_thread(
            agents_wait.wait_for_result,
            environment={"AGENT_TOOLKIT_OWNER_SESSION": "new-root", "CODEX_THREAD_ID": "parent"},
            state_root=tmp_path,
        )
        assert code == 0
        result = json.loads(capsys.readouterr().out)
        assert (result["session_id"], result["status"], result["agent_message"]) == (identifier, "completed", "復旧後の成果")
        assert (await owner.wait())["status"] == "expired"
        assert backend.resume_calls == [identifier]


@pytest.mark.asyncio
async def test_recovery_overlapping_collection_tells_the_parent_it_will_not_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, recovery_log: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    recovery_log.set_level(logging.INFO, logger="agent-toolkit.agents-server.mcp")
    async with _mcp_owner(monkeypatch, tmp_path, "old-root", "parent", "claude"):
        started = await mcp_tools.start(str(tmp_path), mode="explore", prompt="中断した作業", model_type="chores_fast")
    identifier = started["session_id"]
    directory = shared_layout.results_directory("old-root", tmp_path)
    original = directory / f"{identifier}.json"
    interrupted = json.loads(original.read_text(encoding="utf-8"))
    # 回収した委譲元が受け取る結果に、続けるための操作がある。  pyfltr: allow-comment
    assert "not resumed automatically" in interrupted["error"]["message"]
    assert "send_message" in interrupted["error"]["message"]
    async with contextlib.AsyncExitStack() as owners:
        with retained_results._locked(directory / f".{identifier}.claim.lock"):
            owner, backend = await owners.enter_async_context(
                _mcp_owner(monkeypatch, tmp_path, "new-root", "parent", "claude", ready_for_requests=True)
            )
            assert (await owner.wait())["status"] == "running"
            writer = owner._status_writer
            assert writer is not None
            (row,) = json.loads(writer.path.read_text(encoding="utf-8"))["sessions"]
            assert "自動で再開しない" in row["last_action"] and "send_message" in row["last_action"]
            end = retained_results.result_end(interrupted)
            assert end is not None
            retained_results.mark_published(original, end)
            original.unlink()
        async with asyncio.timeout(20):
            while not any("delegation_recovery_skipped" in record.getMessage() for record in recovery_log.records):
                await owner.wait()
        assert not backend.resume_calls


@pytest.mark.asyncio
async def test_resume_stopped_after_taking_the_result_is_continued_by_the_next_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    async with _mcp_owner(monkeypatch, tmp_path, "old-root", "parent", "claude"):
        started = await mcp_tools.start(str(tmp_path), mode="explore", prompt="中断した作業", model_type="chores_fast")
    identifier = started["session_id"]
    original = shared_layout.results_directory("old-root", tmp_path) / f"{identifier}.json"
    waiting = asyncio.Event()

    async def wait_for_capacity(*_args: Any, **_kwargs: Any) -> None:
        waiting.set()
        await asyncio.Event().wait()

    async def run_until_stopped() -> None:
        async with _mcp_owner(monkeypatch, tmp_path, "second-root", "parent", "claude", ready_for_requests=True):
            pytest.fail("再開の空き待ちを終えずに起動した")

    with monkeypatch.context() as patch:
        patch.setattr(manager_resume.admission, "acquire", wait_for_capacity)
        stopped = asyncio.create_task(run_until_stopped())
        async with asyncio.timeout(20):
            await waiting.wait()
        assert not original.exists()
        stopped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopped

    async with _mcp_owner(monkeypatch, tmp_path, "third-root", "parent", "claude", ready_for_requests=True) as (_, backend):
        async with asyncio.timeout(20):
            while not backend.resume_calls:
                await asyncio.sleep(0.05)
    assert backend.resume_calls == [identifier]


@pytest.mark.asyncio
async def test_mixed_child_and_grandchild_resume_without_followup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """親の復帰からClaude子・Codex孫の同一ID復旧と結果の上り配送へ接続する。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    async def ready(_cwd: str) -> None:
        pass

    monkeypatch.setattr(launch_requests, "check_plugin_commands", ready)
    async with _mcp_owner(monkeypatch, tmp_path, "old-parent-root", "parent", "claude"):
        child = await mcp_tools.start(str(tmp_path), mode="explore", prompt="子の依頼", model_type="chores_fast")
        async with _mcp_owner(monkeypatch, tmp_path, "old-child-root", child["session_id"], "codex"):
            grandchild = await mcp_tools.start(str(tmp_path), mode="explore", prompt="孫の依頼", model_type="chores_fast")
    resumed_grandchildren: list[str] = []

    async def resume_child(session: state.SessionState) -> None:
        async with _mcp_owner(monkeypatch, tmp_path, "new-child-root", session.session_id, "codex") as (owner, backend):
            result = await owner.wait()
            while result["status"] == "running":
                result = await owner.wait()
            assert result["session_id"] == grandchild["session_id"]
            assert result["status"] == "completed"
            assert not backend.start_calls
            resumed_grandchildren.extend(backend.resume_calls)

        _complete(session, message=f"孫の成果を受領: {result['agent_message']}")

    async with _mcp_owner(monkeypatch, tmp_path, "new-parent-root", "parent", "claude", on_resume=resume_child) as (
        owner,
        backend,
    ):
        result = await owner.wait()
        while result["status"] == "running":
            result = await owner.wait()
        assert result["session_id"] == child["session_id"]
        assert result["agent_message"] == "孫の成果を受領: 復旧後の成果"
        assert not backend.start_calls
        assert backend.resume_calls == [child["session_id"]]
        assert resumed_grandchildren == [grandchild["session_id"]]
        assert registry_index.child_session_ids("parent", state_root=tmp_path) == (child["session_id"],)
        assert registry_index.child_session_ids(child["session_id"], state_root=tmp_path) == (grandchild["session_id"],)


@pytest.mark.asyncio
async def test_live_owner_is_observed_and_cli_collects_old_root_result_and_notice(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    async def ready(_cwd: str) -> None:
        pass

    monkeypatch.setattr(launch_requests, "check_plugin_commands", ready)
    async with _mcp_owner(monkeypatch, tmp_path, "old-live-root", "parent", "codex") as (old, _):
        started = await mcp_tools.start(str(tmp_path), mode="explore", prompt="生存中の子", model_type="chores_fast")
        identifier = started["session_id"]
        async with _mcp_owner(monkeypatch, tmp_path, "new-live-root", "parent", "codex") as (recovered, backend):
            assert (await recovered.wait())["status"] == "running"
            assert not backend.start_calls and not backend.resume_calls
            notify.save_notification(
                "旧所有者の途中報告",
                shared_roots.StatusFileIdentity("old-live-root", f"{identifier}.json", identifier),
                state_root=tmp_path,
            )
            capsys.readouterr()
            _complete(old.sessions[identifier], message="生存した元の子の成果")
            assert old._status_writer is not None
            await old._status_writer.flush_async()
            code = await asyncio.to_thread(
                agents_wait.wait_for_result,
                environment={"AGENT_TOOLKIT_OWNER_SESSION": "new-live-root", "CODEX_THREAD_ID": "parent"},
                state_root=tmp_path,
                root_session_id="new-live-root",
            )
            assert code == 0
            rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
            result = next(row for row in rows if row.get("session_id") == identifier and row.get("status") == "completed")
            assert result["agent_message"] == "生存した元の子の成果"
            assert "旧所有者の途中報告" in json.dumps(result.get("notices"), ensure_ascii=False)
            assert not backend.start_calls and not backend.resume_calls


@pytest.mark.asyncio
@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "モデルは代用し、所有者喪失で残る実CLIの世代が終了した後だけ同じIDを再開する。"
        "同じ最小実境界群の所有CPU観測を基準に、通常上限と分ける。"
    ),
)
async def test_owner_lost_executor_stops_before_same_id_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    async def ready(_cwd: str) -> None:
        pass

    monkeypatch.setattr(launch_requests, "check_plugin_commands", ready)
    with subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            "print('ready', flush=True); " + late_descendant.held_source(tmp_path / "executor.release"),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as process:
        try:
            assert process.stdout is not None
            assert await asyncio.to_thread(process.stdout.readline) == "ready\n"
            identity = session_registry.ProcessIdentity.of(process.pid)
            assert identity is not None
            async with _mcp_owner(monkeypatch, tmp_path, "old-orphan-root", "parent", "codex") as (old, _):
                started = await mcp_tools.start(
                    str(tmp_path), mode="explore", prompt="所有者喪失時の子", model_type="chores_fast"
                )
                identifier = started["session_id"]
                old.sessions[identifier].executor_process = identity
                assert old._status_writer is not None
                await old._status_writer.flush_async()
            assert identity.exists()

            async def resumed(session: state.SessionState) -> None:
                assert not identity.exists()
                _complete(session, message="旧CLI終了後の成果")

            async with _mcp_owner(monkeypatch, tmp_path, "new-orphan-root", "parent", "codex", on_resume=resumed) as (
                owner,
                backend,
            ):
                result = await owner.wait()
                while result["status"] == "running":
                    result = await owner.wait()
                assert result["session_id"] == identifier
                assert result["agent_message"] == "旧CLI終了後の成果"
                assert backend.resume_calls == [identifier]
                assert not backend.start_calls
            process.wait()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@pytest.mark.parametrize("collection_order", ["writer", "observer", "between-state-and-claim"])
@pytest.mark.asyncio
@pytest.mark.cpu_limit(
    2.5,
    reason=(
        "親2個の同時復帰をEventで同期し公開MCP startとwaitでwriter1個と結果消費1回を確かめる（Linux CI CPU合計最大1.047秒）。"
    ),
)
async def test_simultaneous_parent_resumes_start_one_writer_and_collect_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    collection_order: str,
) -> None:
    """二つの親MCPが同時に復帰しても、同一IDの再開は1回で結果も1回だけ消費する。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    async def ready(_cwd: str) -> None:
        pass

    monkeypatch.setattr(launch_requests, "check_plugin_commands", ready)
    async with _mcp_owner(monkeypatch, tmp_path, "old-concurrent-root", "parent", "codex"):
        original = await mcp_tools.start(str(tmp_path), mode="explore", prompt="同時復帰する子", model_type="chores_fast")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def resumed(session: state.SessionState) -> None:
        entered.set()
        await release.wait()
        _complete(session, message="一度だけの成果")

    async def final_result(owner: AgentsServerManager) -> dict[str, Any]:
        response = await owner.wait()
        while response["status"] == "running":
            response = await owner.wait()
        return response

    async with _mcp_owner(monkeypatch, tmp_path, "first-resumer", "parent", "codex", on_resume=resumed) as (
        first,
        first_backend,
    ):
        await entered.wait()
        async with _mcp_owner(monkeypatch, tmp_path, "second-resumer", "parent", "codex", on_resume=resumed) as (
            second,
            second_backend,
        ):
            assert (await second.wait())["status"] == "running"
            assert len(first_backend.resume_calls) + len(second_backend.resume_calls) == 1
            resume_task = first._recovery_attempts[original["session_id"]]
            release.set()
            await asyncio.shield(resume_task)
            writer = first._status_writer
            assert writer is not None
            await writer.flush_async()
            if collection_order == "writer":
                results = [await final_result(first), await final_result(second)]
            elif collection_order == "observer":
                observed = await final_result(second)
                results = [await final_result(first), observed]
            else:
                checking, finish_check = asyncio.Event(), asyncio.Event()
                result_state = writer.result_state_async
                writer_wait: asyncio.Task[dict[str, Any]] | None = None

                async def state_before_claim(session_id, **kwargs):
                    value = await result_state(session_id, **kwargs)
                    if asyncio.current_task() is writer_wait and value == "published" and not checking.is_set():
                        checking.set()
                        await finish_check.wait()
                    return value

                monkeypatch.setattr(writer, "result_state_async", state_before_claim)
                writer_wait = asyncio.create_task(final_result(first))
                try:
                    await checking.wait()
                    observed = await final_result(second)
                finally:
                    finish_check.set()
                results = [await writer_wait, observed]
            completed = [result for result in results if result["status"] == "completed"]
            assert len(completed) == 1
            assert completed[0]["session_id"] == original["session_id"]
            assert completed[0]["agent_message"] == "一度だけの成果"
            assert sum(result["status"] == "expired" for result in results) == 1
            assert len(first_backend.resume_calls) + len(second_backend.resume_calls) == 1


@pytest.mark.asyncio
async def test_reinterrupted_recovery_retains_original_launch_inputs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    recovery_log: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    async def ready(_cwd: str) -> None:
        pass

    monkeypatch.setattr(launch_requests, "check_plugin_commands", ready)
    async with _mcp_owner(monkeypatch, tmp_path, "original-root", "parent", "codex") as (owner, _):
        started = await mcp_tools.start(
            str(tmp_path), mode="explore", prompt="元の要求と認可", model_type="chores_fast", label="元の担当"
        )
        identifier = started["session_id"]
        await mcp_tools.send_message(identifier, "保存すべき追送")
        original = session_registry.LaunchInfo.of(owner.sessions[identifier])

    async def fail_after_publication(session: state.SessionState) -> None:
        session.touch()
        await session.drain_registration()
        raise RuntimeError("制御した再開途中の失敗")

    # Codexの要求受付前と同じ初期化を通し、再開予約前の旧中断結果との競合を避ける。
    async with _mcp_owner(
        monkeypatch,
        tmp_path,
        "failed-resume-root",
        "parent",
        "codex",
        on_resume=fail_after_publication,
        ready_for_requests=True,
    ) as (
        owner,
        _,
    ):
        capsys.readouterr()
        await asyncio.to_thread(
            agents_wait.wait_for_result,
            environment={"AGENT_TOOLKIT_OWNER_SESSION": "failed-resume-root", "CODEX_THREAD_ID": "parent"},
            state_root=tmp_path,
            root_session_id="failed-resume-root",
        )
        output = capsys.readouterr().out
        assert "制御した再開途中の失敗" in output
        assert f"atk agents show {identifier}" in output and "send_message" in output
        with pytest.raises(RuntimeError, match="制御した再開途中の失敗") as failure:
            while True:
                await owner.wait()
        assert f"atk agents show {identifier}" in str(failure.value) and "send_message" in str(failure.value)
        errors = [
            record.getMessage()
            for record in recovery_log.records
            if record.getMessage().startswith("delegation_recovery_failed")
        ]
        assert errors and all(f"atk agents show {identifier}" in error and "send_message" in error for error in errors)
    async with _mcp_owner(monkeypatch, tmp_path, "retried-root", "parent", "codex") as (owner, backend):
        result = await owner.wait()
        while result["status"] == "running":
            result = await owner.wait()
        assert result["session_id"] == identifier
        assert result["status"] == "completed"
        assert backend.resume_calls == [identifier]
        recovered = session_registry.LaunchInfo.of(owner.sessions[identifier])
        assert (recovered.label, recovered.prompt, recovered.created_at, recovered.followup_prompts) == (
            original.label,
            original.prompt,
            original.created_at,
            original.followup_prompts,
        )


@pytest.mark.asyncio
async def test_recovery_failure_before_session_creation_reaches_public_wait(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    recovery_log: pytest.LogCaptureFixture,
) -> None:
    """新しい状態がまだ無い接続失敗でも、親の公開CLIへ原因を配送する。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    async def ready(_cwd: str) -> None:
        pass

    monkeypatch.setattr(launch_requests, "check_plugin_commands", ready)
    async with _mcp_owner(monkeypatch, tmp_path, "before-failure-root", "parent", "codex"):
        started = await mcp_tools.start(str(tmp_path), mode="explore", prompt="保存する原要求", model_type="chores_fast")

    async def fail_before_creation(*_args: Any, **_kwargs: Any) -> state.SessionState:
        raise RuntimeError("制御した接続初期化前の失敗")

    async with _mcp_owner(monkeypatch, tmp_path, "early-failure-root", "parent", "codex") as (owner, backend):
        monkeypatch.setattr(backend, "resume", fail_before_creation)
        while not owner._recovery_errors:
            await asyncio.sleep(0)
        capsys.readouterr()
        code = await asyncio.to_thread(
            agents_wait.wait_for_result,
            environment={"AGENT_TOOLKIT_OWNER_SESSION": "early-failure-root", "CODEX_THREAD_ID": "parent"},
            state_root=tmp_path,
            root_session_id="early-failure-root",
        )
        assert code == 0
        output = capsys.readouterr().out
        identifier = started["session_id"]
        assert "制御した接続初期化前の失敗" in output
        assert f"atk agents show {identifier}" in output and "send_message" in output
        assert not backend.start_calls
        assert started["session_id"] not in owner.sessions
        with pytest.raises(RuntimeError, match="制御した接続初期化前の失敗") as failure:
            await owner.wait()
        assert f"atk agents show {identifier}" in str(failure.value) and "send_message" in str(failure.value)
        errors = [
            record.getMessage()
            for record in recovery_log.records
            if record.getMessage().startswith("delegation_recovery_failed")
        ]
        assert errors and all(f"atk agents show {identifier}" in error and "send_message" in error for error in errors)


@pytest.mark.parametrize("activation", ["completes", "fails_after_recovery"])
@pytest.mark.asyncio
async def test_child_with_removed_cwd_is_reported_once_and_not_recovered_by_later_managers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    activation: str,
) -> None:
    """作業ディレクトリが削除された子の自動復旧は、Managerを作り直すたびに繰り返さず、通知も1件にとどめる。

    2026-11-18、削除済みworktreeをcwdに持つ旧sessionの復旧失敗通知が`atk agents wait`へ数百件届き、
    waitが毎回即時に戻った。Managerは親の再開・世代の移譲・起動失敗後の再要求のたびに作り直される。
    """
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    worktree = tmp_path / "removed-worktree"
    worktree.mkdir()
    async with _mcp_owner(monkeypatch, tmp_path, "original-root", "parent", "codex"):
        started = await mcp_tools.start(
            str(worktree), mode="explore", prompt="削除されるworktreeの作業", model_type="chores_fast"
        )
    identifier = started["session_id"]
    worktree.rmdir()
    _use_real_plugin_preflight(monkeypatch)
    if activation == "fails_after_recovery":

        def refuse_alias(*_args: Any) -> None:
            raise RuntimeError("制御した起動の失敗")

        monkeypatch.setattr(shared_roots, "write_root_alias", refuse_alias)
    waits: list[tuple[int, list[dict[str, Any]]]] = []
    for _ in range(3):
        with contextlib.suppress(RuntimeError):
            async with _mcp_owner(monkeypatch, tmp_path, "recovering-root", "parent", "codex", ready_for_requests=True):
                pass
        capsys.readouterr()
        code = await asyncio.to_thread(
            agents_wait.wait_for_result,
            environment={"AGENT_TOOLKIT_OWNER_SESSION": "recovering-root", "CODEX_THREAD_ID": "parent"},
            state_root=tmp_path,
            root_session_id="recovering-root",
        )
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        waits.append((code, [notice for row in rows for notice in row.get("notices", ())]))
    delivered = [notice for _code, notices in waits for notice in notices]
    assert len(delivered) == 1, waits
    assert str(worktree) in json.dumps(delivered, ensure_ascii=False)
    assert [code for code, _notices in waits[1:]] == [10, 10], waits
    assert identifier not in registry_index.pending_session_ids(tmp_path)


@pytest.mark.parametrize("collected", [True, False])
@pytest.mark.asyncio
async def test_interrupted_child_is_not_resumed_after_its_result_was_collected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    recovery_log: pytest.LogCaptureFixture,
    collected: bool,
) -> None:
    """委譲元が中断の結果を回収した子は、後のManagerで再開せず、理由をログへ残す。  pyfltr: allow-comment"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    recovery_log.set_level(logging.INFO, logger="agent-toolkit.agents-server.mcp")
    _use_real_plugin_preflight(monkeypatch)
    async with _mcp_owner(monkeypatch, tmp_path, "original-root", "parent", "codex"):
        started = await mcp_tools.start(str(tmp_path), mode="explore", prompt="中断される作業", model_type="chores_fast")
    identifier = started["session_id"]
    assert session_registry.resolve(identifier, state_root=tmp_path).interruption == session_registry.OWNER_SERVER_STOPPED
    if collected:
        code = await asyncio.to_thread(
            agents_wait.wait_for_result,
            environment={"AGENT_TOOLKIT_OWNER_SESSION": "original-root", "CODEX_THREAD_ID": "parent"},
            state_root=tmp_path,
            root_session_id="original-root",
        )
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert (code, [row["status"] for row in rows if row.get("session_id") == identifier]) == (0, ["interrupted"])
    resumed: list[str] = []
    for root in ("second-root", "third-root"):
        async with _mcp_owner(monkeypatch, tmp_path, root, "parent", "codex", ready_for_requests=True) as (_, backend):
            pass
        resumed.extend(backend.resume_calls)
    assert resumed == ([] if collected else [identifier])
    skipped = [record.getMessage() for record in recovery_log.records if "delegation_recovery_skipped" in record.getMessage()]
    assert len(skipped) == int(collected)
    assert not collected or identifier in skipped[0]


_COLD_RECOVERY_SOURCE = """\
import asyncio
import json
import os
import pathlib
import sys
import pytest
from agent_toolkit._testing import isolation

root = pathlib.Path(sys.argv[2])
patch = pytest.MonkeyPatch()
isolation.apply_development_state_isolation(root, patch, os.environ["PATH"])
from agent_toolkit._agents_server import backends, launch_requests, manager, mcp_tools
from agent_toolkit._agents_server.manager_recovery_test import _mcp_owner
from agent_toolkit._common import session_registry, state_paths, wait_schedule
from agent_toolkit._testing.agents_server_support import _complete
from agent_toolkit._testing.config_support import observe_stopping_subscriptions

async def ready(_cwd):
    pass

def refuse_backend(*args, **kwargs):
    raise AssertionError("代用していない実backendの起動を拒否")

patch.setattr(state_paths, "state_dir", lambda: root)
observe_stopping_subscriptions()
patch.setattr(launch_requests, "check_plugin_commands", ready)
patch.setattr(backends, "create_backend", refuse_backend)
# agents_server_isolationと同じく、代用backendの可用性待ちと外部認証照会だけを短縮する。
patch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.05)
patch.setattr(wait_schedule, "get_wait_timeout", lambda _bucket: 0.0)

async def run():
    identity = session_registry.owner_process()
    assert identity is not None
    if sys.argv[1] == "seed":
        async with _mcp_owner(patch, root, "old-parent-root", "parent", "claude") as (parent, _):
            child = await mcp_tools.start(str(root), mode="explore", prompt="子の原要求", model_type="chores_fast")
            async with _mcp_owner(patch, root, "old-child-root", child["session_id"], "codex") as (owner, _):
                grandchild = await mcp_tools.start(str(root), mode="explore", prompt="孫の原要求", model_type="chores_fast")
                for manager in (parent, owner):
                    for session in manager.sessions.values():
                        await session.drain_registration()
                    await manager._status_writer.flush_async()
                print(json.dumps({"child": child["session_id"], "grandchild": grandchild["session_id"],
                                  "process": session_registry.process_payload(identity)}), flush=True)
                os._exit(0)
    grandchildren = []
    async def resume_child(session):
        async with _mcp_owner(patch, root, "new-child-root", session.session_id, "codex") as (owner, backend):
            result = await owner.wait()
            while result["status"] == "running":
                result = await owner.wait()
            assert result["status"] == "completed"
            grandchildren.extend(backend.resume_calls)
        _complete(session, message="子と孫の仕事を続行した")
    async with _mcp_owner(patch, root, "new-parent-root", "parent", "claude", on_resume=resume_child) as (owner, backend):
        result = await owner.wait()
        while result["status"] == "running":
            result = await owner.wait()
        assert result["status"] == "completed"
        print(json.dumps({"child": result["session_id"], "grandchildren": grandchildren,
                          "resumed": backend.resume_calls, "message": result["agent_message"],
                          "process": session_registry.process_payload(identity)}), flush=True)

asyncio.run(run())
"""


def test_new_process_recovers_tree_after_every_original_process_disappears(
    tmp_path: pathlib.Path,
) -> None:
    root = tmp_path / "cold-state"
    root.mkdir()
    driver = tmp_path / "cold_recovery.py"
    driver.write_text(_COLD_RECOVERY_SOURCE, encoding="utf-8")
    seed = subprocess.run(
        [sys.executable, str(driver), "seed", str(root)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    original = json.loads(seed.stdout)
    assert not session_registry.ProcessIdentity(**original["process"]).exists()
    for identifier in (original["child"], original["grandchild"]):
        resolution = session_registry.resolve(identifier, state_root=root)
        assert resolution.inferred_terminal
        assert resolution.resume_info is not None
        assert resolution.resume_info.status == "interrupted"
    resumed = subprocess.run(
        [sys.executable, str(driver), "recover", str(root)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    recovered = json.loads(resumed.stdout)
    assert recovered["process"] != original["process"]
    assert recovered["child"] == original["child"]
    assert recovered["grandchildren"] == [original["grandchild"]]
    assert recovered["resumed"] == [original["child"]]
    assert recovered["message"] == "子と孫の仕事を続行した"
    assert not session_registry.ProcessIdentity(**recovered["process"]).exists()
