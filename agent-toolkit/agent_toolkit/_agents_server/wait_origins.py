from __future__ import annotations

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


def _transfer_targets(recipient: str | None, state_root: pathlib.Path | None) -> dict[str, delegation_ownership.Transfer]:
    """移譲で引き取った子のうち、稼働中か、移譲前の経路に未案内の結果か通知が残るものを返す。  pyfltr: allow-comment"""
    if recipient is None:
        return {}
    targets = {}
    for grant in delegation_ownership.children(recipient, state_root):
        identifier = grant.session_id
        if (
            session_registry.resolve(identifier, state_root=state_root).state is session_registry.Resolution.RUNNING
            or retained_results.read_retained_result(grant.source_root, identifier, state_root) is not None
            or any(shared_layout.notices_directory(grant.source_root, state_root).glob(f"{identifier}.*.json"))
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
) -> tuple[dict[str, set[str]], dict[str, delegation_ownership.Transfer], tuple[str, WaitExit, str] | None]:
    """現行の待機対象と由来、移譲で引き取った対象を返し、解釈不能な入力は理由・終了コード・次の操作の診断へ変換する。

    登録簿が中断と解決したため解放した待機対象は、`interrupted_sessions`へ診断参照とともに加える。  pyfltr: allow-comment
    """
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
    transferred = _transfer_targets(recipient_session_id, state_root)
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
    for session_id in set(registered_ids) - listed_ids - result_ids - transferred.keys():
        resolution = session_registry.resolve(session_id, state_root=state_root)
        # 委譲元のサーバーが替わると、終了時の結果は旧ルートに残る。回収するまで待機対象を解放しない。  # pyfltr: allow-comment
        if (
            resolution.state in releasable
            and not owner_lost.has_stranded_result(session_id, root_session_id, state_root)
            and not any(shared_layout.notices_directory(root_session_id, state_root).glob(f"{session_id}.*.json"))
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
