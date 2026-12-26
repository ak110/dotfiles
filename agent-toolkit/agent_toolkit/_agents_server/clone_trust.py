from __future__ import annotations

import json
import logging
import os
import pathlib
import shutil
import subprocess
from collections.abc import Mapping

from agent_toolkit._agents_server import child_environment
from agent_toolkit._atk import config_repositories, config_settings
from agent_toolkit._common import process_tree, storage_locations
from agent_toolkit._git import remote

_LOG = logging.getLogger("agent-toolkit.agents-server.clone-trust")
_TIMEOUT = 20.0
TRUSTED_PATHS_ENV = "MISE_TRUSTED_CONFIG_PATHS"


def environment(cwd: str) -> dict[str, str]:
    """managed-tempにある、信頼済みリポジトリの複製で起動する担当へ足す環境変数を返す。

    `mise trust`はユーザーの信頼登録に残るため、担当のプロセスだけが読む環境変数で渡す。
    複製の元を確かめられない時は空を返し、起動前の確認が起動を断る。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        directory = pathlib.Path(cwd).resolve()
        if not directory.is_relative_to(storage_locations.managed_temp_dir().resolve()):
            return {}
        inherited = child_environment.inherited()
        mise = shutil.which("mise", path=inherited.get("PATH"))
        if mise is None:
            return {}
        clone = config_repositories.git_storage(directory)
        if clone is None or not _copied_from_trusted(mise, clone, inherited):
            return {}
        paths = _trusted_paths(mise, inherited)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        _LOG.warning("複製の元の信頼を確かめられません: cwd=%s error=%s", cwd, error)
        return {}
    return {TRUSTED_PATHS_ENV: os.pathsep.join([*paths, str(clone.worktree)])}


def _copied_from_trusted(mise: str, clone: config_repositories.GitStorage, inherited: Mapping[str, str]) -> bool:
    seen = {clone.worktree}
    current = clone
    while current.origin is not None:
        local = remote.existing_local_path(current.origin)
        if local is None:
            registered = config_settings.repository_settings(check_paths=False, read_only=True)
            path = registered.get(remote.normalize_remote_url(current.origin), {}).get("path")
            return bool(path) and _trusted(mise, pathlib.Path(path), inherited)
        source = config_repositories.git_storage(local)
        if source is None or source.worktree in seen:
            return False
        if _trusted(mise, source.worktree, inherited):
            return True
        seen.add(source.worktree)
        current = source
    return False


def _trusted(mise: str, directory: pathlib.Path, inherited: Mapping[str, str]) -> bool:
    lines = _run_mise([mise, "trust", "--show"], directory, inherited).splitlines()
    states = [line.rpartition(": ")[2].strip() for line in lines if ": " in line]
    return bool(states) and all(state == "trusted" for state in states)


def _trusted_paths(mise: str, inherited: Mapping[str, str]) -> list[str]:
    """この環境変数は設定の`trusted_config_paths`を置き換えるため、設定の値も渡して信頼済みの場所を保つ。

    pyfltr: allow-comment(外部制約)
    """
    if value := inherited.get(TRUSTED_PATHS_ENV):
        return value.split(os.pathsep)
    configured = _run_mise([mise, "settings", "get", "trusted_config_paths"], storage_locations.home(), inherited)
    return [str(path) for path in json.loads(configured or "[]")]


def _run_mise(command: list[str], cwd: pathlib.Path, inherited: Mapping[str, str]) -> str:
    return process_tree.run_with_timeout(
        command,
        cwd=cwd,
        env=inherited,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_TIMEOUT,
        check=True,
    ).stdout
