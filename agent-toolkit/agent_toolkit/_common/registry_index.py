from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import os
import pathlib
import time
from collections.abc import Callable, Iterable
from typing import Any

from agent_toolkit._common import (
    derived_index,
    file_times,
    json_file,
    session_activity,
    session_launchers,
    session_layout,
    session_registry,
)
from agent_toolkit._common import state_paths as _state_paths
lazy from agent_toolkit._common import agents_db, launch_tree

_PENDING_INTERRUPTIONS = frozenset({session_registry.OWNER_PROCESSES_EXITED, session_registry.OWNER_SERVER_STOPPED})


@dataclasses.dataclass(frozen=True)
class Entry:
    launcher: str | None
    cwd: str | None
    server_instances: tuple[str, ...]
    readable: bool
    pending: bool
    claimed: bool
    released: bool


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
        # 会話が始まる前の起動はまだ作業を始めていないため、保留に含めない。 pyfltr: allow-comment(判断の理由)
        pending=agent.working and agent.state != "starting",
        claimed=False,
        released=agent.state == "closed",
    )


def all_entries(state_root: pathlib.Path | None = None) -> dict[str, Entry]:
    return {**entries(state_root), **{agent.agent_id: _runner_entry(agent) for agent in agents_db.launched(state_root)}}


def runner_conversations(state_root: pathlib.Path | None = None) -> dict[str, agents_db.Launched]:
    return {conversation: agent for agent in agents_db.launched(state_root) for conversation in agent.conversations}


def conversation_entries(state_root: pathlib.Path | None = None) -> dict[str, Entry]:
    runner = {conversation: _runner_entry(agent) for conversation, agent in runner_conversations(state_root).items()}
    return {**entries(state_root), **runner}


def pending_conversations(state_root: pathlib.Path | None = None) -> set[str]:
    """動いている担当とその起動元、および、受け取る側がまだいる未受領の結果を持つ担当の会話を返す。

    受け取る側は、動いている担当、自身も結果の受け取りを待たれていて後任へ替わりうる担当、開いている会話、
    止まっていても再開後に受け取るスーパーバイザーである。
    どれもいない結果で守ると、受け取られないまま一時領域が残り続ける。本文は担当のDBに残る。
    破棄した担当と旧い登録は、結果を待つ側がいないため含めない。

    担当の会話は、今の会話と、後任が引き継ぎ記録を読む直前の会話に絞る。交代を重ねる担当の過去の会話を全部守ると、
    担当が動く間ずっと増え続ける。動いている担当を起動した会話は、その担当の引き継ぎ記録の置き場所なので、交代の後も守る。
    pyfltr: allow-comment(判断の理由)
    """
    state_root = _state_paths.state_dir() if state_root is None else state_root
    launched = agents_db.launched(state_root)
    places = agents_db.launch_places(state_root) or []
    started = {place.agent_id: [conversation for conversation, _opened in place.conversations] for place in places}
    tree = launch_tree.LaunchTree(places)
    known = {name: agent for agent in launched for name in (agent.agent_id, *agent.conversations)}
    pending: set[str] = set()
    names = [agent.agent_id for agent in launched if agent.working]
    seen: set[str] = set()
    while names:
        if (name := names.pop()) in seen:
            continue
        seen.add(name)
        agent = known.get(name)
        if agent is None:
            pending.add(name)
            continue
        pending.update(_used_conversations(agent, started))
        if (launching := tree.parent(agent.agent_id)) is not None:
            pending.add(launching)
        if (starter := _starter(agent)) is not None:
            names.append(starter)

    supervisor = (json_file.read_object(state_root / "process-loop" / "supervisor" / "state.json") or {}).get("supervisor_id")
    kept: set[str] = set()

    def receives(name: str | None) -> bool:
        if name is None:
            return False
        if (agent := known.get(name)) is not None:
            return agent.working or agent.agent_id in kept
        process = session_activity.recorded_root_process(name, state_root=state_root)
        return name == supervisor or process is not None and process.exists()

    reported = [agent for agent in launched if agent.awaited and not agent.working and agent.state != "closed"]
    while found := [agent for agent in reported if agent.agent_id not in kept and receives(_starter(agent))]:
        for agent in found:
            kept.add(agent.agent_id)
            pending.update(_used_conversations(agent, started))
    return pending


def _used_conversations(agent: agents_db.Launched, started: dict[str, list[str]]) -> list[str]:
    current = [] if agent.conversation_id is None else [agent.conversation_id]
    former = [name for name in started.get(agent.agent_id, agent.conversations) if name not in current]
    return [*former[len(current) - 2 :], *current]


def _starter(agent: agents_db.Launched) -> str | None:
    return agent.parent_id or session_launchers.valid_launcher(agent.launcher)


def delegation_children(*, state_root: pathlib.Path | None = None) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {}
    for sid, entry in entries(state_root).items():
        if entry.launcher is not None and session_launchers.valid_launcher(sid):
            children.setdefault(entry.launcher, []).append(sid)
    return children


def pending_session_ids(state_root: pathlib.Path | None = None) -> set[str]:
    """期限の掃引から守る会話（未完了・所有元の停止による中断・再開予約・未回収の結果）。

    掃引はこれらの会話と親の登録簿・会話別のmanaged-tempを残し、依頼と復旧記録を期限だけで失わせない。
    終了・回収の後は通常の掃引へ戻す。 pyfltr: allow-comment(判断の理由)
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


class CollectedResults:
    """登録簿と結果の置き場所を1回だけ読み、多くの担当の回収済みを続けて判定する。

    担当ごとに読み直すと、費用が、判定する担当の数と残っている会話の数の積になる。
    読んだ後に出て受け取られた結果は、受け取る側が結果を消す前に付ける印の時刻で見分け、読み直してから判定する。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(self, state_root: pathlib.Path | None = None) -> None:
        self._state_root = _state_paths.state_dir() if state_root is None else state_root
        self._read_ns = 0

    @functools.cached_property
    def _pending(self) -> set[str]:
        self._read_ns = time.time_ns()
        return pending_session_ids(self._state_root)

    @functools.cached_property
    def _markers(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for root in session_layout.list_root_session_ids(self._state_root, strict=True):
            results = session_layout.results_directory(root, self._state_root)
            with contextlib.suppress(FileNotFoundError), os.scandir(results / session_layout.PUBLISHED_DIRECTORY) as listed:
                for item in listed:
                    found.setdefault(item.name, []).append(item.path)
        return found

    def collected(self, session_id: str, turn_seq: int) -> bool:
        if session_id in self._pending:
            return False
        prefix = f"{turn_seq}-"
        for directory in self._markers.get(session_id, ()):
            marks: list[int] = []
            with contextlib.suppress(FileNotFoundError), os.scandir(directory) as listed:
                marks = [item.stat().st_mtime_ns for item in listed if item.name.startswith(prefix)]
            if marks:
                if not file_times.settled(max(marks), read_started_ns=self._read_ns):
                    del self._pending
                return session_id not in self._pending
        return False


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
