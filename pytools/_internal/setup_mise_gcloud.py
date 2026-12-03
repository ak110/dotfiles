import json
import os
import platform
import tempfile
from dataclasses import dataclass
from pathlib import Path

import platformdirs
from agent_toolkit._common import dotfiles_mode

from pytools._internal import log_format, setup_mise_common


@dataclass(frozen=True)
class InstallWithoutGcloud:
    enabled_tools: tuple[str, ...]
    prune_tools: tuple[str, ...]


def _lacks_symlink_privilege() -> bool:
    data = Path(os.environ.get("MISE_DATA_DIR") or platformdirs.user_data_dir("mise", appauthor=False))
    try:
        data.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=data) as temporary:
            root = Path(temporary)
            (root / "target").touch()
            try:
                (root / "link").symlink_to("target")
            except OSError as error:
                return getattr(error, "winerror", None) == 1314
    except OSError:
        return False
    return False


def skip_install(mise_bin: Path, *, cwd: Path | None) -> InstallWithoutGcloud | None:
    if (
        not setup_mise_common.is_windows()
        or dotfiles_mode.is_minimal()
        or platform.machine().lower() not in ("amd64", "x86_64")
    ):
        return None
    if not _lacks_symlink_privilege():
        return None
    result = setup_mise_common.run_mise(mise_bin, ["ls", "--json"], cwd=cwd)
    if result is None or result.returncode:
        return None
    try:
        tools = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(tools, dict) or any(
        not isinstance(versions, list) or any(not isinstance(version, dict) for version in versions)
        for versions in tools.values()
    ):
        return None
    active = [tool for tool, versions in tools.items() if any(v.get("source") is not None for v in versions)]
    if "gcloud" not in active:
        return None
    installed = [tool for tool, versions in tools.items() if any(v.get("installed") is True for v in versions)]
    status = "miseの導入済みの版を保持" if "gcloud" in installed else "miseでは未導入のまま"
    installed_version_help = (
        "通常の名前で見つからない場合は`mise ls --installed gcloud`で導入済みの版を調べ、"
        "`mise exec gcloud@導入済みの版 -- gcloud --version`で既存版を確認してください。"
        if "gcloud" in installed
        else ""
    )
    setup_mise_common.logger.warning(
        log_format.format_status(
            "mise",
            f"シンボリックリンク作成の特権がないためgcloudだけ導入・更新を見送り（{status}）。"
            f"{installed_version_help}"
            "私用端末では許可されている場合にGoogle公式のユーザー単位の導入を検討してください。"
            "組織管理端末では承認済みの導入経路を利用するか、管理者へ相談してください。",
        ),
    )
    return InstallWithoutGcloud(
        tuple(tool for tool in active if tool != "gcloud"),
        tuple(tool for tool in installed if tool != "gcloud"),
    )
