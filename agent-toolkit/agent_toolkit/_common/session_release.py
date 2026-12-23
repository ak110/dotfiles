"""レーン回収の解放要求を所有MCPサーバーへ渡す、一時ファイルのプロトコル。"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import time
import uuid
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._common import registry_requests, session_registry
from agent_toolkit._common.process_identity import ProcessPayload


class _ReleaseRequest(TypedDict):
    version: Literal[1]
    session_id: str
    worktree: str
    record_digest: str
    deadline: float
    owner: ProcessPayload
    owner_identity: ProcessPayload
    worktree_paths: NotRequired[list[str]]


def _record(session_id: str, state_root: pathlib.Path | None) -> tuple[str, tuple[session_registry.ProcessIdentity, ...]]:
    raw = (session_registry.registry_directory(state_root) / f"{session_id}.json").read_bytes()
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError(f"session登録簿の形式を確認できない: {session_id}")
    processes = tuple(
        session_registry.ProcessIdentity(entry["pid"], entry["create_time"], entry.get("start_id"))
        for entry in payload.get("processes", [])
    )
    return hashlib.sha256(raw).hexdigest(), processes


def request_release(
    session_id: str,
    worktree: pathlib.Path,
    *,
    deadline: float,
    state_root: pathlib.Path | None = None,
    worktree_paths: tuple[pathlib.Path, ...] | None = None,
) -> str | None:
    """終了済みの資源の解放応答を期限まで待ち、保持が必要なら理由を返す。

    所有者のプロセスは登録順の先頭であり、解放後も存続する。後続の実行プロセスと、
    worktreeのcwd保持は呼出側の再走査と合わせて検収する。
    """
    resolution = session_registry.resolve(session_id, state_root=state_root)
    if resolution.phase not in session_registry.END_PHASES:
        return None
    digest, processes = _record(session_id, state_root)
    if not processes or not any(process.exists() for process in processes):
        return None
    request = session_registry.registry_directory(state_root) / f"{uuid.uuid4().hex}.release-request"
    response_path = request.with_suffix(".release-response")
    packet: _ReleaseRequest = {
        "version": 1,
        "session_id": session_id,
        "worktree": str(worktree),
        "record_digest": digest,
        "deadline": deadline,
        "owner": processes[0].payload(legacy=True),
        "owner_identity": processes[0].payload(),
    }
    if worktree_paths is not None:
        packet["worktree_paths"] = [str(path) for path in worktree_paths]
    registry_requests.write_request(request, packet)
    started = time.monotonic()
    next_progress = started
    denial: PermissionError | None = None
    while True:
        current = session_registry.resolve(session_id, state_root=state_root)
        executing = any(process.exists() for process in processes[1:])
        if not executing and (current.phase in session_registry.RELEASED_PHASES or not processes[0].exists()):
            return None
        if current.phase in session_registry.ACTIVE_PHASES:
            return "解放待機中に担当が再開したため保持した"
        if current.phase is session_registry.Phase.UNREADABLE:
            return "解放待機中の担当登録を読めないため保持した"
        text, denial = registry_requests.read_result(request, response_path)
        if text is not None:
            response = json.loads(text)
            if not isinstance(response, dict):
                return "解放応答の形式を検収できない"
            if response.get("session_id") != session_id or response.get("record_digest") != digest:
                return "解放応答の対象を検収できない"
            if response.get("error"):
                return f"所有側が解放を完了できない: {response['error']}"
            released = session_registry.resolve(session_id, state_root=state_root)
            if released.phase not in session_registry.RELEASED_PHASES:
                return "解放応答後の登録簿が解放済みを示さない"
            if not any(process.exists() for process in processes[1:]):
                return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "期限までに所有側の解放応答と実行プロセスの終了を確認できない" + registry_requests.denial_detail(
                response_path, denial
            )
        now = time.monotonic()
        if now >= next_progress:
            print(
                f"session_id={session_id}: 解放待機中（経過{now - started:.1f}秒、残り{remaining:.1f}秒）",
                file=sys.stderr,
                flush=True,
            )
            next_progress = now + 5.0
        time.sleep(min(0.05, remaining))
