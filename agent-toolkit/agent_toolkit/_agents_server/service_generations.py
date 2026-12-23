"""更新の前の版の管理サービスが書いた、受付世代の記録（`generations.json`）を読む。  pyfltr: allow-comment

この版は世代を予約も公開もしない。
"""

from __future__ import annotations

import contextlib
import json
import pathlib
from contextlib import AbstractContextManager
from typing import cast

from agent_toolkit._agents_server import service_transport, service_types
from agent_toolkit._common import agents_generation_index

_LOAD_SUFFIX = ".load.json"


def _ready_process(path: pathlib.Path) -> str | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))["process"]
    except FileNotFoundError:
        return None


class GenerationRegistry:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory

    def _locked(self, *, write: bool = True) -> AbstractContextManager[service_types.GenerationIndex]:
        return cast(
            "AbstractContextManager[service_types.GenerationIndex]",
            agents_generation_index.locked_index(self.directory, write=write),
        )

    def current(self) -> service_types.PublishedGeneration | None:
        """現行受付先を読み、接続先の生存・認証は通信境界で確かめる。"""
        return cast("service_types.PublishedGeneration | None", agents_generation_index.current_generation(self.directory))

    def generations(self) -> dict[str, service_types.GenerationEntry]:
        with self._locked(write=False) as data:
            return {name: entry.copy() for name, entry in data["generations"].items()}

    def forget_exited(self) -> int:
        """退役を記録できずに終了した世代の発見・負荷情報を消し、件数を返す。  pyfltr: allow-comment

        世代と順序（epoch）の記録は消さない。消すと、古い版の接続が旧世代を新しい順序で予約し直し、受付先を旧コードへ戻せる。
        受付先は対象にしない。受付先でなく、まだ`ready`でない世代は、古い版が次に始める候補として残す。
        公開されずに終わった予約（`process`のない世代）は、受付記録のプロセスが終了していれば、その受付記録と負荷記録を消す。
        """
        removed = 0
        with self._locked(write=False) as data:
            entries = data["generations"]
            for name, entry in entries.items():
                process = entry.get("process")
                if not process and name != data["current"]:
                    removed += self._forget_unpublished(name)
                    continue
                if (
                    name == data["current"]
                    or not entry.get("ready")
                    or not process
                    or service_transport.process_alive(process)
                    or self._has_live_successor(name, process)
                ):
                    continue
                found = False
                with contextlib.suppress(OSError, ValueError):
                    receipt = self.directory / f"{name}.json"
                    if _ready_process(receipt) == process:
                        receipt.unlink()
                        found = True
                with contextlib.suppress(OSError):
                    (self.directory / (name + _LOAD_SUFFIX)).unlink()
                    found = True
                removed += found
        return removed

    def _forget_unpublished(self, name: str) -> bool:
        receipt = self.directory / f"{name}.json"
        try:
            ready_process = _ready_process(receipt)
        except OSError, ValueError, KeyError, TypeError:
            return False
        if ready_process is None or agents_generation_index.generation_process_alive(ready_process):
            return False
        with contextlib.suppress(OSError):
            receipt.unlink()
        with contextlib.suppress(OSError):
            (self.directory / (name + _LOAD_SUFFIX)).unlink()
        return True

    def _has_live_successor(self, generation: str, process: str | None) -> bool:
        ready_process = _ready_process(self.directory / f"{generation}.json")
        return ready_process != process and agents_generation_index.generation_process_alive(ready_process)
