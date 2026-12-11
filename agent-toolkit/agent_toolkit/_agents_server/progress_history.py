import datetime
import json
import os
import pathlib
import subprocess
from collections.abc import Callable, Mapping, Sequence
from functools import partial

from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

_MAX_RECORD_BYTES = 512 * 1024


def evidence_field(lines: Sequence[str], name: str, *, bullet: bool = True) -> str | None:
    prefix = f"{'- ' if bullet else ''}{name}: "
    values = [line.removeprefix(prefix).strip() for line in lines if line.startswith(prefix)]
    return values[0] if len(values) == 1 else None


def review_requests(
    head: str, round_number: str, followups: Sequence[str]
) -> tuple[dict[str, set[str]], list[tuple[str, str] | None], tuple[str, str]]:
    rounds = {head: {round_number}}
    requests: list[tuple[str, str] | None] = [(head, round_number)]
    for followup in followups:
        lines = followup.partition("\n## 補足\n")[0].splitlines()
        if not lines or lines[0] != "再レビューせよ":
            requests.append(None)
            continue
        round_number = evidence_field(lines[1:], "round", bullet=False) or ""
        head = evidence_field(lines[1:], "対象HEAD", bullet=False) or head
        rounds.setdefault(head, set()).add(round_number)
        requests.append((head, round_number))
    return rounds, requests, (head, round_number)


def review_response_times(
    session: str, engine: str, wanted_turns: set[int], responses: tuple[tuple[int, str], ...], now: float
) -> dict[int, float]:
    wanted = {body.strip() for turn, body in responses if turn in wanted_turns}
    turns: dict[str, set[int]] = {}
    for turn, body in responses:
        if (text := body.strip()) in wanted:
            turns.setdefault(text, set()).add(turn)
    stamps: dict[str, set[float]] = checked(partial(_review_text_timestamps, session, engine, wanted, now), {})
    return {
        turn: stamp
        for text, expected in turns.items()
        if len(matches := stamps.get(text, set())) == len(expected)
        for turn, stamp in zip(sorted(expected), sorted(matches), strict=True)
    }


def _review_text_timestamps(session: str, engine: str, wanted: set[str], now: float) -> dict[str, set[float]]:
    from agent_toolkit._common import session_record_paths  # pylint: disable=import-outside-toplevel

    if engine not in {"claude", "codex"}:
        return {}
    locate = session_record_paths.find_codex_records if engine == "codex" else session_record_paths.find_claude_records
    found: dict[str, set[float]] = {}
    for path in locate(session):
        with path.open("rb") as stream:
            offset = max(0, path.stat().st_size - _MAX_RECORD_BYTES)
            stream.seek(offset)
            if offset:
                stream.readline(_MAX_RECORD_BYTES)
            for raw in stream.read(_MAX_RECORD_BYTES).splitlines():
                if b'"assistant"' not in raw:
                    continue
                row = checked(partial(json.loads, raw), None)
                if not isinstance(row, dict):
                    continue
                payload = row.get("payload") if engine == "codex" and row.get("type") == "response_item" else None
                message = row.get("message") if engine == "claude" and row.get("type") == "assistant" else None
                if isinstance(payload, dict) and payload.get("role") == "assistant" and payload.get("phase") == "final_answer":
                    message = payload
                blocks = message.get("content") if isinstance(message, dict) else None
                if not isinstance(blocks, list):
                    continue
                text = "\n".join(
                    block["text"] for block in blocks if isinstance(block, dict) and isinstance(block.get("text"), str)
                ).strip()
                if text not in wanted or (stamp := checked(partial(read_timestamp, row.get("timestamp"), now), None)) is None:
                    continue
                found.setdefault(text, set()).add(stamp)
    return found


