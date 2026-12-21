"""所有サーバーを失った実行中のsessionの診断と委譲先CLIの停止、所有者のいない他ルートからの通知・終了時の結果の回収。
pyfltr: allow-comment

所有サーバーを失った実行中とは、生存の印が有効な状態ファイルがsessionを載せておらず、登録簿の記録プロセスのうち
委譲先CLIが実在する状態である。判定は`session_registry.running_ownership`へ集約し、本モジュールはその結果を
照会の応答・案内と停止の操作へコピーする。

通知と終了時の結果は、委譲先の起動時のルート（所有サーバーのルート）へ届く。Codexを親とするMCPサーバーは起動単位ごとに
別のルートへ結び付くため、委譲元のサーバーが替わると届いた先を新しいサーバーが読まなくなる。
通知は現在の受取主体を確認し、生存の印が有効な書込主体のいない他のルートからも回収する。
終了時の結果は登録簿から解決したsessionについて、同じ旧ルートから回収する。
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
from collections.abc import Iterator
from typing import Literal, TypedDict

from agent_toolkit._agents_server import notice_inbox, retained_results, shared_layout, status_descendants
from agent_toolkit._common import session_registry, status_reader
from agent_toolkit._common.process_identity import ProcessPayload


class RecordedProcess(ProcessPayload):
    role: Literal["owner_server", "executor"]
    alive: bool


class Diagnostics(TypedDict):
    ownership: Literal["owner_lost"]
    recorded_processes: list[RecordedProcess]
    owner_root_session_id: str | None
    stranded_notice_count: int


OWNER_LOST_NEXT_ACTION = (
    "所有サーバーを失った実行中のため、次のどちらかを選ぶ。"
    "作業を続けさせる場合は`atk agents wait`で実行の終了を待つ。"
    "続行のために`kill`する場合は、正式な終了と書き込みの解放を確かめてから同じ`session_id`へ新しい指示を送る。"
    "未確定の指示は停止後も再送せず、受理の根拠と残作業を確かめる"
)
"""所有サーバーを失った実行中のsessionへの照会と追送が返す次の操作。待つ操作を先に示し、停止は呼出側の明示操作に限る。"""


@dataclasses.dataclass(frozen=True)
class OwnerLost:
    session_id: str
    resolution: session_registry.SessionResolution
    stranded_notice_count: int

    def diagnostics(self) -> Diagnostics:
        resolution = self.resolution
        processes: list[RecordedProcess] = []
        if resolution.owner_process is not None:
            processes.append(
                {
                    "role": "owner_server",
                    **session_registry.process_payload(resolution.owner_process),
                    "alive": resolution.owner_process.exists(),
                }
            )
        processes.extend(
            {
                "role": "executor",
                **session_registry.process_payload(process),
                "alive": process in resolution.live_executors,
            }
            for process in resolution.executor_processes
        )
        return {
            "ownership": session_registry.RunningOwnership.OWNER_LOST.value,
            "recorded_processes": processes,
            "owner_root_session_id": resolution.owner_root_session_id,
            "stranded_notice_count": self.stranded_notice_count,
        }

    def message(self) -> str:
        return (
            f"error.recovery=owner_lost: {self.session_id}; the owning agents_server no longer publishes this session, "
            "and the delegate CLI running the turn is still alive; "
            + json.dumps(self.diagnostics(), ensure_ascii=False, separators=(",", ":"))
        )


def diagnose(
    session_id: str,
    resolution: session_registry.SessionResolution,
    *,
    own_root_session_id: str | None,
    state_root: pathlib.Path | None = None,
) -> OwnerLost | None:
    if resolution.state is not session_registry.Resolution.RUNNING or not resolution.live_executors:
        return None
    ownership = session_registry.running_ownership(
        resolution,
        writer_alive=status_descendants.live_writer_holds_session(
            session_id, state_root, recorded_root=resolution.owner_root_session_id
        ),
    )
    if ownership is not session_registry.RunningOwnership.OWNER_LOST:
        return None
    return OwnerLost(session_id, resolution, count_stranded_notices(session_id, own_root_session_id, state_root))


def count_stranded_notices(
    session_id: str, own_root_session_id: str | None, state_root: pathlib.Path | None = None, *, roots: list[str] | None = None
) -> int:
    count = 0
    for root_session_id in _result_roots(session_id, own_root_session_id, state_root, roots=roots):
        directory = shared_layout.notices_directory(root_session_id, state_root)
        try:
            count += sum(1 for path in directory.iterdir() if path.suffix == ".json" and path.name.startswith(f"{session_id}."))
        except FileNotFoundError:
            continue
    return count


def _has_json_files(directory: pathlib.Path) -> bool:
    try:
        with os.scandir(directory) as entries:
            return any(entry.name.endswith(".json") and entry.is_file() for entry in entries)
    except OSError:
        return False


def _has_notice_for(root_session_id: str, session_id: str, state_root: pathlib.Path | None) -> bool:
    directory = shared_layout.notices_directory(root_session_id, state_root)
    prefix = f"{session_id}."
    try:
        with os.scandir(directory) as entries:
            return any(entry.name.startswith(prefix) and entry.name.endswith(".json") and entry.is_file() for entry in entries)
    except OSError:
        return False


def stranded_roots_with_pending(exclude: str | None, state_root: pathlib.Path | None = None) -> list[str]:
    cutoff = status_reader.heartbeat_cutoff()
    pending: list[str] = []
    for root_session_id in shared_layout.list_root_session_ids(state_root):
        if root_session_id == exclude:
            continue
        if not (
            _has_json_files(shared_layout.results_directory(root_session_id, state_root))
            or _has_json_files(shared_layout.notices_directory(root_session_id, state_root))
        ):
            continue
        if not status_reader.root_has_live_writer(root_session_id, state_root, cutoff=cutoff):
            pending.append(root_session_id)
    return pending


def _notice_owners(
    session_id: str,
    own_root_session_id: str | None,
    state_root: pathlib.Path | None,
    recipient_session_id: str | None,
    roots: list[str] | None = None,
) -> Iterator[tuple[str, str | None]]:
    roots = _result_roots(session_id, own_root_session_id, state_root, roots=roots)
    for root_session_id in roots:
        if not _has_notice_for(root_session_id, session_id, state_root):
            continue
        owner = status_reader.load_root(root_session_id, state_root, reconcile_registry=False).sessions.get(session_id, {})
        owner_file = owner.get("owner_status_file") if owner.get("host_session_id") == recipient_session_id else None
        yield root_session_id, owner_file


def read_stranded_notices(
    session_id: str,
    own_root_session_id: str | None,
    state_root: pathlib.Path | None,
    *,
    recipient_session_id: str | None,
    roots: list[str] | None = None,
) -> list[notice_inbox.PendingNotice]:
    notices = []
    for root, owner in _notice_owners(session_id, own_root_session_id, state_root, recipient_session_id, roots):
        notices.extend(
            notice_inbox.read_notices(
                root, session_id, state_root, recipient_session_id=recipient_session_id, owner_status_file=owner
            )
        )
    return notices


def has_stranded_result(
    session_id: str, own_root_session_id: str | None, state_root: pathlib.Path | None = None, *, roots: list[str] | None = None
) -> bool:
    return any(
        retained_results.read_retained_result(root_session_id, session_id, state_root) is not None
        for root_session_id in _result_roots(session_id, own_root_session_id, state_root, roots=roots)
    )


def peek_stranded_result(
    session_id: str,
    own_root_session_id: str | None,
    *,
    state_root: pathlib.Path | None = None,
    roots: list[str] | None = None,
    deadline: float | None = None,
) -> tuple[retained_results.Queued | None, str | None]:
    for root_session_id in _result_roots(session_id, own_root_session_id, state_root, roots=roots):
        payload = retained_results.read_retained_result(root_session_id, session_id, state_root)
        if payload is None:
            continue
        owner = payload.get("owner_status_file")
        queued, error = retained_results.peek_result(
            root_session_id,
            session_id,
            owner if isinstance(owner, str) and owner else "root.json",
            state_root=state_root,
            deadline=deadline,
        )
        if queued is not None or error is not None:
            return queued, error
    return None, None


def _result_roots(
    session_id: str,
    own_root_session_id: str | None,
    state_root: pathlib.Path | None,
    *,
    roots: list[str] | None = None,
) -> list[str]:
    recorded = session_registry.resolve(session_id, state_root=state_root).owner_root_session_id
    candidates = roots if roots is not None else status_reader.ownerless_root_session_ids(own_root_session_id, state_root)
    return list(dict.fromkeys(root for root in (recorded, *candidates) if root is not None and root != own_root_session_id))
