"""補助入口からの非対話実行は、復旧用の中継を起動せずに公式の実行体に渡すため、起動管理（`pytools/codex_launcher.py`）が
実行体を選ぶ処理は復旧用の依存（psutil・pydanticなど）を読み込まない。 pyfltr: allow-comment(判断の理由)
"""

import errno
import os
import stat
import sys
from collections.abc import Mapping
from pathlib import Path

lazy from agent_toolkit._common import mcp_environment

from pytools._internal import common


def codex_home() -> Path:
    """公式インストーラーと同じ実効CODEX_HOMEを返す。 pyfltr: allow-comment(判断の理由)"""
    value = os.environ.get("CODEX_HOME")
    return Path(value) if value else Path.home() / ".codex"


def shared_daemon_environment(environment: Mapping[str, str] | None = None) -> dict[str, str]:
    """デーモンは後から接続する全ての会話のツールへ自分の環境を引き継ぐため、起動した会話だけの値（委譲の印・所有者・会話
    ID）を共通層の`strip_conversation_context`と同じ名前で除く。
    `run_subprocess`の`env_overrides`は元の環境へ足すため、除いた値が戻らないよう`env`に渡す。
    pyfltr: allow-comment(判断の理由)
    """
    result = dict(os.environ if environment is None else environment)
    mcp_environment.strip_conversation_context(result)
    return result


def standalone_root() -> Path:
    return codex_home() / "packages" / "standalone"


def visible_bin_dir() -> Path:
    value = os.environ.get("CODEX_INSTALL_DIR")
    if value:
        return Path(value)
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / "Programs" / "OpenAI" / "Codex" / "bin"
    return Path.home() / ".local" / "bin"


def wrapper_launchers() -> set[Path]:
    root = common.find_dotfiles_root()
    return {root / "bin" / name for name in ("codex", "codex.cmd")} if root is not None else set()


def _standalone_candidates() -> tuple[Path, Path]:
    current = standalone_root() / "current"
    return current / "bin/codex", current / "codex"


def find_standalone_launcher() -> Path | None:
    if sys.platform == "win32":
        return _find_windows_standalone_launcher(standalone_root())
    return next((candidate for candidate in _standalone_candidates() if candidate.is_file()), None)


def _find_windows_standalone_launcher(root: Path) -> Path | None:
    current = root / "current"
    try:
        try:
            stored = current.readlink()
        except OSError as error:
            if error.errno != errno.EINVAL:
                raise
            stored = None
        if stored is None:
            if not stat.S_ISDIR(current.lstat().st_mode):
                return None
            current = current.resolve(strict=True)
            if common.windows_comparison_path(current.parent) != common.windows_comparison_path(root.resolve(strict=True)):
                return None
        else:
            current = stored if stored.is_absolute() else current.parent / stored
            current = current.resolve(strict=True)
            releases = (root / "releases").resolve(strict=True)
            selected_path = common.windows_comparison_path(current)
            releases_path = common.windows_comparison_path(releases)
            if not selected_path.is_relative_to(releases_path) or selected_path == releases_path:
                return None
    except OSError as error:
        if error.errno not in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
            raise
        return None
    except RuntimeError:
        return None
    for candidate in (current / "bin/codex.exe", current / "codex.exe"):
        try:
            executable = candidate.resolve(strict=True)
            if common.windows_comparison_path(executable).is_relative_to(
                common.windows_comparison_path(current)
            ) and stat.S_ISREG(executable.stat().st_mode):
                return executable
        except OSError as error:
            if error.errno not in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                raise
            continue
        except RuntimeError:
            continue
    return None


def _find_visible_windows_launcher() -> Path | None:
    visible = visible_bin_dir()
    try:
        stored = visible.readlink()
    except OSError as error:
        if error.errno not in {errno.ENOENT, errno.ENOTDIR, errno.EINVAL, errno.ELOOP}:
            raise
        return None
    try:
        target = stored if stored.is_absolute() else visible.parent / stored
        for root in target.parents:
            if root.name.lower() != "standalone" or root.parent.name.lower() != "packages":
                continue
            launcher = _find_windows_standalone_launcher(root)
            if launcher is not None:
                alias = root / "current" / "bin" if launcher.parent.name.lower() == "bin" else root / "current"
                if common.windows_comparison_path(target) == common.windows_comparison_path(
                    alias
                ) or common.windows_comparison_path(target.resolve(strict=True)) == common.windows_comparison_path(
                    launcher.parent
                ):
                    return launcher
            return None
    except OSError as error:
        if error.errno not in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
            raise
    except RuntimeError:
        return None
    return None


def find_runtime_launcher() -> Path | None:
    if sys.platform == "win32":
        return find_standalone_launcher() or _find_visible_windows_launcher()
    wrappers = wrapper_launchers()
    shims = common.mise_shim_directories()
    directories = [
        visible_bin_dir(),
        *(Path(entry) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry),
    ]

    def executable(candidate: Path) -> bool:
        return (
            candidate.is_file()
            and os.access(candidate, os.X_OK)
            and not any(candidate.samefile(wrapper) for wrapper in wrappers if wrapper.is_file())
        )

    for directory in dict.fromkeys(directories):
        if common.safe_resolve(directory) in shims:
            continue
        reference = directory / ".dotfiles-codex-native"
        for candidate in (reference, directory / "codex"):
            if candidate == reference and not reference.is_symlink():
                continue
            if executable(candidate):
                return candidate.absolute()
    for candidate in _standalone_candidates():
        if executable(candidate):
            return candidate.absolute()
    return None
