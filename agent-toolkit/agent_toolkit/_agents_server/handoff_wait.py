from __future__ import annotations

import contextlib
import json
import pathlib
from collections.abc import Callable, Generator, Iterable, Iterator

from agent_toolkit._agents_server import shared_layout
from agent_toolkit._common import file_lock
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.json_lines import split_lines
lazy from agent_toolkit._agents_server import (
    delegation_ownership,
    handoff_wait_results,
    notice_inbox,
    retained_results,
    wait_run,
)
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common import session_record_paths, session_registry, transcript


def _owner_directory(root: str, writer: str, state_root: pathlib.Path | None) -> pathlib.Path:
    return shared_layout.status_directory(root, state_root) / "wait-results" / writer


def _current_run(root: str, writer: str, state_root: pathlib.Path | None) -> tuple[pathlib.Path, wait_run.WaitRun] | None:
    directory = _owner_directory(root, writer, state_root)
    current = wait_run.read_current(directory / "current.json")
    if current is None:
        return None
    path = directory / f"{current.run_id}.json"
    record = wait_run.read_run(path)
    return None if record is None else (path, record)


def active_targets(root: str, writer: str, state_root: pathlib.Path | None) -> set[str]:
    path = shared_layout.status_directory(root, state_root) / "wait-locks" / f"{writer}.lock"
    try:
        with path.open("r+b") as handle:
            try:
                file_lock.acquire_lock(handle, blocking=False)
            except OSError:
                current = _current_run(root, writer, state_root)
                return set(current[1].targets) if current is not None and wait_run.uncollected(current[1]) else set()
            else:
                file_lock.release_lock(handle)
    except FileNotFoundError:
        pass
    return set()


def _delivered_ids(record: wait_run.WaitRun) -> set[str]:
    if not isinstance(record, (wait_run.ForegroundDeliveredRun, wait_run.ConsumedRun)) or record.stream != "stdout":
        return set()
    return {
        identifier
        for line in split_lines(record.output)
        if line and isinstance(row := json.loads(line), dict) and isinstance(identifier := row.get("session_id"), str)
    }


def _delivered(record: wait_run.WaitRun, session_id: str) -> bool:
    return session_id in _delivered_ids(record)


def _stashed(path: pathlib.Path, identifier: str):
    stash = path.with_suffix("")
    results = stash / "results" / f"{identifier}.json"
    notices = stash / "notices"
    names = list(notices.glob(f"{identifier}.*.json"))
    names.extend(notices.glob(f"*/{identifier}.*.json"))
    return results, names


