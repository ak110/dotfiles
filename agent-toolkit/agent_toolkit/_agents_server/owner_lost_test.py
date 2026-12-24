"""所有サーバーを失った実行中のsessionを、MCPツールの関数とCLIの公開コマンドから各処理へ通して検証する受入テスト。

委譲元のagents_serverが別のルートの新しいプロセスへ替わった後も、旧サーバーの下で委譲先CLIが作業を続ける状況を再現する。
記録プロセス（所有サーバーと委譲先CLI）は実プロセスで表し、旧サーバーの状態ファイルは生存の印が失効した形で残す。
pyfltr: allow-comment
"""

from __future__ import annotations

# 受入テストはMCPツールの関数と共有状態のファイルを直接確かめる。
import contextlib
import datetime
import json
import os
import pathlib
import subprocess
import time
from collections.abc import Generator
from typing import Any

import psutil
import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    owner_lost,
    resume_waits,
    shared_layout,
    shared_roots,
    shared_sweep,
    state,
    wait_targets,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._common import process_tree, recorded_process, session_registry, state_paths
from agent_toolkit._testing import late_descendant, legacy_registry, legacy_status_files, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    _install_backend,
    exited_process_identity,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_SESSION_ID = "019a2c41-5b6e-7d10-8f21-3c4d5e6f7a81"
_OLD_ROOT = "mcp-1831ca1999764addb43ebee00782864b"
_NEW_ROOT = "mcp-36ddd3de15894595bd160c24210f5f0e"
_LAUNCHER = "parent-conversation"
_OWNER_FILE = f"{_LAUNCHER}.json"


@contextlib.contextmanager
def _live_process(tmp_path: pathlib.Path) -> Generator[tuple[subprocess.Popen[bytes], session_registry.ProcessIdentity]]:
    with late_descendant.held_process(tmp_path) as process:
        try:
            identity = session_registry.ProcessIdentity.of(process.pid)
            assert identity is not None
            yield process, identity
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


def _publish_running(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    engine: str,
    processes: tuple[session_registry.ProcessIdentity, ...],
) -> pathlib.Path:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    legacy_registry.publish(
        _SESSION_ID,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine=engine,
        cwd=str(tmp_path),
        turn_seq=1,
        turn_id="turn-1" if engine == "codex" else None,
        launch_info=session_registry.LaunchInfo(label="公開担当", prompt="公開工程を実施せよ"),
        processes=processes,
        owner_root_session_id=_OLD_ROOT,
        launcher_session_id=_LAUNCHER,
    )
    return session_registry.registry_directory() / f"{_SESSION_ID}.json"


def _write_old_root(tmp_path: pathlib.Path, *bodies: str) -> pathlib.Path:
    directory = shared_layout.status_directory(_OLD_ROOT, tmp_path)
    directory.mkdir(parents=True, exist_ok=True)
    expired = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=1)).isoformat()
    (directory / "root.json").write_text(
        json.dumps(
            {
                "version": 1,
                "host_session_id": None,
                "heartbeat_at": expired,
                "updated_at": expired,
                "sessions": [{"session_id": _SESSION_ID, "status": "running"}],
            }
        ),
        encoding="utf-8",
    )
    _add_old_notices(tmp_path, *bodies)
    return directory


def _add_old_notices(tmp_path: pathlib.Path, *bodies: str) -> None:
    notices = shared_layout.notices_directory(_OLD_ROOT, tmp_path)
    notices.mkdir(parents=True, exist_ok=True)
    for index, body in enumerate(bodies):
        sent_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(microseconds=index)
        (notices / f"{_SESSION_ID}.{sent_at.strftime('%Y%m%dT%H%M%S%f')}.{index:016x}.json").write_text(
            json.dumps({"version": 1, "session_id": _SESSION_ID, "sent_at": sent_at.isoformat(), "body": body}),
            encoding="utf-8",
        )


def _old_notice_files(tmp_path: pathlib.Path) -> list[pathlib.Path]:
    directory = shared_layout.notices_directory(_OLD_ROOT, tmp_path)
    return sorted(directory.glob(f"{_SESSION_ID}.*.json")) if directory.is_dir() else []


def _new_writer(tmp_path: pathlib.Path) -> legacy_status_files.StatusFile:
    return legacy_status_files.StatusFile(
        {}, shared_roots.StatusFileIdentity(_NEW_ROOT, _OWNER_FILE, _LAUNCHER), state_root=tmp_path
    )


def _backend(
    monkeypatch: pytest.MonkeyPatch,
    manager: server_manager.AgentsServerManager,
    engine: str,
) -> FakeBackend:
    backend = FakeBackend(manager.sessions, engine)
    _install_backend(manager, engine, backend)
    manager_conversation.use(monkeypatch, manager)
    return backend


