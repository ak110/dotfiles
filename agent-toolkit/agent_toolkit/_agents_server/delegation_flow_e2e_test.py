"""委譲先の起動・追送・交代・待機を、委譲元が使う公開の操作だけでつないで通す。

起動・追送・交代は委譲元が呼ぶMCPツール（`start`・`send_message`）、結果の受領は`atk agents wait`を使う。
モデルのCLIは試験用の代役（`FakeBackend`）に置き換え、前の段の応答（session_id、`handoff_from`、待機の結果）を次の段へ渡す。
pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import contextlib
import pathlib
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import agents_wait, mcp_tools, record_paths, shared_roots, status_file
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._common import state_paths
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, install_backend

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_REQUEST = "## 目的\n\n設定の読み込みを調べる。\n\n## 完遂事項\n\n- 読み込み順を報告する\n\n## 守る制約\n\n- 変更しない。"


@pytest.fixture(name="caller")
def _caller(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    """委譲元の会話を`root-session`として、管理領域の状態を試験の一時領域へ置く。  pyfltr: allow-comment"""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    for name in ("AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_DELEGATED_SESSION", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    # 結果が届いていない待機を長く続けず、届いた結果だけを返させる。  pyfltr: allow-comment
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0)
    monkeypatch.setattr(agents_wait, "is_human_terminal", lambda: False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


@contextlib.asynccontextmanager
async def _service(tmp_path: pathlib.Path) -> AsyncGenerator[tuple[Any, status_file.StatusFileWriter, FakeBackend]]:
    """結果を`root-session`の状態ファイルへ公開する管理サービスを、代役のモデルで動かす。  pyfltr: allow-comment"""
    writer = status_file.StatusFileWriter(
        {}, shared_roots.StatusFileIdentity("root-session", "root.json", None), state_root=tmp_path, aggregate_seconds=0
    )
    async with server_manager.AgentsServerManager(writer) as manager:
        backend = FakeBackend(manager.sessions, "codex")
        install_backend(manager, "codex", backend)
        writer.activate()
        yield manager, writer, backend


def _conversation_records(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """代役のモデルが残す会話の原本を、実CLIの記録と同じく担当ごとに1件置く。  pyfltr: allow-comment"""
    directory = tmp_path / "conversation-records"
    directory.mkdir()

    def find(session_id: str) -> SimpleNamespace:
        record = directory / f"{session_id}.jsonl"
        record.write_text("{}\n", encoding="utf-8")
        return SimpleNamespace(paths=(record,), engine="codex")

    monkeypatch.setattr(record_paths, "find_session_record", find)


def _wait(capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    capsys.readouterr()
    with pytest.raises(SystemExit) as ended:
        atk.main(["agents", "wait"])
    code = ended.value.code
    return (code if isinstance(code, int) else 1), capsys.readouterr().out


async def _finish(manager: Any, writer: Any, session_id: str, message: str) -> None:
    """代役のモデルがturnを終え、管理サービスが結果を公開する。  pyfltr: allow-comment"""
    _complete(manager.sessions[session_id], message=message)
    await writer.flush_async()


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
