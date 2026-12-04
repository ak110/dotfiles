from __future__ import annotations

import contextlib
import enum
import json
import os
import pathlib
from typing import Any

from agent_toolkit._common import agents_generation_index, plugin_root_leases, state_paths
from agent_toolkit._common.next_action import ActionableError


class _ReaderReadiness(enum.Enum):
    READY = enum.auto()
    LEGACY_IN_USE = enum.auto()
    NO_COMPATIBLE_RECEIVER = enum.auto()
    INDETERMINATE = enum.auto()


_RETRY_REGISTRATION = {
    _ReaderReadiness.LEGACY_IN_USE: (
        "旧版を使う作業が残っています",
        "旧版での作業が終わるか新しい管理サービスへ引き継いでから、登録変更をやり直す",
    ),
    _ReaderReadiness.NO_COMPATIBLE_RECEIVER: (
        "新しい管理サービスで登録を読める状態になっていません",
        "配布を更新して新しい管理サービスを起動し、受付を確認してから登録変更をやり直す",
    ),
    _ReaderReadiness.INDETERMINATE: (
        "管理サービスの状態を確認できません",
        "管理サービスの状態ファイルと読み取り権限を確認し、原因を直してから登録変更をやり直す",
    ),
}


def require_compatible_readers() -> None:
    prepare_separated_format(required=True)


def prepare_separated_format(*, required: bool = False) -> bool:
    readiness = _prepare()
    if readiness is _ReaderReadiness.READY:
        return True
    if required:
        reason, next_action = _RETRY_REGISTRATION[readiness]
        raise ActionableError(f"リポジトリ登録の変更を保留しました。{reason}。", next_action=next_action)
    return False


def _prepare() -> _ReaderReadiness:
    try:
        with contextlib.ExitStack() as stack:
            snapshots = [
                (directory, stack.enter_context(agents_generation_index.repository_reader_boundary(directory)))
                for directory in _registry_directories()
            ]
            if all(_fenced(data) for _, data in snapshots):
                return _ReaderReadiness.READY
            if any(_legacy_in_use(directory, entry) for directory, data in snapshots for entry in _legacy_entries(data)):
                return _ReaderReadiness.LEGACY_IN_USE
            anchor = next(
                (
                    current
                    for _, data in snapshots
                    if (current := _compatible_current(data)) is not None
                    and current.get("ready")
                    and agents_generation_index.generation_process_alive(current["process"])
                ),
                None,
            )
            if anchor is None:
                return _ReaderReadiness.NO_COMPATIBLE_RECEIVER
            for directory, data in snapshots:
                if not _fenced(data):
                    _fence(data, anchor)
                    agents_generation_index.save_locked_index(directory, data)
    except OSError, ValueError, KeyError, TypeError:
        return _ReaderReadiness.INDETERMINATE
    return _ReaderReadiness.READY


def _registry_directories() -> list[pathlib.Path]:
    services = state_paths.state_dir() / "services"
    directories = [services / "agents-server"]
    if os.name == "nt":
        directories.extend((services / "agents-server-standard", services / "agents-server-elevated"))
    return directories


def _legacy_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        entry
        for entry in data["generations"].values()
        if not agents_generation_index.reads_separated_repositories(entry["version"])
    ]


def _compatible_current(data: dict[str, Any]) -> dict[str, Any] | None:
    current = data["generations"].get(data["current"])
    if current is None or not agents_generation_index.reads_separated_repositories(current["version"]):
        return None
    return current


def _fenced(data: dict[str, Any]) -> bool:
    return (
        data.get("repository_reader_minimum") == list(agents_generation_index.REPOSITORY_READER_MINIMUM)
        and _compatible_current(data) is not None
    )


def _fence(data: dict[str, Any], anchor: dict[str, Any]) -> None:
    legacy = _legacy_entries(data)
    current = _compatible_current(data)
    if current is None:
        # 切替前の受付でも参照する復旧候補だけを確保し、別の名前空間の生存・接続先は流用しない。pyfltr: allow-comment
        generation = anchor["generation"]
        current = {
            "generation": generation,
            "version": anchor["version"],
            "root": anchor["root"],
            "epoch": data["next_epoch"],
            "ready": False,
            "process": "",
        }
        data["generations"][generation] = current
        data["current"] = generation
        data["next_epoch"] += 1
    else:
        # 切替のロック取得前に従来の受付が取得した予約も、現行受付より前に置く。pyfltr: allow-comment
        old_epoch = current["epoch"]
        required_epoch = max((entry["epoch"] + 1 for entry in legacy), default=old_epoch)
        if (shift := required_epoch - old_epoch) > 0:
            for entry in data["generations"].values():
                if entry["epoch"] >= old_epoch and entry not in legacy:
                    entry["epoch"] += shift
            data["next_epoch"] += shift
    for entry in legacy:
        entry.update(epoch=0, ready=False, retired=True)
    data["repository_reader_minimum"] = list(agents_generation_index.REPOSITORY_READER_MINIMUM)


def _legacy_in_use(directory: pathlib.Path, entry: dict[str, Any]) -> bool:
    if agents_generation_index.generation_process_alive(entry.get("process")):
        return True
    try:
        discovery = json.loads((directory / f"{entry['generation']}.json").read_bytes())
    except FileNotFoundError:
        discovery = {}
    if not isinstance(discovery, dict):
        raise ValueError("登録の読者を確認する記録の形式が不正です")
    if agents_generation_index.generation_process_alive(discovery.get("process")):
        return True
    root = pathlib.Path(entry["root"])
    return plugin_root_leases.completed_plugin_copy(root.parent) == root and plugin_root_leases.plugin_root_in_use(root.parent)