def _processing_times(notes: pathlib.Path, now: float, revision: str) -> dict[str, float] | None:
    result = git.run(
        ["log", "--max-count=256", "--grep=^chore: start processing ", "--format=%x1e%at", "--name-only", "-z", revision, "--"],
        cwd=notes,
        capture_output=True,
        text=True,
        timeout=2.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    if result.returncode or len(result.stdout) > _MAX_RECORD_BYTES:
        return None
    times: dict[str, float] = {}
    for block in result.stdout.split("\x1e")[1:]:
        raw_time, _, paths = block.partition("\0")
        if not raw_time.isdecimal():
            return None
        stamp = float(raw_time)
        if stamp > now:
            continue
        for raw in paths.strip("\n\0").split("\0"):
            name = pathlib.PurePosixPath(raw).name
            if DATED_NAME.fullmatch(name) and raw == f"{name[:4]}/{name[4:6]}/{name}":
                times[name] = max(stamp, times.get(name, stamp))
    return times


def processing_times(notes: pathlib.Path, now: float, revision: str = "HEAD") -> dict[str, float] | None:
    return checked(partial(_processing_times, notes, now, revision), None)


def read_timestamp(value: object, now: float, *, future: bool = False) -> float | None:
    if not isinstance(value, str):
        return None
    stamp = datetime.datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        return None
    seconds = stamp.timestamp()
    return seconds if future or seconds <= now else None


def checked[T](read: Callable[[], T], default: T) -> T:
    try:
        return read()
    except OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError:
        return default


def progress_coverage(
    session_id: str,
    *,
    activity: dict[str, str] | None = None,
    sessions: dict[str, dict] | None = None,
    environment: Mapping[str, str] | None = None,
) -> tuple[str | None, dict[str, str | None] | None]:
    """欠損のない同じルートの表示投影から稼働候補を返す。  pyfltr: allow-comment"""
    import os  # pylint: disable=import-outside-toplevel

    from agent_toolkit._agents_server import (  # pylint: disable=import-outside-toplevel
        delegation_ownership,
        session_listing,
        shared_layout,
        shared_roots,
    )
    from agent_toolkit._agents_server import state as _agents_server_state  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common import (  # pylint: disable=import-outside-toplevel
        session_launchers,
        session_registry,
        status_reader,  # pylint: disable=import-outside-toplevel
    )
    from agent_toolkit._common.next_action import ActionableError  # pylint: disable=import-outside-toplevel

    env = os.environ if environment is None else environment
    identity = shared_roots.resolve_conversation_root(env)
    if identity is None or identity.current_session_id != session_id or not identity.mapping_confirmed:
        return None, None
    root = identity.root_session_id
    parents: dict[str, str | None] = {}
    owner_seen = False
    cutoff = status_reader.heartbeat_cutoff()
    try:
        writer = shared_roots.resolve_wait_identity(env, None)
        if writer is None or writer.root_session_id != root:
            return root, None
        grants = delegation_ownership.children(session_id)
        transferred = {grant.session_id for grant in grants}
        outgoing = {
            grant.session_id for grant in delegation_ownership.physical_children(session_id) if grant.owner != session_id
        }
        routes: dict[str, dict[str, set[str]]] = {}
        for grant in grants:
            routes.setdefault(grant.source_root, {}).setdefault(grant.source_writer, set()).add(grant.session_id)
        sources: dict[pathlib.Path, dict[str, set[str]]] = {}
        for source_root, authorized in routes.items():
            source_paths = shared_layout.list_status_files(source_root, strict=True)
            for source_writer, ids in authorized.items():
                candidates = [path for path in source_paths if status_reader.is_projection_candidate(path, source_writer)]
                if not candidates:
                    return root, None
                for path in candidates:
                    sources.setdefault(path, {})[source_writer] = ids
        paths = shared_layout.list_status_files(root, strict=True)
        if len(set(paths) | sources.keys()) > 32:
            return root, None
        current_paths = set(paths)
        for path in dict.fromkeys([*paths, *sources]):
            if path.is_symlink() or path.stat().st_size > 512 * 1024:
                return root, None
            payload = status_reader.read_payload(path)
            rows = payload.get("sessions")
            if payload.get("version") != 1 or not isinstance(rows, list) or not isinstance(payload.get("heartbeat_at"), str):
                return root, None
            if not status_reader.heartbeat_is_current(payload, cutoff):
                if rows:
                    return root, None
                continue
            if not session_registry.ProcessIdentity.parse(payload.get("writer_process")).exists():
                return root, None
            host = payload.get("host_session_id")
            if host is not None and not session_launchers.valid_launcher(host):
                return root, None
            moved_ids = {
                identifier
                for source_writer, ids in sources.get(path, {}).items()
                if status_reader.is_writer_projection(path, source_writer, payload)
                for identifier in ids
            }
            current_path = path in current_paths
            owner_seen |= (
                current_path
                and path.name == writer.file_name
                and (writer.host_session_id is None or host == writer.host_session_id)
            )
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or not isinstance(identifier := row.get("session_id"), str)
                    or not shared_layout.valid_session_id(identifier)
                    or not isinstance(status := row.get("status"), str)
                ):
                    return root, None
                moved_here = identifier in moved_ids
                if not moved_here and (not current_path or identifier in transferred or identifier in outgoing):
                    continue
                parent = session_id if moved_here else host
                if status == "running" and payload.get("aggregate_projection") is True:
                    row = dict(row)
                    session_listing.apply_owner_exit(row)
                    status = row["status"]
                if sessions is not None:
                    sessions[identifier] = {**row, "parent_session_id": parent}
                if status not in _agents_server_state.TERMINAL_STATUSES:
                    if identifier in parents and parents[identifier] != parent:
                        return root, None
                    parents[identifier] = parent
                    if activity is not None and isinstance(stamp := row.get("updated_at"), str):
                        activity[identifier] = stamp
            if len(parents) > 128:
                return root, None
    except OSError, ValueError, ActionableError:
        return root, None
    return root, parents if owner_seen else None
