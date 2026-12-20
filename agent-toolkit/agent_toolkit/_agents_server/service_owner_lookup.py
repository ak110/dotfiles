from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
from collections.abc import Generator

from agent_toolkit._agents_server import service_transport, service_types
from agent_toolkit._common import private_directory
from agent_toolkit._common.atomic_file import atomic_write

_UNIX_PATH_BYTES = 107


def _key(instance: str) -> str:
    return hashlib.sha256(instance.encode()).hexdigest()


def _record_path(directory: pathlib.Path, instance: str) -> pathlib.Path:
    return directory / "owners" / f"{_key(instance)}.json"


def socket_path(directory: pathlib.Path, instance: str) -> pathlib.Path | None:
    if os.name == "nt":
        return None
    path = directory.resolve() / f"o-{_key(instance)[:24]}"
    return path if len(os.fsencode(path)) <= _UNIX_PATH_BYTES else None


def process_ended(identity: str) -> bool:
    pid = int(identity.split(":", 1)[0])
    try:
        return service_transport.process_identity(pid) != identity
    except FileNotFoundError, ProcessLookupError:
        return True
    except OSError:
        return False


def lookup(directory: pathlib.Path, instance: str) -> service_types.ReadyTarget | None:
    """接続時の相手確認と操作の認可は別に行う。  pyfltr: allow-comment"""
    try:
        target = json.loads(_record_path(directory, instance).read_text(encoding="utf-8"))
        if not isinstance(target, dict) or target.get("server_instance") != instance:
            return None
        generation = target["generation"]
        process = target["process"]
        if not isinstance(generation, str) or not generation or not isinstance(process, str):
            return None
        if not isinstance(target.get("root"), str) or type(target.get("epoch")) is not int:
            return None
        pid, started = process.split(":")
        endpoint = service_transport.endpoint(directory, generation)
        alternate = socket_path(directory, instance)
        if (
            not pid.isascii()
            or not pid.isdecimal()
            or int(pid) <= 0
            or not started.isascii()
            or not started.isdecimal()
            or target["endpoint"] != endpoint
            or target.get("owner_endpoint") not in (None, str(alternate) if alternate is not None else None)
        ):
            return None
        return target
    except OSError, ValueError, KeyError:
        return None


@contextlib.contextmanager
def advertise(directory: pathlib.Path, target: service_types.ReadyTarget, alternate: pathlib.Path | None) -> Generator[None]:
    path = _record_path(directory, target["server_instance"])
    path.parent.mkdir(mode=private_directory.MODE, exist_ok=True)
    payload = json.dumps({**target, "owner_endpoint": None if alternate is None else str(alternate)})
    atomic_write(path, payload)
    try:
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            if path.read_text(encoding="utf-8") == payload:
                path.unlink()