def _cli_json(capsys: pytest.CaptureFixture[str], argv: list[str]) -> dict[str, Any]:
    with pytest.raises(SystemExit, match="0"):
        atk.main(argv)
    return json.loads(capsys.readouterr().out)


def _wait_lines(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> list[dict[str, Any]]:
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0)
    monkeypatch.setattr(agents_wait, "is_human_terminal", lambda: False)
    capsys.readouterr()
    code = agents_wait.wait_for_result(
        environment={"AGENT_TOOLKIT_OWNER_SESSION": _NEW_ROOT, "AGENT_TOOLKIT_STATUS_HOST_SESSION": _LAUNCHER},
        state_root=tmp_path,
        root_session_id=_NEW_ROOT,
    )
    output = capsys.readouterr().out
    assert code in {0, 3}, output
    return [json.loads(line) for line in output.splitlines() if line.strip()]


@pytest.mark.parametrize("owner_alive", [True, False], ids=["owner-hung", "owner-exited"])
@pytest.mark.parametrize("engine", ["codex", "claude", "agy"])
@pytest.mark.asyncio
async def test_owner_lost_session_stays_running_on_every_entry(
    engine: str,
    owner_alive: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _live_process(tmp_path) as (_executor_process, executor), contextlib.ExitStack() as stack:
        owner = stack.enter_context(_live_process(tmp_path))[1] if owner_alive else exited_process_identity()
        record = _publish_running(monkeypatch, tmp_path, engine, (owner, executor))
        _write_old_root(tmp_path)
        original = record.read_bytes()

        async with legacy_status_files.serving(_new_writer(tmp_path)) as manager:
            manager_conversation.activate(manager)
            backend = _backend(monkeypatch, manager, engine)

            shown_by_cli = _cli_json(capsys, ["agents", "show", _SESSION_ID])
            assert shown_by_cli["status"] == "running"
            assert shown_by_cli["ownership"] == "owner_lost"
            assert shown_by_cli["next_action"] == owner_lost.OWNER_LOST_NEXT_ACTION

            wait_targets.retain_wait_targets(_NEW_ROOT, _OWNER_FILE, [_SESSION_ID], tmp_path)
            _add_old_notices(tmp_path, "待機中の通知")
            waited = _wait_lines(capsys, monkeypatch, tmp_path)
            assert [(line["session_id"], line["status"]) for line in waited] == [(_SESSION_ID, "running")]
            assert [notice["body"] for notice in waited[0]["notices"]] == ["待機中の通知"]
            assert not _old_notice_files(tmp_path)
            assert _wait_lines(capsys, monkeypatch, tmp_path)[0]["status"] == "running"

            parent = state.SessionState("parent-session", str(tmp_path), engine=engine)
            parent.live_child_session_ids.add(_SESSION_ID)
            resume_waits.begin_auto_resume_wait(
                parent, {"status": "completed", "agent_message": f"待機中: {_SESSION_ID}", "error": None}
            )
            manager.sessions[parent.session_id] = parent
            await manager._advance_child_session_wait(parent)
            assert _SESSION_ID in parent.live_child_session_ids
            manager.sessions.pop(parent.session_id)

            assert record.read_bytes() == original
            assert session_registry.resolve(_SESSION_ID).state is session_registry.Resolution.RUNNING
            assert not backend.resume_calls


@pytest.mark.asyncio
async def test_atk_agents_wait_collects_result_left_in_old_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """待機対象の終了時の結果が旧ルートに残る場合も、新しいルートの`atk agents wait`が回収する（反映内容5）。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    legacy_registry.publish(
        _SESSION_ID, state=legacy_registry.PublicationState.RESULT_COMPLETED, engine="claude", cwd=str(tmp_path), turn_seq=1
    )
    old_writer = legacy_status_files.StatusFile(
        {}, shared_roots.StatusFileIdentity(_OLD_ROOT, "root.json", None), state_root=tmp_path
    )
    async with legacy_status_files.serving(old_writer):
        finished = state.SessionState(_SESSION_ID, str(tmp_path), engine="claude", turn_seq=1)
        finished.status = "completed"
        finished.agent_message = "旧サーバーが公開した結果"
        finished.finalized_at = datetime.datetime.now(datetime.UTC).isoformat()
        finished.retention_deadline = time.monotonic() + 3600
        old_writer.retain_result(finished)
    assert shared_layout.results_directory(_OLD_ROOT, tmp_path).joinpath(f"{_SESSION_ID}.json").is_file()
    shared_layout.status_directory(_NEW_ROOT, tmp_path).mkdir(parents=True)
    wait_targets.retain_wait_targets(_NEW_ROOT, _OWNER_FILE, [_SESSION_ID], tmp_path)

    waited = _wait_lines(capsys, monkeypatch, tmp_path)

    assert [(line["session_id"], line["status"], line["agent_message"]) for line in waited] == [
        (_SESSION_ID, "completed", "旧サーバーが公開した結果")
    ]
    assert not shared_layout.results_directory(_OLD_ROOT, tmp_path).joinpath(f"{_SESSION_ID}.json").exists()


def test_registry_sweep_keeps_unfinished_records_until_completion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """未完了の記録はプロセスの有無によらず保持し、完了・回収後は通常の期限で掃引する。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    with _live_process(tmp_path) as (_process, executor):
        live = "019a2c41-5b6e-7d10-8f21-000000000001"
        exited = "019a2c41-5b6e-7d10-8f21-000000000002"
        legacy = "019a2c41-5b6e-7d10-8f21-000000000003"
        for session_id, processes in (
            (live, (exited_process_identity(), executor)),
            (exited, (exited_process_identity(), exited_process_identity())),
            (legacy, ()),
        ):
            legacy_registry.publish(
                session_id,
                state=legacy_registry.PublicationState.PENDING_RUNNING,
                cwd=str(tmp_path),
                processes=processes,
                state_root=tmp_path,
            )
        old = time.time() - shared_sweep.STALE_SHARED_STATE_SECONDS - 60
        for path in session_registry.registry_directory(tmp_path).glob("*.json"):
            os.utime(path, (old, old))

        shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path)

        remaining = {path.stem for path in session_registry.registry_directory(tmp_path).glob("*.json")}
        assert remaining == {live, exited, legacy}
        assert session_registry.resolve(live, state_root=tmp_path).state is session_registry.Resolution.RUNNING
        assert session_registry.resolve(exited, state_root=tmp_path).inferred_terminal
        for session_id in (live, exited, legacy):
            legacy_registry.publish(
                session_id, state=legacy_registry.PublicationState.RESULT_COMPLETED, cwd=str(tmp_path), state_root=tmp_path
            )
            path = session_registry.registry_directory(tmp_path) / f"{session_id}.json"
            os.utime(path, (old, old))
        shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path)
        assert not list(session_registry.registry_directory(tmp_path).glob("*.json"))


