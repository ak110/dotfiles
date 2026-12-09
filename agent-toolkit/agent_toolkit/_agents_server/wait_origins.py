from __future__ import annotations

import json
import os
import pathlib
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import (
    delegation_ownership,
    notice_inbox,
    owner_lost,
    retained_results,
    shared_layout,
    wait_status,
    wait_summary,
    wait_targets,
)
from agent_toolkit._agents_server.wait_exit import WaitExit
from agent_toolkit._common import session_registry, status_reader
from agent_toolkit._common.next_action import recover_from_failure

_BROKEN_STATE_NEXT_ACTION = recover_from_failure(
    component="待機状態",
    evidence="待機の診断と保存状態",
    first_step="MCPの`list`で保持状態を確かめてください",
    retry="状態を回復し、対象を確認できてから待機を再実行してください",
)


def queued_session_ids(root: str, state_root: pathlib.Path | None) -> set[str] | None:
    """rootの結果と通知の待ち行列にファイルを持つsessionを返す。読めない待ち行列があれば`None`（全sessionが候補）を返す。

    結果と通知のファイル名は`<session_id>.json`か`<session_id>.<識別>.json`である。  pyfltr: allow-comment
    """
    identifiers: set[str] = set()
    for directory in (shared_layout.results_directory(root, state_root), shared_layout.notices_directory(root, state_root)):
        try:
            with os.scandir(directory) as entries:
                identifiers.update(entry.name.partition(".")[0] for entry in entries if entry.name.endswith(".json"))
        except FileNotFoundError:
            continue
        except OSError:
            return None
    return identifiers