def _receipt_text(value: object, depth: int = 0) -> Iterator[str]:
    if depth > 4:
        return
    if isinstance(value, str):
        yield value
        if value.lstrip().startswith(("{", "[")):
            with contextlib.suppress(ValueError):
                yield from _receipt_text(json.loads(value), depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _receipt_text(item, depth + 1)
    elif isinstance(value, dict):
        for key in ("stdout", "output", "text", "content"):
            if key in value:
                yield from _receipt_text(value[key], depth + 1)


def _tool_results(entry: dict, engine: str) -> Iterator[object]:
    if engine == "codex":
        payload = entry.get("payload")
        if (
            entry.get("type") == "response_item"
            and isinstance(payload, dict)
            and payload.get("type") in {"custom_tool_call_output", "function_call_output"}
        ):
            yield payload.get("output")
        return
    message = entry.get("message")
    if not isinstance(message, dict):
        return
    content = message.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                yield block.get("content")


def _received_wait_lines(owner: str, state_root: pathlib.Path | None) -> frozenset[str]:
    record = session_record_paths.find_session_record(owner, state_root=state_root)
    if record is None or record.engine not in {"claude", "codex", "agy"}:
        return frozenset()
    return frozenset(
        line
        for path in record.paths
        for entry in transcript.read_transcript_entries(str(path))
        for result in _tool_results(entry, record.engine)
        for text in _receipt_text(result)
        for line in split_lines(text)
        if line.startswith(wait_run.HANDOFF_RECEIPT_PREFIX)
    )


class HandoffReceipts:
    def __init__(self, state_root: pathlib.Path | None) -> None:
        self._state_root = state_root
        self._per_owner: dict[str, frozenset[str]] = {}

    def received(self, owner: str, path: pathlib.Path) -> bool:
        if owner not in self._per_owner:
            self._per_owner[owner] = _received_wait_lines(owner, self._state_root)
        return wait_run.handoff_receipt_line(path) in self._per_owner[owner]


def pending_stashes(
    route: tuple[str, str],
    identifier: str,
    state_root: pathlib.Path | None,
    *,
    owner: str | None = None,
    receipts: HandoffReceipts | None = None,
    include_received_results: bool = False,
) -> tuple[tuple[str, str, str], ...]:
    root, writer = route
    directory = _owner_directory(root, writer, state_root)
    pending = []
    try:
        candidates = sorted(directory.iterdir())
    except FileNotFoundError:
        return ()
    for candidate in candidates:
        if candidate.is_symlink() or not candidate.is_dir():
            continue
        path = candidate.with_suffix(".json")
        result, notices = _stashed(path, identifier)
        snapshot = handoff_wait_results.snapshot_path(candidate, identifier)
        if not (result.exists() or notices or snapshot.is_file()):
            continue
        record = wait_run.read_run(path)
        if record is None or record.run_id != candidate.name:
            continue
        delivered = _delivered(record, identifier)
        retained = isinstance(record, (wait_run.ForegroundDeliveredRun, wait_run.ConsumedRun)) and record.retain_for_handoff
        if delivered and not retained:
            continue
        if (
            (delivered or isinstance(record, wait_run.PublishedRun))
            and owner is not None
            and receipts is not None
            and receipts.received(owner, path)
            and (
                not include_received_results
                or (retained_results.stashed_result_turn(result) is None and not snapshot.is_file())
            )
        ):
            continue
        pending.append((root, writer, record.run_id))
    return tuple(pending)


def _pinned_run(root: str, writer: str, run_id: str, state_root: pathlib.Path | None) -> pathlib.Path:
    return _owner_directory(root, writer, state_root) / f"{run_id}.json"


def transfer_targets(recipient: str | None, state_root: pathlib.Path | None) -> dict[str, delegation_ownership.Transfer]:
    if recipient is None:
        return {}
    targets = {}
    for grant in delegation_ownership.children(recipient, state_root):
        identifier = grant.session_id
        resolution = session_registry.resolve(identifier, state_root=state_root)
        if (
            resolution.state is session_registry.Resolution.RUNNING
            or retained_results.read_retained_result(grant.source_root, identifier, state_root) is not None
            or any(shared_layout.notices_directory(grant.source_root, state_root).glob(f"{identifier}.*.json"))
            or _has_stashed(grant, state_root)
        ):
            targets[identifier] = grant
    return targets


def _has_stashed(grant: delegation_ownership.Transfer, state_root: pathlib.Path | None) -> bool:
    for root, writer, run_id in grant.wait_stashes:
        path = _pinned_run(root, writer, run_id, state_root)
        result, notices = _stashed(path, grant.session_id)
        if result.exists() or notices or handoff_wait_results.snapshot_path(path.with_suffix(""), grant.session_id).is_file():
            return True
    return False


@contextlib.contextmanager
def _try_source_lock(root: str, writer: str, state_root: pathlib.Path | None, active_route: tuple[str, str]) -> Generator[bool]:
    if (root, writer) == active_route:
        yield True
        return
    lock = shared_layout.status_directory(root, state_root) / "wait-locks" / f"{writer}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as handle:
        try:
            file_lock.acquire_lock(handle, blocking=False)
        except OSError:
            yield False
        else:
            try:
                yield True
            finally:
                file_lock.release_lock(handle)


def take_transfer(
    grant: delegation_ownership.Transfer,
    *,
    state_root: pathlib.Path | None,
    active_route: tuple[str, str],
    stash: pathlib.Path,
    write_history: Callable[[str, dict], pathlib.Path],
) -> tuple[dict | None, str | None, list[dict[str, str]], str | None]:
    identifier = grant.session_id
    target_result = stash / "results" / f"{identifier}.json"
    target_notices = stash / "notices"
    try:
        with contextlib.ExitStack() as locks:
            for root, writer in dict.fromkeys((root, writer) for root, writer, _ in grant.wait_stashes):
                if not locks.enter_context(_try_source_lock(root, writer, state_root, active_route)):
                    return None, None, [], None
            pinned, old_notices = _source_candidates(grant, state_root, stash, target_result)
            payload, history = handoff_wait_results.collect(
                stash=stash,
                identifier=identifier,
                root=grant.source_root,
                owner=grant.source_writer,
                state_root=state_root,
                pinned=pinned,
            )
            if payload is not None:
                target_result.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(target_result, json.dumps(payload, ensure_ascii=False), fsync=True)
            for prior, received in old_notices:
                if received:
                    prior.unlink(missing_ok=True)
                    continue
                target_notices.mkdir(parents=True, exist_ok=True)
                target = target_notices / prior.name
                if not target.exists():
                    prior.replace(target)
                else:
                    prior.unlink(missing_ok=True)
        history_path = (
            str(
                write_history(
                    f"{identifier}-handoff-history", {"agent_message": json.dumps(history, ensure_ascii=False, indent=2) + "\n"}
                )
            )
            if history
            else None
        )
    except (OSError, UnicodeError, ValueError, managed_temp.ManagedTempError) as error:
        return None, str(error), [], None
    notices = notice_inbox.take_notices(
        grant.source_root,
        identifier,
        state_root,
        recipient_session_id=grant.owner,
        owner_status_file=grant.source_writer,
        stash_directory=target_notices,
    )
    result = retained_results.project_retained_result(payload, state_root) if payload is not None else None
    return result, None, notices, history_path


def _source_candidates(
    grant: delegation_ownership.Transfer,
    state_root: pathlib.Path | None,
    stash: pathlib.Path,
    target_result: pathlib.Path,
) -> tuple[list[handoff_wait_results.Candidate], list[tuple[pathlib.Path, bool]]]:
    receipts = HandoffReceipts(state_root)
    past_owners = {}
    candidates = []
    old_notices = []
    if (
        not handoff_wait_results.snapshot_path(stash, grant.session_id).is_file()
        and (payload := retained_results.read_handoff_stash(target_result, grant.source_writer)) is not None
    ):
        candidates.append(handoff_wait_results.Candidate(target_result, payload))
    for root, writer, run_id in grant.wait_stashes:
        path = _pinned_run(root, writer, run_id, state_root)
        if path.with_suffix("") == stash:
            continue
        result, notices = _stashed(path, grant.session_id)
        snapshot = handoff_wait_results.snapshot_path(path.with_suffix(""), grant.session_id)
        if not (result.exists() or notices or snapshot.is_file()):
            continue
        record = wait_run.read_run(path)
        route = (root, writer)
        if route not in past_owners:
            past_owners[route] = _source_owner(root, writer, grant, state_root)
        prior_owner = past_owners[route]
        received = (
            record is not None
            and (_delivered(record, grant.session_id) or isinstance(record, wait_run.PublishedRun))
            and receipts.received(prior_owner, path)
        )
        if snapshot.is_file():
            candidates.extend(handoff_wait_results.read_prior_snapshot(snapshot, received=received))
        if (payload := retained_results.read_handoff_stash(result, grant.source_writer)) is not None:
            candidates.append(handoff_wait_results.Candidate(result, payload, received=received))
        old_notices.extend((notice, received) for notice in notices)
    return candidates, old_notices


def _source_owner(root: str, writer: str, grant: delegation_ownership.Transfer, state_root: pathlib.Path | None) -> str:
    index = shared_layout.hosts_directory(root, state_root) / writer
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(index.read_text(encoding="utf-8"))
        host = data.get("host_session_id") if isinstance(data, dict) and data.get("version") == 1 else None
        if isinstance(host, str) and shared_layout.valid_session_id(host):
            return host
    if (root, writer) == (grant.source_root, grant.source_writer):
        return grant.physical_parent
    return root if writer == "root.json" else pathlib.Path(writer).stem


def stashed_notice_names(
    grants: Iterable[delegation_ownership.Transfer], state_root: pathlib.Path | None = None
) -> dict[str, set[str]]:
    routes: dict[tuple[str, str, str], set[str]] = {}
    for grant in grants:
        for route in grant.wait_stashes:
            routes.setdefault(route, set()).add(grant.session_id)
    result: dict[str, set[str]] = {}
    for (root, writer, run_id), targets in routes.items():
        path = _pinned_run(root, writer, run_id, state_root)
        for identifier in targets:
            if files := _stashed(path, identifier)[1]:
                result.setdefault(identifier, set()).update(file.name for file in files)
    return result
