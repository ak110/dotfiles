from __future__ import annotations

import contextlib
import enum
import json
import os
import pathlib
from typing import Any, TypedDict

from agent_toolkit._common import agents_generation_index, plugin_root_leases, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check


class _ReaderReadiness(enum.Enum):
    READY = enum.auto()
    LEGACY_IN_USE = enum.auto()
    INDETERMINATE = enum.auto()


_RETRY_REGISTRATION = {
    _ReaderReadiness.LEGACY_IN_USE: (
        "旧版を使う作業が残っています",
        "旧版での作業が終わるか、新しい管理サービスへ引き継ぐまで待つ",
    ),
    _ReaderReadiness.INDETERMINATE: (
        "管理サービスの状態を確認できません",
        "管理サービスを実行する端末で「atk agents list」が動くことを確かめる",
    ),
}


def require_compatible_readers(operation: str = "変更", *, short_name_retry: str | None = None) -> None:
    prepare_separated_format(required=True, operation=operation, short_name_retry=short_name_retry)


def prepare_separated_format(*, required: bool = False, operation: str = "変更", short_name_retry: str | None = None) -> bool:
    readiness = _prepare()
    if readiness is _ReaderReadiness.READY:
        return True
    if required:
        reason, next_action = _RETRY_REGISTRATION[readiness]
        message = f"リポジトリ登録の{operation}を保留しました。{reason}。"
        if short_name_retry is not None:
            message += "この操作では短縮名も保存していません。"
            message += short_name_retry
        raise ActionableError(message, next_action=f"{next_action}。その後、登録の{operation}をやり直す")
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
            legacy = [_legacy_in_use(directory, entry) for directory, data in snapshots for entry in _legacy_entries(data)]
            if True in legacy:
                return _ReaderReadiness.LEGACY_IN_USE
            if None in legacy:
                return _ReaderReadiness.INDETERMINATE
            # 旧版が使用中でないことは上で確かめたため、互換の世代の稼働は求めない。  pyfltr: allow-comment
            # 稼働中の世代を優先し、なければ記録だけの互換の世代を使う。  pyfltr: allow-comment
            # それもなければ起動情報を写さずに境界だけを書く。  pyfltr: allow-comment
            compatible = [current for _, data in snapshots if (current := _compatible_current(data)) is not None]
            anchor = next(
                (
                    current
                    for current in compatible
                    if current.get("ready") and agents_generation_index.generation_process_liveness(current["process"]) is True
                ),
                next(iter(compatible), None),
            )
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
    return data.get("repository_reader_minimum") == list(agents_generation_index.REPOSITORY_READER_MINIMUM) and (
        _compatible_current(data) is not None or all(entry.get("retired") for entry in _legacy_entries(data))
    )


class _RecoveryGeneration(TypedDict):
    generation: str
    version: str
    root: str
    epoch: int
    ready: bool
    process: str


def _fence(data: dict[str, Any], anchor: dict[str, Any] | None) -> None:
    legacy = _legacy_entries(data)
    current = _compatible_current(data)
    if current is None and anchor is not None:
        # 切替前の受付でも参照する復旧候補だけを確保し、別の名前空間の生存・接続先は流用しない。pyfltr: allow-comment
        generation = anchor["generation"]
        recovery: _RecoveryGeneration = {
            "generation": generation,
            "version": anchor["version"],
            "root": anchor["root"],
            "epoch": data["next_epoch"],
            "ready": False,
            "process": "",
        }
        data["generations"][generation] = recovery
        data["current"] = generation
        data["next_epoch"] += 1
    elif current is not None:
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


def _legacy_in_use(directory: pathlib.Path, entry: dict[str, Any]) -> bool | None:
    indexed = agents_generation_index.generation_process_liveness(entry.get("process"))
    if indexed is True:
        return True
    try:
        discovery = json.loads((directory / f"{entry['generation']}.json").read_bytes())
    except FileNotFoundError:
        discovery = {}
    if not isinstance(discovery, dict):
        raise ValueError(Check.MISTAKE.explain("登録の読者を確認する記録の形式が不正です"))
    observed = agents_generation_index.generation_process_liveness(discovery.get("process"))
    if observed is True:
        return True
    root = pathlib.Path(entry["root"])
    if plugin_root_leases.completed_plugin_copy(root.parent) == root and plugin_root_leases.plugin_root_in_use(root.parent):
        basis = plugin_root_leases.usage_basis()
        return True if basis and basis.get("confirmed") is True else None
    return None if indexed is None or observed is None else False
