import logging
import ntpath
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

import platformdirs

from pytools._internal import common

logger = logging.getLogger(__name__)

MISE_TIMEOUT = 300


MISE_INSTALL_TIMEOUT = 600


LIGHTWEIGHT_TOOLS = ("chezmoi", "fzf", "gh", "glab", "glow", "jq", "ripgrep")

_MISE_FETCH_REMOTE_VERSIONS_TIMEOUT = "120s"

WINDOWS_SHIMS_ENTRY = r"%LOCALAPPDATA%\mise\shims"

_WINDOWS_PATHSEP = ";"


def is_windows() -> bool:
    return os.name == "nt"


def mise_env_overrides() -> dict[str, str]:
    overrides = {
        "MISE_YES": "1",
        "CI": "1",
        "MISE_FETCH_REMOTE_VERSIONS_TIMEOUT": _MISE_FETCH_REMOTE_VERSIONS_TIMEOUT,
    }
    if not is_windows():
        return overrides

    dotnet_root = os.environ.get("MISE_DOTNET_ROOT")
    if not dotnet_root:
        mise_data_dir = os.environ.get("MISE_DATA_DIR") or platformdirs.user_data_dir("mise", appauthor=False)
        dotnet_root = str(Path(mise_data_dir) / "dotnet-root")

    normalized_root = ntpath.normcase(ntpath.normpath(dotnet_root))
    path_entries = [entry for entry in os.environ.get("PATH", "").split(_WINDOWS_PATHSEP) if entry]
    retained_entries = [entry for entry in path_entries if ntpath.normcase(ntpath.normpath(entry)) != normalized_root]
    overrides["MISE_DOTNET_ROOT"] = dotnet_root
    overrides["PATH"] = _WINDOWS_PATHSEP.join([dotnet_root, *retained_entries])
    return overrides


class SettingError(Exception):
    pass


def run_mise(
    mise_bin: Path,
    args: list[str],
    *,
    timeout: float = MISE_TIMEOUT,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    result = common.run_subprocess(
        [str(mise_bin), *args],
        timeout=timeout,
        cwd=cwd,
        tag="mise",
        env_overrides=mise_env_overrides() | (extra_env or {}),
    )
    if result is None or result.returncode == 0:
        return result
    return subprocess.CompletedProcess(result.args, result.returncode, result.stdout, _mise_error_lines(result.stderr))


def _mise_error_lines(stderr: str) -> str:
    """miseは非TTYかつ`CI=1`でも進捗表示と`WARN`行を標準エラー出力へ書く。
    mise 2026.10.17をネットワーク遮断下で失敗させた観測では、`mise ERROR`行以降は`--quiet`を付けた場合の出力と一致
    し、ツールごとの失敗理由を含む。 pyfltr: allow-comment(外部制約)
    """
    lines = common.strip_ansi(stderr).splitlines()
    start = next((index for index, line in enumerate(lines) if line.startswith("mise ERROR")), 0)
    return "\n".join(lines[start:]).strip()


def is_installed(entry: Mapping[str, object]) -> bool:
    """miseは、導入先のディレクトリがあれば、展開に失敗して中が空でも`installed`を真にする。
    pyfltr: allow-comment(外部制約)
    """
    if entry.get("installed") is False:
        return False
    path = entry.get("install_path")
    if not isinstance(path, str) or not path:
        return True
    try:
        return any(Path(path).iterdir())
    except OSError:
        return False


def with_mise_output(message: str, result: subprocess.CompletedProcess[str] | None) -> str:
    return f"{message}\n{common.format_cli_error(result)}"