def _signature(path: pathlib.Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


class Memo:
    """待機の周回をまたいで、変わっていない記録の読み直しと照会を省く。  pyfltr: allow-comment

    無変化の周回の仕事を引き取った子・登録だけの対象の数に比例させないために使う。
    登録簿の記録は`atomic_write`で置き換わるため、inode・大きさ・更新時刻が同じ間は前に読んだ内容を使い、
    記録が示す所有プロセスの生存だけを毎周確かめる（`session_registry.resolve_payload`）。
    移譲の所有表は、データベースと付随ファイルの属性が変わるまで照会し直さない。
    """

    def __init__(self) -> None:
        self._payloads: dict[pathlib.Path, tuple[tuple[int, int, int], Any]] = {}
        self._children: tuple[tuple[Any, ...], list[delegation_ownership.Transfer]] | None = None

    def load_registry(self, path: pathlib.Path) -> Any:
        signature = _signature(path)
        if signature is None:
            self._payloads.pop(path, None)
            raise FileNotFoundError(path)
        cached = self._payloads.get(path)
        if cached is not None and cached[0] == signature:
            return cached[1]
        payload = json.loads(path.read_text(encoding="utf-8"))
        self._payloads[path] = (signature, payload)
        return payload

    def children(self, recipient: str, state_root: pathlib.Path | None) -> list[delegation_ownership.Transfer]:
        try:
            key = (recipient, *(_signature(path) for path in sorted(delegation_ownership.change_paths(state_root))))
        except OSError:
            return delegation_ownership.children(recipient, state_root)
        if self._children is None or self._children[0] != key:
            self._children = (key, delegation_ownership.children(recipient, state_root))
        return self._children[1]


def _transfer_targets(
    recipient: str | None, state_root: pathlib.Path | None, memo: Memo
) -> dict[str, delegation_ownership.Transfer]:
    """移譲で引き取った子のうち、稼働中か、移譲前の経路に未案内の結果か通知が残るものを返す。  pyfltr: allow-comment"""
    if recipient is None:
        return {}
    targets = {}
    listings: dict[str, set[str] | None] = {}
    for grant in memo.children(recipient, state_root):
        identifier = grant.session_id
        if grant.source_root not in listings:
            listings[grant.source_root] = queued_session_ids(grant.source_root, state_root)
        queued = listings[grant.source_root]
        if session_registry.resolve(
            identifier, state_root=state_root, load_payload=memo.load_registry
        ).state is session_registry.Resolution.RUNNING or (
            (queued is None or identifier in queued)
            and (
                retained_results.read_retained_result(grant.source_root, identifier, state_root) is not None
                or any(shared_layout.notices_directory(grant.source_root, state_root).glob(f"{identifier}.*.json"))
            )
        ):
            targets[identifier] = grant
    return targets


def target_origins(
    own_status_path: pathlib.Path,
    result_directory: pathlib.Path,
    root_session_id: str,
    owner_status_file: str,
    state_root: pathlib.Path | None,
    interrupted_sessions: list[dict[str, Any]] | None = None,
    *,
    recipient_session_id: str | None,
    memo: Memo | None = None,
) -> tuple[dict[str, set[str]], dict[str, delegation_ownership.Transfer], tuple[str, WaitExit, str] | None]:
    """現行の待機対象と由来、移譲で引き取った対象を返し、解釈不能な入力は理由・終了コード・次の操作の診断へ変換する。

    登録簿が中断と解決したため解放した待機対象は、`interrupted_sessions`へ診断参照とともに加える。
    待機の周回ごとに呼ぶ側は、同じ`memo`を渡して変わっていない記録の読み直しを省く。  pyfltr: allow-comment
    """
    memo = Memo() if memo is None else memo
    listed = wait_status.read_sessions(own_status_path)
    invalid = [session["session_id"] for session in listed or () if not shared_layout.valid_session_id(session["session_id"])]
    if invalid:
        return {}, {}, (f"session_idの形式が不正です: {invalid[0]}", WaitExit.INVALID_SESSION_ID, _BROKEN_STATE_NEXT_ACTION)
    listed_ids = {session["session_id"] for session in listed or ()}
    result_ids = wait_status.retained_result_session_ids(result_directory, owner_status_file=owner_status_file)
    registered_ids, registry_error = wait_targets.read_wait_targets(root_session_id, owner_status_file, state_root)
    if registry_error is not None:
        return (
            {},
            {},
            (f"待機対象登録簿を読めません: {registry_error}", WaitExit.REGISTRY_UNREADABLE, _BROKEN_STATE_NEXT_ACTION),
        )
    transferred = _transfer_targets(recipient_session_id, state_root, memo)
    transfers = delegation_ownership.lookup_many(listed_ids | result_ids | registered_ids, state_root)
    # 古いhookが祖先の名前空間へ登録した対象は、本来の書込主体の通知を回収する権限を与えない。  # pyfltr: allow-comment
    owners = status_reader.load_root(root_session_id, state_root, reconcile_registry=False).sessions
    for session_id in registered_ids - transferred.keys():
        owner = owners.get(session_id, {}).get("owner_status_file")
        if (
            owner is not None
            and owner != owner_status_file
            or notice_inbox.recipient_matches(
                root_session_id,
                session_id,
                recipient_session_id,
                owner_status_file,
                state_root,
                observed_writer=owners,
                transfers=transfers,
                load_registry=memo.load_registry,
            )
            is False
        ):
            wait_targets.release_wait_target(root_session_id, owner_status_file, session_id, state_root)
            registered_ids.remove(session_id)

    releasable = {
        session_registry.Resolution.MISSING,
        session_registry.Resolution.RELEASED,
        session_registry.Resolution.TERMINAL,
    }
    queued: set[str] | None = set()
    registered_only = set(registered_ids) - listed_ids - result_ids - transferred.keys()
    if registered_only:
        queued = queued_session_ids(root_session_id, state_root)
    for session_id in registered_only:
        resolution = session_registry.resolve(session_id, state_root=state_root, load_payload=memo.load_registry)
        # 委譲元のサーバーが替わると、終了時の結果は旧ルートに残る。回収するまで待機対象を解放しない。  # pyfltr: allow-comment
        if (
            resolution.state in releasable
            and not owner_lost.has_stranded_result(session_id, root_session_id, state_root)
            and not (
                (queued is None or session_id in queued)
                and any(shared_layout.notices_directory(root_session_id, state_root).glob(f"{session_id}.*.json"))
            )
            and not owner_lost.count_stranded_notices(session_id, root_session_id, state_root)
        ):
            wait_targets.release_wait_target(root_session_id, owner_status_file, session_id, state_root)
            registered_ids.remove(session_id)
            interrupted = wait_summary.interrupted_target(session_id, resolution, state_root)
            if interrupted is not None and interrupted_sessions is not None:
                interrupted_sessions.append(interrupted)
    origins: dict[str, set[str]] = {}
    for origin, identifiers in (
        ("status", listed_ids),
        ("result", result_ids),
        ("registered", registered_ids),
        ("transferred", transferred.keys()),
    ):
        for session_id in identifiers:
            if origin == "transferred" or may_collect(session_id, recipient_session_id, state_root, transfers=transfers):
                origins.setdefault(session_id, set()).add(origin)
    return origins, transferred, None


def may_collect(
    session_id: str,
    recipient: str | None,
    state_root: pathlib.Path | None,
    *,
    transfers: Mapping[str, delegation_ownership.Transfer] | None = None,
) -> bool:
    transfer = delegation_ownership.lookup(session_id, state_root) if transfers is None else transfers.get(session_id)
    return transfer is None or transfer.owner == recipient
