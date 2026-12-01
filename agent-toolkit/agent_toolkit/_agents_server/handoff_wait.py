from __future__ import annotations

import contextlib
import json
import pathlib
from collections.abc import Generator, Iterable, Iterator

from agent_toolkit._agents_server import shared_layout
from agent_toolkit._common import file_lock
from agent_toolkit._common.json_lines import split_lines
lazy from agent_toolkit._agents_server import delegation_ownership, notice_inbox, retained_results, wait_run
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
        if not (result.exists() or notices):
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
        result, notices = _stashed(_pinned_run(root, writer, run_id, state_root), grant.session_id)
        if result.exists() or notices:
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
) -> tuple[dict | None, str | None, list[dict[str, str]]]:
    identifier = grant.session_id
    target_result = stash / "results" / f"{identifier}.json"
    target_notices = stash / "notices"
    for root, writer, run_id in grant.wait_stashes:
        with _try_source_lock(root, writer, state_root, active_route) as available:
            if not available:
                return None, None, []
            path = _pinned_run(root, writer, run_id, state_root)
            if path.with_suffix("") == stash:
                continue
            result, notices = _stashed(path, identifier)
            if result.exists() and not target_result.exists():
                target_result.parent.mkdir(parents=True, exist_ok=True)
                result.replace(target_result)
            for prior in notices:
                target_notices.mkdir(parents=True, exist_ok=True)
                target = target_notices / prior.name
                if not target.exists():
                    prior.replace(target)
    result, error = retained_results.take_result(
        grant.source_root,
        identifier,
        grant.source_writer,
        collector="atk-agents-wait",
        state_root=state_root,
        stash_path=target_result,
        expected_turn_seq=retained_results.stashed_result_turn(target_result) if target_result.exists() else None,
    )
    if error is not None:
        return None, error, []
    notices = notice_inbox.take_notices(
        grant.source_root,
        identifier,
        state_root,
        recipient_session_id=grant.owner,
        owner_status_file=grant.source_writer,
        stash_directory=target_notices,
    )
    return result, None, notices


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
