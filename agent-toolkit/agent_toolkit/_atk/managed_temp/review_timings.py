from __future__ import annotations

import hashlib
import json
import math
import os
import pathlib
import re
import stat
from collections.abc import Mapping

from agent_toolkit._atk.managed_temp import creation, paths, permissions
from agent_toolkit._common import atomic_file, private_directory, session_launchers, session_review_storage
from agent_toolkit._common.json_lines import split_lines

FILENAME = "hook-timings.jsonl"
_MAX_BYTES = 64 * 1024
_MAX_PENDING_BYTES = 1024 * 1024
_METRIC_FIELDS = frozenset(("event", "operation", "stage", "seconds", "status"))
_SNAPSHOT_NAME = re.compile(r"[a-f0-9]{64}\.jsonl")


def _key(identity: Mapping[str, object]) -> str | None:
    host = identity.get("host")
    session_id = session_launchers.valid_launcher(identity.get("session_id"))
    if host not in ("claude", "codex", "opencode") or session_id is None:
        return None
    return f"{host}-{session_id}"


def _name(key: str, generation: str) -> str:
    return hashlib.sha256(f"{key}\0{generation}".encode()).hexdigest() + ".jsonl"


def _owned(info: os.stat_result, kind: int) -> bool:
    return (
        stat.S_IFMT(info.st_mode) == kind
        and not paths.is_link(info)
        and (not hasattr(os, "geteuid") or info.st_uid == os.geteuid())
    )


def _directory(name: str, *, create: bool = False) -> pathlib.Path:
    parent = session_review_storage.directory()
    target = parent / name
    if not _owned(parent.lstat(), stat.S_IFDIR):
        raise OSError("振り返り状態のディレクトリを確認できない")
    if create:
        target.mkdir(mode=private_directory.MODE, exist_ok=True)
    if not _owned(target.lstat(), stat.S_IFDIR):
        raise OSError("計測の退避ディレクトリを確認できない")
    return target


def _read_bounded(path: pathlib.Path, limit: int = _MAX_BYTES) -> bytes | None:
    info = path.lstat()
    if not _owned(info, stat.S_IFREG) or info.st_nlink != 1 or info.st_size > limit:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with permissions.descriptor(path, flags) as opened:
        opened_info = os.fstat(opened)
        if not os.path.samestat(info, opened_info) or opened_info.st_nlink != 1:
            return None
        data = os.read(opened, limit + 1)
        current = os.fstat(opened)
    if len(data) != info.st_size or (info.st_size, info.st_mtime_ns) != (current.st_size, current.st_mtime_ns):
        return None
    return data


def _pending_identity(path: pathlib.Path) -> tuple[str, str, str] | None:
    data = _read_bounded(path, _MAX_PENDING_BYTES)
    if data is None or not isinstance(record := json.loads(data), dict):
        return None
    key = _key(record)
    generation = record.get("generation")
    session_id = record.get("session_id")
    if (
        key is None
        or not isinstance(generation, str)
        or not generation
        or not isinstance(session_id, str)
        or record.get("key") != key
        or path.name != f"{key}.json"
    ):
        return None
    return key, generation, session_id


def _pending() -> dict[str, str]:
    pending: dict[str, str] = {}
    try:
        directory = _directory("pending")
    except FileNotFoundError:
        return pending
    for path in directory.glob("*.json"):
        try:
            identity = _pending_identity(path)
        except OSError, ValueError:
            continue
        if identity is not None:
            key, generation, session_id = identity
            pending[_name(key, generation)] = session_id
    return pending


def _only_metrics(data: bytes) -> bool:
    if not data or not data.endswith(b"\n"):
        return False
    try:
        lines = split_lines(data.decode())
    except UnicodeDecodeError:
        return False
    for line in lines:
        value = json.loads(line)
        if not isinstance(value, dict) or value.keys() != _METRIC_FIELDS:
            return False
        seconds = value["seconds"]
        if (
            any(not isinstance(value[key], str) or len(value[key]) > 128 for key in _METRIC_FIELDS - {"seconds"})
            or isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or not 0 <= seconds < math.inf
        ):
            return False
    return True


def retain_pending() -> None:
    try:
        pending = _pending()
        destination = _directory("hook-timings", create=bool(pending))
    except OSError, ValueError:
        return
    for name, session_id in pending.items():
        try:
            directory = creation.find_session_temp(session_id)
            if directory is None:
                continue
            source = directory / FILENAME
            target = destination / name
            try:
                previous = target.lstat()
            except FileNotFoundError:
                pass
            else:
                if not _owned(previous, stat.S_IFREG) or previous.st_mtime_ns >= source.lstat().st_mtime_ns:
                    continue
            data = _read_bounded(source)
            if data is not None and _only_metrics(data):
                atomic_file.atomic_write(target, data)
        except OSError, ValueError:
            continue
    try:
        for target in destination.iterdir():
            if _SNAPSHOT_NAME.fullmatch(target.name) and target.name not in pending and _owned(target.lstat(), stat.S_IFREG):
                target.unlink(missing_ok=True)
    except OSError:
        pass


def retained(identity: Mapping[str, object]) -> tuple[pathlib.Path, bytes] | None:
    try:
        key = _key(identity)
        generation = identity.get("generation")
        if key is None or not isinstance(generation, str) or not generation:
            return None
        target = _pending_identity(_directory("pending") / f"{key}.json")
        if target is None or target[1] != generation:
            return None
        path = _directory("hook-timings") / _name(key, generation)
        data = _read_bounded(path)
        return (path, data) if data is not None else None
    except OSError, ValueError:
        return None
