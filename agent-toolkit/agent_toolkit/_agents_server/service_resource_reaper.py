"""受付先でない世代のbrokerに残り、どの世代も参照しない資源を閉じる。

元の世代は、所有を移した資源の回収を待って終了しない。
移った先の世代が取り込みに失敗する、または会話を解放した後も資源が残ると、
委譲先のCLIは元の世代の子として残り、元の世代も退役しない（2026-12-08、euryaleで3世代が約10時間残った）。  pyfltr: allow-comment
"""

from __future__ import annotations

import json
import logging
import pathlib
from collections.abc import Callable, Mapping
from typing import TypedDict

import psutil

from agent_toolkit._agents_server import service_rpc
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common import agents_generation_index, process_identity

_LOG = logging.getLogger(__name__)
SWEEP_SECONDS = 60.0


class ResourceOwner(TypedDict, total=False):
    server_instance: str
    process: str
    endpoint: str


class ResourceReaper:
    def __init__(
        self,
        broker: ResourceBroker,
        local_owner: str,
        generations: Callable[[], Mapping[str, ResourceOwner]],
        held_locally: Callable[[str], bool],
        instance_directory: pathlib.Path | None = None,
    ) -> None:
        self._broker = broker
        self._local_owner = local_owner
        self._generations = generations
        self._held_locally = held_locally
        self._instance_directory = instance_directory
        self._suspects: dict[str, str] = {}
        self._next = 0.0

    async def sweep(self, now: float) -> list[str]:
        if now < self._next:
            return []
        self._next = now + SWEEP_SECONDS
        reclaimed = []
        suspects = {}
        for identifier, owner in self._broker.owners().items():
            if await self._held(identifier, owner) is not False:
                continue
            if self._suspects.get(identifier) != owner:
                suspects[identifier] = owner
                continue
            try:
                await self._broker.reclaim(identifier, owner)
            except PermissionError, KeyError:
                continue
            _LOG.warning("どの世代も参照しない資源を元の世代で閉じました: resource=%s 所有世代=%s", identifier, owner)
            reclaimed.append(identifier)
        self._suspects = suspects
        return reclaimed

    async def _held(self, identifier: str, owner: str) -> bool | None:
        """参照されていればTrue、参照されていなければFalse、確かめられなければNoneを返す。  pyfltr: allow-comment"""
        if owner == self._local_owner:
            return self._held_locally(identifier)
        entry = next((item for item in self._generations().values() if item.get("server_instance") == owner), None)
        if entry is None:
            # 同じ世代の再起動で記録が上書きされると元の所有者は消えるため、診断記録で生死を確かめる。 pyfltr: allow-comment
            return None if self._instance_alive(owner) is not False else False
        liveness = agents_generation_index.generation_process_liveness(entry.get("process"))
        if liveness is False:
            return False
        if liveness is None:
            return None
        try:
            held = await service_rpc.request(entry, "resource_held", {"resource_id": identifier}, timeout=30)
        except Exception:  # noqa: BLE001  # 照会できない所有世代の資源は参照されているものとして残す
            _LOG.debug("資源の参照を照会できません: resource=%s 所有世代=%s", identifier, owner, exc_info=True)
            return None
        return held if isinstance(held, bool) else None

    def _instance_alive(self, instance_id: str) -> bool | None:
        """起動単位の診断記録の`started`から生死を返す。記録がないか読めなければNone。  pyfltr: allow-comment"""
        if self._instance_directory is None:
            return None
        try:
            with (self._instance_directory / f"{instance_id}.jsonl").open(encoding="utf-8") as stream:
                started = json.loads(stream.readline())
            pid, create_time = started["pid"], started["create_time"]
            if started.get("event") != "started" or not isinstance(pid, int) or not isinstance(create_time, float):
                return None
        except OSError, ValueError, KeyError, TypeError:
            return None
        try:
            process = psutil.Process(pid)
            if process_identity.terminated(process):
                return False
            return True if process_identity.matches(process, create_time, conservative=True) else None
        except psutil.NoSuchProcess:
            return False
        except psutil.Error:
            return None
