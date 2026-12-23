"""更新の前の版の管理サービスが残す記録を作る。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import publication_identity, session_registry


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


def own_as(monkeypatch: pytest.MonkeyPatch, instance: str | None) -> None:
    """この後の登録の書き手を、管理サービス`instance`にする。  pyfltr: allow-comment"""

    def owner() -> str | None:
        selected = publication_identity.CURRENT.get()
        return instance if selected is None else selected.server_instance

    monkeypatch.setattr(session_registry, "owner_server_instance", owner)
