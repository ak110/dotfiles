"""更新の前から動く管理サービスの代わりに、段の変更と解放の要求へ応答する。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._common import atomic_file, session_registry


def pending(kind: str, state_root: pathlib.Path | None = None) -> list[pathlib.Path]:
    """まだ応答のない要求のファイルを返す。`kind`は`effort`か`release`とする。  pyfltr: allow-comment"""
    return sorted(session_registry.registry_directory(state_root).glob(f"*.{kind}-request"))


def answer(request: pathlib.Path, result: Mapping[str, Any]) -> pathlib.Path:
    packet = json.loads(request.read_text(encoding="utf-8"))
    completed = request.with_suffix(f"{request.suffix}-result")
    atomic_file.atomic_write(request, json.dumps({**packet, "result": result}, ensure_ascii=False))
    request.replace(completed)
    return completed


def declare_effort_receiver(session_id: str, state_root: pathlib.Path | None = None) -> None:
    """登録簿の担当を、段の変更を受け付ける管理サービスが持つ形にする。  pyfltr: allow-comment"""
    path = session_registry.registry_directory(state_root) / f"{session_id}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["effort_receiver"] = {"version": 1, "process": record["processes"][0]}
    atomic_file.atomic_write(path, json.dumps(record, ensure_ascii=False))


async def answer_releases(manager: AgentsServerManager, root: pathlib.Path) -> None:
    """更新の前から動く管理サービスと同じく、解放の要求を受けて担当の資源を放す。  pyfltr: allow-comment"""
    while True:
        for request in pending("release", root):
            packet = json.loads(request.read_text(encoding="utf-8"))
            await manager.stop(packet["session_id"], retain_result=True)
            answer(request, {key: packet[key] for key in ("session_id", "record_digest")})
        await asyncio.sleep(0.01)
