from __future__ import annotations

import contextlib
import logging
import os
import pathlib
import shutil
import stat
import typing
from collections.abc import Iterable

from agent_toolkit._atk.managed_temp import paths, permissions
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import plugin_root_leases
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.managed-temp")

PLUGIN_ROOT_PREFIX = "agents-server-plugin-root"


def validate_managed_temp(path_arg: pathlib.Path | str) -> pathlib.Path:
    path = paths.contained_target(path_arg)
    try:
        metadata = path.lstat()
    except OSError as error:
        raise ManagedTempError(f"管理対象を検証できない: {path}: {error}") from error
    if not stat.S_ISDIR(metadata.st_mode):
        raise ManagedTempError(
            Check.OWNER.explain(f"管理対象が通常ディレクトリではない: {path}"),
            next_action=ManagedTempError.PERMISSION_NEXT_ACTION,
        )
    return path


def list_managed_temp(prefix: str | None = None) -> list[pathlib.Path]:
    if prefix is not None:
        paths.require_valid_prefix(prefix)
    root = paths.temp_root_path()
    try:
        children = list(os.scandir(root))
    except FileNotFoundError:
        return []
    return sorted(
        root / child.name
        for child in children
        if (prefix is None or child.name.startswith(f"{prefix}-"))
        and child.is_dir(follow_symlinks=False)
        and not paths.is_link(child.stat(follow_symlinks=False))
    )


def expired_plugin_copies(areas: Iterable[pathlib.Path], now: float) -> list[pathlib.Path]:
    cutoff = now - paths.PLUGIN_ROOT_MAX_AGE_SECONDS
    expired: list[pathlib.Path] = []
    for area in areas:
        with contextlib.suppress(OSError):
            if (area / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER).lstat().st_mtime < cutoff:
                expired.append(area)
    return expired


@plugin_root_leases.reuse_process_observation()
def remove_expired_plugin_copies(now: float) -> list[pathlib.Path]:
    """使用中の複製と、ほかのプロセスが消している複製は残し、日次の掃引に任せる。 pyfltr: allow-comment(判断の理由)"""
    removed: list[pathlib.Path] = []
    for area in expired_plugin_copies(list_managed_temp(plugin_root_leases.SHARED_PLUGIN_ROOT_PREFIX), now):
        # 先の複製を消す間に使われうるため、消す直前に調べ直す。 pyfltr: allow-comment(判断の理由)
        if plugin_root_in_use(area) or not expired_plugin_copies([area], now):
            continue
        try:
            remove_tree(area)
        except (OSError, ManagedTempError) as error:
            _LOG.warning("plugin_copy_not_removed area=%s error=%s", area, error)
        else:
            removed.append(area)
    return removed


def top_level_area(path: pathlib.Path) -> pathlib.Path:
    root = paths.temp_root_path()
    return root / path.relative_to(root).parts[0]


def plugin_root_in_use(area: pathlib.Path) -> bool:
    if not area.name.startswith(PLUGIN_ROOT_PREFIX):
        return False
    try:
        with plugin_root_leases.plugin_root_lock(area, blocking=False):
            return plugin_root_leases.plugin_root_in_use(area)
    except OSError:
        return True


def _retry_writable(function: typing.Callable[[str], object], path: str, error: BaseException) -> None:
    if isinstance(error, FileNotFoundError):
        return
    if not isinstance(error, PermissionError):
        raise error
    if function not in (os.unlink, os.remove, os.rmdir):
        raise error
    target = path if os.name == "nt" else os.path.dirname(path)
    metadata = os.lstat(target)
    if os.name == "posix" and metadata.st_uid != os.geteuid():
        raise error
    os.chmod(target, stat.S_IMODE(metadata.st_mode) | (stat.S_IWRITE if os.name == "nt" else 0o700))
    function(path)


def remove_tree(path: pathlib.Path) -> None:
    area = top_level_area(path)
    if area.name.startswith(PLUGIN_ROOT_PREFIX):
        with plugin_root_leases.plugin_root_lock(area, blocking=False):
            if plugin_root_leases.plugin_root_in_use(area):
                raise ManagedTempError(Check.OWNER.explain(f"使用中または使用状態を確認できない配布物のため回収しない: {area}"))
            remove_directory(path)
        return
    remove_directory(path)


def remove_directory(path: pathlib.Path) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(metadata.st_mode) or paths.is_link(metadata):
        path.unlink(missing_ok=True)
        return
    try:
        shutil.rmtree(path, onexc=_retry_writable)
    except PermissionError:
        if os.name != "posix":
            raise
        permissions.prepare_tree(path)
        shutil.rmtree(path, onexc=_retry_writable)


def cleanup_managed_temp(path_arg: pathlib.Path | str) -> None:
    path = paths.contained_target(path_arg)
    if not os.path.lexists(path):
        return
    area = top_level_area(path)
    if plugin_root_in_use(area):
        raise ManagedTempError(
            Check.OWNER.explain(
                f"使用中または使用状態を確認できない配布物のため回収しない: {area}。{plugin_root_leases.usage_details()}"
            ),
            next_action="利用プロセスの終了後に再実行する。期限後の自動掃引でも再判定する",
        )
    try:
        remove_tree(path)
    except OSError as error:
        raise ManagedTempError(f"管理対象を回収できない: {path}: {error}") from error
