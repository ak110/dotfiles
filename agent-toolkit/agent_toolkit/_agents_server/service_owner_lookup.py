from __future__ import annotations

import hashlib
import json
import os
import pathlib

from agent_toolkit._agents_server import service_transport, service_types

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