@pytest.mark.windows
@pytest.mark.cpu_limit(
    3.25,
    reason=("記録した実CLIのPID世代確認から、遅れて生成した子孫の解放までを1系列で検証する所有境界。Windows CPU合計1.422秒。"),
)
def test_stop_recorded_executor_reclaims_descendant_started_after_first_listing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with process_tree.process_scope(late_descendant.cli_command(tmp_path)) as process:
        late_descendant.wait_spawner(tmp_path)
        executor = psutil.Process(process.pid)
        identity = session_registry.ProcessIdentity(executor.pid, executor.create_time())
        late_descendant.arm(tmp_path, monkeypatch.setattr)
        assert recorded_process.stop_recorded_executor(identity) is None
    late_descendant.assert_released(tmp_path)


def test_stranded_scan_skips_roots_without_pending_files(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._common import status_reader

    (shared_layout.status_directory("empty-root-1", tmp_path)).mkdir(parents=True)
    (shared_layout.status_directory("empty-root-2", tmp_path)).mkdir(parents=True)
    _write_old_root(tmp_path, "通知本文")
    legacy_registry.publish(
        _SESSION_ID,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        cwd=str(tmp_path),
        launcher_session_id=_LAUNCHER,
        owner_root_session_id=_OLD_ROOT,
        state_root=tmp_path,
    )

    checked_live: list[str] = []
    original_live = status_reader.root_has_live_writer

    def spy_live(root: str, state_root: pathlib.Path | None = None, *, cutoff: datetime.datetime | None = None) -> bool:
        checked_live.append(root)
        return original_live(root, state_root, cutoff=cutoff)

    loaded_roots: list[str] = []
    original_load = status_reader.load_root

    def spy_load(root: str, state_root: pathlib.Path | None = None, **kwargs: Any) -> Any:
        loaded_roots.append(root)
        return original_load(root, state_root, **kwargs)

    monkeypatch.setattr(status_reader, "root_has_live_writer", spy_live)
    monkeypatch.setattr(status_reader, "load_root", spy_load)

    pending_roots = owner_lost.stranded_roots_with_pending(_NEW_ROOT, tmp_path)
    assert pending_roots == [_OLD_ROOT]
    assert checked_live == [_OLD_ROOT]

    notices = owner_lost.read_stranded_notices(
        _SESSION_ID, _NEW_ROOT, tmp_path, recipient_session_id=_LAUNCHER, roots=["empty-root-1", _OLD_ROOT]
    )
    assert len(notices) == 1
    assert set(loaded_roots) == {_OLD_ROOT}

    loaded_roots.clear()
    other_notices = owner_lost.read_stranded_notices(
        "other-session-without-notice", _NEW_ROOT, tmp_path, recipient_session_id=_LAUNCHER, roots=["empty-root-1", _OLD_ROOT]
    )
    assert other_notices == []
    assert loaded_roots == []
