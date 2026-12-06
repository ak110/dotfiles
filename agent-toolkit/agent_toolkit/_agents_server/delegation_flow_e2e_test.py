"""委譲先の起動・追送・交代・待機を、委譲元が使う公開の操作だけでつないで通す。

起動・追送・交代は委譲元が呼ぶMCPツール（`start`・`send_message`）、結果の受領は`atk agents wait`を使う。
モデルのCLIは試験用の代役（`FakeBackend`）に置き換え、前の段の応答（session_id、`handoff_from`、待機の結果）を次の段へ渡す。
pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import pathlib

import pytest

from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _conversation_records, _finish, _service, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_start_followup_handoff_and_wait(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with _service(tmp_path) as (manager, writer, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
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


@pytest.mark.xfail(
    strict=True,
    reason=(
        "20261201-152657-001: 終了済みの担当への追送が交代の起動を求めて本文が届かず、start(handoff_from)はpromptを受け付けない"
    ),
)
@pytest.mark.asyncio
async def test_new_assignment_to_finished_session_reaches_successor(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with _service(tmp_path) as (manager, writer, _backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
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
