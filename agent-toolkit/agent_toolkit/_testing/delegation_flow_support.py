"""委譲先の起動から結果の受領までを公開の操作でつなぐ通し試験の、委譲元の会話と管理サービスの準備。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import pathlib
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import agents_wait, record_paths, shared_roots, status_file
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._common import state_paths
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, install_backend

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


def _conversation_records(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, engine: str = "codex") -> None:
    """代役のモデルが残す会話の原本を、実CLIの記録と同じく担当ごとに1件置く。  pyfltr: allow-comment"""
    directory = tmp_path / "conversation-records"
    directory.mkdir()

    def find(session_id: str) -> SimpleNamespace:
        record = directory / f"{session_id}.jsonl"
        record.write_text("{}\n", encoding="utf-8")
        return SimpleNamespace(paths=(record,), engine=engine)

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
