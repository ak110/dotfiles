"""更新の前の版の管理サービスが残す記録を作る。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import os
import pathlib
from collections.abc import Generator
from typing import Any

import pytest

from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import publication_identity, service_alive, session_registry


class OldRegistry(GenerationRegistry):
    def reserve(self, generation: str, root: pathlib.Path, version: str) -> None:
        with self._locked() as data:
            data["generations"][generation] = {
                "generation": generation,
                "epoch": data["next_epoch"],
                "root": str(root),
                "version": version,
                "ready": False,
            }
            data["next_epoch"] += 1

    def publish(self, generation: str, **published: Any) -> None:
        with self._locked() as data:
            data["generations"][generation].update(ready=True, **published)
            data["current"] = generation


@contextlib.contextmanager
def hold_alive(directory: pathlib.Path, identity: str) -> Generator[None]:
    """古い版の管理サービスが寿命の間置く、生存の印（`service_alive`）を保持する。  pyfltr: allow-comment"""
    if os.name == "nt":
        yield
        return
    import fcntl

    path = service_alive.marker(directory, identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        service_alive.register(directory)
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


def own_as(monkeypatch: pytest.MonkeyPatch, instance: str | None) -> None:
    """この後の登録の書き手を、管理サービス`instance`にする。  pyfltr: allow-comment"""

    def owner() -> str | None:
        selected = publication_identity.CURRENT.get()
        return instance if selected is None else selected.server_instance

    monkeypatch.setattr(session_registry, "owner_server_instance", owner)
