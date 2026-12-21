from __future__ import annotations

import os
import pathlib
import re
import stat

from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import private_directory
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common import storage_locations as _storage_locations
from agent_toolkit._common.rejection import Check

MAX_AGE_DAYS = 7
"""一時root直下の対象を自動削除するまでの日数。配下を含む最終更新からの経過で判定する。"""

PLUGIN_ROOT_MAX_AGE_SECONDS = 24 * 60 * 60
"""保持配布物の複製を、最終使用（完成markerの更新時刻）から日次の掃引で回収するまでの秒数。  pyfltr: allow-comment

起動したサーバーの世代の終了では消さない。担当はその世代より長く生き、起動本文が指す実体を使い続けるためである。
"""

FINISHED_SESSION_MAX_AGE_SECONDS = 24 * 60 * 60
"""終了を確かめた会話の領域を、配下を含む最終更新から回収するまでの秒数。

終了を確かめられない領域は`MAX_AGE_DAYS`に従う。
pyfltr: allow-comment
"""

AUTOMATED_SESSION_MAX_AGE_SECONDS = 60 * 60
"""終了を確かめた自動起動の会話・作業契約・振り返り準備の領域を、最終更新から回収するまでの秒数。  pyfltr: allow-comment"""

AUTOMATED_SESSION_MARKER = ".automated-session"

LEGACY_MARKER_NAME = ".agent-toolkit-managed-temp.json"
"""領域の内側へ書かれていた管理情報のファイル名。旧形式を使うプロセスとの混在期間の判定にだけ読む。"""

_PREFIX_RULES = (
    ("空にできない", lambda value: value != ""),
    ("英小文字・数字・ハイフンだけを使える", lambda value: re.fullmatch(r"[a-z0-9-]+", value) is not None),
    ("先頭と末尾をハイフンにできない", lambda value: not value.startswith("-") and not value.endswith("-")),
    ("ハイフンを連続させられない", lambda value: "--" not in value),
)
"""prefixの受理条件と、条件ごとの説明文。"""


def require_valid_prefix(prefix: str) -> None:
    for description, satisfied in _PREFIX_RULES:
        if not satisfied(prefix):
            raise ManagedTempError(Check.MISTAKE.explain(f"prefixが条件を満たしていません（{description}）: {prefix}"))


def _temp_root_path() -> pathlib.Path:
    try:
        return _storage_locations.managed_temp_dir()
    except _storage_locations.UserStorageRefused:
        raise
    except _next_action.ActionableError as error:
        raise ManagedTempError(error.reason) from error


def _state_root_path() -> pathlib.Path:
    """旧形式の登録簿・参照・ロックと、前回の掃引時刻の記録を置く状態ディレクトリ配下の`managed-temp`を返す。"""
    return _state_paths.state_dir() / "managed-temp"


def temp_root_path() -> pathlib.Path:
    return pathlib.Path(os.path.abspath(_temp_root_path()))


def state_root_path() -> pathlib.Path:
    return pathlib.Path(os.path.abspath(_state_root_path()))


def _ensure_private_directory(path: pathlib.Path, label: str, *, create: bool = True) -> pathlib.Path:
    """POSIXでは同一ユーザー所有で0700、Windowsでは継承するACLのディレクトリとして準備する。リンクと他者所有は拒否する。"""
    try:
        if create:
            path.mkdir(mode=private_directory.MODE, parents=True, exist_ok=True)
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            if create:
                raise
            return path
        if not stat.S_ISDIR(metadata.st_mode):
            raise ManagedTempError(
                Check.OWNER.explain(f"{label}が通常ディレクトリではない: {path}"),
                next_action=ManagedTempError.PERMISSION_NEXT_ACTION,
            )
        if os.name == "posix":
            if metadata.st_uid != os.geteuid():
                raise ManagedTempError(
                    Check.OWNER.explain(f"{label}の所有者が実行中のOSアカウントではない: {path}"),
                    next_action=ManagedTempError.PERMISSION_NEXT_ACTION,
                )
            if stat.S_IMODE(metadata.st_mode) != 0o700:
                path.chmod(0o700)
    except OSError as error:
        raise ManagedTempError(f"{label}を準備できない: {path}: {error}") from error
    return path


def temp_root() -> pathlib.Path:
    return _ensure_private_directory(temp_root_path(), "一時ディレクトリのルート")


def state_root(*, create: bool = True) -> pathlib.Path:
    return _ensure_private_directory(state_root_path(), "外部状態ディレクトリ", create=create)


def prepare_sweep_directory(root: pathlib.Path) -> pathlib.Path:
    root.mkdir(mode=private_directory.MODE, parents=True, exist_ok=True)
    directory = root / ".sweep"
    directory.mkdir(mode=private_directory.MODE, exist_ok=True)
    return directory


def is_link(metadata: os.stat_result) -> bool:
    """シンボリックリンクとWindowsのreparse point（junctionなど）を真とする。"""
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def contained_target(path_arg: pathlib.Path | str) -> pathlib.Path:
    path = pathlib.Path(path_arg)
    if not path.is_absolute():
        raise ManagedTempError(Check.MISTAKE.explain(f"pathは絶対パスで指定する: {path}"))
    path = pathlib.Path(os.path.abspath(path))
    root = temp_root_path()
    if path == root or not path.is_relative_to(root):
        raise ManagedTempError(Check.OWNER.explain(f"一時rootの配下ではない: {path}（一時root: {root}）"))
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            break
        if is_link(metadata):
            raise ManagedTempError(Check.OWNER.explain(f"リンクを経由するため回収しない: {current}"))
    return path
