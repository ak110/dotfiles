from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import pathlib
from collections.abc import Callable, Iterable
from typing import Any

from agent_toolkit._common import derived_index, session_launchers, session_layout, session_registry
from agent_toolkit._common import state_paths as _state_paths
lazy from agent_toolkit._common import agents_db

_PENDING_INTERRUPTIONS = frozenset({session_registry.OWNER_PROCESSES_EXITED, session_registry.OWNER_SERVER_STOPPED})


@dataclasses.dataclass(frozen=True)
class Entry:
    launcher: str | None
    """sessionを作成した時点の委譲元session。"""
    cwd: str | None
    """`resolve`の`resume_info.cwd`。再開情報を持たない場合は`None`。"""
    server_instances: tuple[str, ...]
    """記録が参照する所有サーバーの起動単位（中断turnの履歴を含む）。"""
    readable: bool
    """`resolve`が`UNREADABLE`と解決しない。"""
    pending: bool
    """プロセスの生存によらず保留（実行中、または所有側の喪失による中断）と解決する。"""
    claimed: bool
    """再開予約を持ち、予約したプロセスの生存によって実行中と解決し得る。"""
    released: bool
    """所有側が解放したレコード（`resolve`は再開予約が生存しない限り`RELEASED`と解決する）。"""


def entries(state_root: pathlib.Path | None = None) -> dict[str, Entry]:
    state_root = _state_paths.state_dir() if state_root is None else state_root
    listed = listed_records(session_registry.registry_directory(state_root), depth=1, valid=bool)
    return derived_index.refreshed(
        state_root / "agents-server" / "sessions-index.json",
        derived_index.code_version(__name__),
        listed,
        _derive_record,
        _encode_entry,
        _decode_entry,
    )


def _runner_entry(agent: agents_db.Launched) -> Entry:
    return Entry(
        launcher=session_launchers.valid_launcher(agent.launcher),
        cwd=agent.cwd,
        server_instances=(),
        readable=True,
        # 許可を待つ起動はまだ作業を始めていないため、保留に数えない。  # pyfltr: allow-comment
        pending=agent.working and agent.state != "starting",
        claimed=False,
        released=agent.state == "closed",
    )


def all_entries(state_root: pathlib.Path | None = None) -> dict[str, Entry]:
    """登録簿の担当に、runnerの担当を担当のIDで加える。  pyfltr: allow-comment

    登録簿を直す処理（復旧、掃引、世代の移譲）は`entries`を使い、runnerの担当を対象にしない。
    """
    return {**entries(state_root), **{agent.agent_id: _runner_entry(agent) for agent in agents_db.launched(state_root)}}


def runner_conversations(state_root: pathlib.Path | None = None) -> dict[str, agents_db.Launched]:
    """runnerの担当の今と前の会話のIDから、担当を引く。  pyfltr: allow-comment"""
    return {conversation: agent for agent in agents_db.launched(state_root) for conversation in agent.conversations}


def conversation_entries(state_root: pathlib.Path | None = None) -> dict[str, Entry]:
    """登録簿の担当に、runnerの担当を会話のIDで加える。会話のIDで分かれる領域の掃引に使う。  pyfltr: allow-comment"""
    runner = {conversation: _runner_entry(agent) for conversation, agent in runner_conversations(state_root).items()}
    return {**entries(state_root), **runner}


def pending_conversations(state_root: pathlib.Path | None = None) -> set[str]:
    """`pending_session_ids`に、未終了か結果が未回収のrunnerの担当の会話と、その親を加える。  pyfltr: allow-comment"""
    pending = pending_session_ids(state_root)
    known = conversation_entries(state_root)
    waiting = [name for name, agent in runner_conversations(state_root).items() if agent.working or agent.uncollected]
    while waiting:
        name = waiting.pop()
        if name in pending:
            continue
        pending.add(name)
        if (entry := known.get(name)) is not None and entry.launcher is not None:
            waiting.append(entry.launcher)
    return pending


def delegation_children(*, state_root: pathlib.Path | None = None) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {}
    for sid, entry in entries(state_root).items():
        if entry.launcher is not None and session_launchers.valid_launcher(sid):
            children.setdefault(entry.launcher, []).append(sid)
    return children


def child_session_ids(launcher_session_id: str, *, state_root: pathlib.Path | None = None) -> tuple[str, ...]:
    if not session_layout.valid_session_id(launcher_session_id):
        raise ValueError(f"invalid session id: {launcher_session_id!r}")
    return tuple(
        sorted(
            sid
            for sid, entry in entries(state_root).items()
            if session_layout.valid_session_id(sid) and entry.launcher == launcher_session_id
        )
    )


def descendant_session_ids(roots: Iterable[str], *, state_root: pathlib.Path | None = None) -> set[str]:
    children: dict[str, list[str]] = {}
    for sid, entry in entries(state_root).items():
        if entry.launcher is not None:
            children.setdefault(entry.launcher, []).append(sid)
    found = set(roots)
    queue = list(found)
    while queue:
        for child in children.get(queue.pop(), ()):
            if child not in found:
                found.add(child)
                queue.append(child)
    return found


