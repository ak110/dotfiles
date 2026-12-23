"""委譲先の起動・追送・交代・待機を、委譲元が使う公開の操作だけでつないで通す。

起動・追送・交代は委譲元が呼ぶMCPツール（`start`・`send_message`）、結果の受領は`atk agents wait`を使う。
モデルのCLIは試験用の代役（`FakeBackend`）に置き換え、前の段の応答（session_id、`handoff_from`、待機の結果）を次の段へ渡す。
pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import mcp_tools, shared_roots
from agent_toolkit._common import session_registry
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _conversation_records, _finish, _service, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_start_followup_handoff_and_wait(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with _service(tmp_path) as (manager, writer, backend):
        manager_conversation.use(monkeypatch, manager)
        _conversation_records(monkeypatch, tmp_path)
        started = await mcp_tools.start(str(caller), prompt=_REQUEST, mode="explore")
        session_id = started["session_id"]

        reply = await mcp_tools.send_message(session_id, "追加要求: 環境変数の上書きも調べる")
        assert reply["delivery"] in {"steered", "reply_started"}, reply
        assert "環境変数の上書き" in backend.prompts[-1]

        await _finish(manager, writer, session_id, "状態: completed\n結果: 読み込み順を確かめた")
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0, out
        assert session_id in out and "読み込み順を確かめた" in out

        # 会話の抽出を要しない記録だけの交代を使う（代役のモデルは会話の原本を残さない）。  pyfltr: allow-comment
        successor = await mcp_tools.start(handoff_from=session_id, handoff_record_only=True)
        successor_id = successor["session_id"]
        assert successor_id != session_id
        received = manager.sessions[successor_id].prompt
        # 記録だけの交代は、元の依頼と前任の会話の原本の所在を渡し、追送の内容は原本から復元させる。  pyfltr: allow-comment
        assert "設定の読み込みを調べる" in received
        assert str(tmp_path / "conversation-records" / f"{session_id}.jsonl") in received

        await _finish(manager, writer, successor_id, "状態: completed\n結果: 後任が引き継いだ")
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0, out
        assert successor_id in out and "後任が引き継いだ" in out


@pytest.mark.asyncio
async def test_new_assignment_to_finished_session_reaches_successor(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with _service(tmp_path) as (manager, writer, _backend):
        manager_conversation.use(monkeypatch, manager)
        _conversation_records(monkeypatch, tmp_path)
        started = await mcp_tools.start(str(caller), prompt=_REQUEST, mode="explore")
        session_id = started["session_id"]
        await _finish(manager, writer, session_id, "状態: completed\n結果: 読み込み順を確かめた")
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and session_id in out, out

        # 終了済みの担当へ新しい仕事を送ると、交代の起動を求められる。  pyfltr: allow-comment
        reply = await mcp_tools.send_message(session_id, "次の仕事: 書き込み順も調べる", new_assignment=True)
        assert reply["delivery"] == "reply_handoff_required", reply
        # 応答が示す引数で後任を起動し、送ろうとした本文を同じ起動で渡す。  pyfltr: allow-comment
        successor = await mcp_tools.start(
            handoff_from=reply["handoff_from"],
            handoff_record_only=reply["handoff_record_only"],
            prompt="次の仕事: 書き込み順も調べる",
        )
        assert "次の仕事: 書き込み順も調べる" in manager.sessions[successor["session_id"]].prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("abandoned", [True, False])
async def test_wait_reports_a_worker_left_by_a_crashed_service(
    abandoned: bool,
    caller: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """管理サービスと担当のCLIが異常終了した後の待機は中断を返し、書き手が動く間は待つ。  pyfltr: allow-comment"""
    async with _service(tmp_path) as (manager, writer, _backend):
        manager_conversation.use(monkeypatch, manager)
        session_id = (await mcp_tools.start(str(caller), prompt=_REQUEST, mode="explore"))["session_id"]
        await writer.flush_async()
        exited = {"pid": 2**22 - 1, "create_time": 1.0}
        if abandoned:
            status = tmp_path / "agents-server" / "root-session" / "root.json"
            payload = json.loads(status.read_text(encoding="utf-8"))
            payload.update(heartbeat_at="2026-01-01T00:00:00+09:00", writer_process=exited)
            status.write_text(json.dumps(payload), encoding="utf-8")
        session_registry.publish(
            session_id,
            state=session_registry.PublicationState.PENDING_RUNNING,
            engine="codex",
            cwd=str(caller),
            turn_seq=1,
            launcher_session_id="root-session",
            owner_root_session_id="root-session",
            state_root=tmp_path,
        )
        record = session_registry.registry_directory(tmp_path) / f"{session_id}.json"
        payload = json.loads(record.read_text(encoding="utf-8"))
        payload["processes"] = [exited]
        record.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(SystemExit) as ended:
            await asyncio.to_thread(atk.main, ["agents", "wait"])
        captured = capsys.readouterr()
        if not abandoned:
            assert '"status":"running"' in captured.out
            return
        assert ended.value.code not in (0, 3) and '"status":"running"' not in captured.out
        assert "interrupted_sessions=" in captured.err and session_id in captured.err and "次の操作" in captured.err


@pytest.mark.asyncio
async def test_notice_sent_with_a_provisional_id_reaches_the_caller(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """会話IDを起動の前に知らされない担当（OpenCode）の通知が、委譲元の待機に出る。  pyfltr: allow-comment"""
    provisional = "0" * 32
    async with _service(tmp_path) as (manager, writer, _backend):
        manager_conversation.use(monkeypatch, manager)
        session_id = (await mcp_tools.start(str(caller), prompt=_REQUEST, mode="explore"))["session_id"]
        await writer.flush_async()
        shared_roots.write_host_alias("root-session", provisional, session_id, tmp_path)
        with monkeypatch.context() as delegated:
            delegated.delenv("CLAUDE_CODE_SESSION_ID")
            delegated.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
            delegated.setenv("AGENT_TOOLKIT_OWNER_SESSION", "root-session")
            delegated.setenv("AGENT_TOOLKIT_STATUS_HOST_SESSION", provisional)
            with pytest.raises(SystemExit) as sent:
                atk.main(["agents", "notify", "--body", "途中の知らせ"])
            assert not sent.value.code
        code, out = await asyncio.to_thread(_wait, capsys)
        assert "途中の知らせ" in out, (code, out)
