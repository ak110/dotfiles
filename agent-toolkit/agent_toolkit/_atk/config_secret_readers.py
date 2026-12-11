"""設定ファイルの資格情報を難読化して書いてよいかを、旧版の読み手が残っていないかで決める。  pyfltr: allow-comment

難読化した値を読めない旧版のコードは、稼働中の旧版の管理サービスと、使用中の旧版の配布物の複製から
起動した`apiKeyHelper`が設定ファイルを直接読む。どちらかが残る間は平文で書き、両方がなくなってから難読化する。
"""

from __future__ import annotations

import json
import pathlib

from agent_toolkit._common import agents_generation_index, plugin_root_leases, state_paths

OBFUSCATED_READER_MINIMUM = (2, 351, 0)


def _reads_obfuscated(version: object) -> bool:
    if not isinstance(version, str):
        return False
    try:
        return agents_generation_index.version_tuple(version) >= OBFUSCATED_READER_MINIMUM
    except ValueError:
        return False


def _registry_directories() -> list[pathlib.Path]:
    # process-loopが使う隔離領域とWindowsの権限別の領域も、同じ設定ファイルを読む。  pyfltr: allow-comment
    services = state_paths.state_dir() / "services"
    return sorted(path.parent for path in services.glob("agents-server*/generations.json"))


def _legacy_generation_running() -> bool:
    for directory in _registry_directories():
        with agents_generation_index.locked_index(directory, write=False) as data:
            for entry in data["generations"].values():
                if _reads_obfuscated(entry.get("version")):
                    continue
                if agents_generation_index.generation_process_liveness(entry.get("process")) is not False:
                    return True
    return False


def _legacy_plugin_copy_in_use() -> bool:
    for area in plugin_root_leases.leased_areas():
        if plugin_root_leases.completed_plugin_copy(area) is None:
            continue
        marker = json.loads((area / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER).read_text(encoding="utf-8"))
        if _reads_obfuscated(marker.get("version")):
            continue
        with plugin_root_leases.plugin_root_lock(area):
            if plugin_root_leases.plugin_root_in_use(area):
                return True
    return False


def ready() -> bool:
    """旧版の読み手が残っていないと確かめられたときだけ真を返す。判定できないときは偽を返す。  pyfltr: allow-comment"""
    try:
        return not _legacy_generation_running() and not _legacy_plugin_copy_in_use()
    except OSError, ValueError, KeyError, TypeError:
        return False