def pending_session_ids(state_root: pathlib.Path | None = None) -> set[str]:
    """期限の掃引から守る会話（未完了・所有元の停止による中断・再開予約・未回収の結果）。  pyfltr: allow-comment

    掃引はこれらの会話と親の登録簿・会話別のmanaged-tempを残し、依頼と復旧記録を期限だけで失わせない。
    終了・回収の後は通常の掃引へ戻す。
    """
    state_root = _state_paths.state_dir() if state_root is None else state_root
    records = {sid: entry for sid, entry in entries(state_root).items() if session_layout.valid_session_id(sid)}
    pending = {sid for sid, entry in records.items() if entry.pending}
    for sid, entry in records.items():
        if entry.claimed and not entry.pending:
            resolution = session_registry.resolve(sid, state_root=state_root)
            if resolution.phase in session_registry.ACTIVE_PHASES or resolution.interruption in _PENDING_INTERRUPTIONS:
                pending.add(sid)
    for root in session_layout.list_root_session_ids(state_root, strict=True):
        with contextlib.suppress(FileNotFoundError), os.scandir(session_layout.results_directory(root, state_root)) as listed:
            pending.update(
                identifier
                for item in listed
                if (identifier := session_layout.result_session_id(pathlib.Path(item.name))) is not None
            )
    ancestors = list(pending)
    while ancestors:
        entry = records.get(ancestors.pop())
        parent = entry.launcher if entry is not None else None
        if parent is not None and parent not in pending:
            pending.add(parent)
            ancestors.append(parent)
    return pending


def result_collected(session_id: str, turn_seq: int, *, state_root: pathlib.Path | None = None) -> bool:
    """turn番号`turn_seq`の結果を公開した後に回収し、保留の対象にも残らないと観測できるときだけ真を返す。

    公開の印を持たない結果（所有側の記憶にだけある結果、所有側が直接受け渡した結果）は回収を確かめられないため偽とする。
    状態ディレクトリを走査できない場合は`OSError`を送出する。
    """
    state_root = _state_paths.state_dir() if state_root is None else state_root
    return session_id not in pending_session_ids(state_root) and _result_consumed(session_id, turn_seq, state_root)


def interrupted_result_collected(session_id: str, turn_seq: int, *, state_root: pathlib.Path | None = None) -> bool:
    """所有者の喪失で中断したturnの結果が、公開した後に回収されたと観測できるときだけ真を返す。  pyfltr: allow-comment

    この中断は再開の候補として保留の対象に残るため、`result_collected`では回収を判定できない。
    自動再開が引き取っただけの結果は、委譲元へ届いていないため回収済みにしない。
    """
    root = _state_paths.state_dir() if state_root is None else state_root
    return _result_consumed(session_id, turn_seq, root) and not _taken_for_resume(session_id, turn_seq, root)


def _taken_for_resume(session_id: str, turn_seq: int, state_root: pathlib.Path) -> bool:
    for root in session_layout.list_root_session_ids(state_root, strict=True):
        results = session_layout.results_directory(root, state_root)
        for marker in session_layout.published_markers_directory(results, session_id).glob(f"{turn_seq}-*"):
            if marker.read_text(encoding="utf-8") == session_layout.AUTO_RESUME_COLLECTOR:
                return True
    return False


def _result_consumed(session_id: str, turn_seq: int, state_root: pathlib.Path) -> bool:
    prefix = f"{turn_seq}-"
    published = False
    for root in session_layout.list_root_session_ids(state_root, strict=True):
        results = session_layout.results_directory(root, state_root)
        with contextlib.suppress(FileNotFoundError), os.scandir(results) as listed:
            if any(session_layout.result_session_id(pathlib.Path(item.name)) == session_id for item in listed):
                return False
        markers = session_layout.published_markers_directory(results, session_id)
        with contextlib.suppress(FileNotFoundError), os.scandir(markers) as listed:
            published = published or any(item.name.startswith(prefix) for item in listed)
    return published


def recorded_server_instances(state_root: pathlib.Path | None = None) -> set[str]:
    return {instance for entry in entries(state_root).values() for instance in entry.server_instances}


def _encode_entry(entry: Entry) -> list[Any]:
    fields = dataclasses.astuple(entry)
    return [*fields[:2], list(entry.server_instances), *fields[3:]]


def _decode_entry(fields: list[Any]) -> Entry:
    launcher, cwd, instances, *flags = fields
    return Entry(launcher, cwd, tuple(instances), *flags)


def listed_records(
    directory: pathlib.Path, *, depth: int, valid: Callable[[str], bool]
) -> Iterable[tuple[str, pathlib.Path, list[int]]]:
    try:
        with os.scandir(directory) as listed:
            items = list(listed)
    except FileNotFoundError, NotADirectoryError:
        return
    for item in items:
        if depth > 1:
            if item.is_dir(follow_symlinks=False):
                for name, path, identity in listed_records(pathlib.Path(item.path), depth=depth - 1, valid=valid):
                    yield f"{item.name}/{name}", path, identity
            continue
        stem = item.name[: -len(".json")]
        if not item.name.endswith(".json") or not valid(stem):
            continue
        try:
            stat = item.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        yield stem, pathlib.Path(item.path), derived_index.identity(stat)


def _derive_record(session_id: str, path: pathlib.Path) -> Entry | None:
    try:
        payload: Any = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except OSError, ValueError:
        payload = None
    if not isinstance(payload, dict):
        return Entry(None, None, (), readable=False, pending=False, claimed=False, released=False)
    resolution = session_registry.resolve_payload(session_id, payload)
    readable = session_layout.valid_session_id(session_id) and resolution.phase is not session_registry.Phase.UNREADABLE
    return Entry(
        launcher=session_launchers.valid_launcher(payload.get(session_registry.LAUNCHER_KEY)),
        cwd=resolution.resume_info.cwd if resolution.resume_info is not None else None,
        server_instances=tuple(sorted(session_registry.payload_server_instances(payload))),
        readable=readable,
        pending=readable
        and payload.get("version") == 2
        and (not payload["terminal"] or payload.get("interruption") in _PENDING_INTERRUPTIONS),
        claimed=isinstance(payload.get("resume_claim"), dict),
        released=readable and resolution.phase in session_registry.RELEASED_PHASES,
    )
