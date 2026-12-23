import json
import os
import platform
import shutil
from dataclasses import dataclass
from pathlib import Path

import platformdirs
from agent_toolkit._common import dotfiles_mode, private_directory

from pytools._internal import common, log_format, setup_cli_common, setup_mise_common


@dataclass(frozen=True)
class InstallWithoutGcloud:
    enabled_tools: tuple[str, ...]
    prune_tools: tuple[str, ...]


def _lacks_symlink_privilege() -> bool:
    data = Path(os.environ.get("MISE_DATA_DIR") or platformdirs.user_data_dir("mise", appauthor=False))
    try:
        data.mkdir(parents=True, exist_ok=True)
        with private_directory.temporary(data, ".gcloud-link-") as root:
            (root / "target").touch()
            try:
                (root / "link").symlink_to("target")
            except OSError as error:
                return getattr(error, "winerror", None) == 1314
    except OSError:
        return False
    return False


def _usable_outside_mise() -> bool:
    data = Path(os.environ.get("MISE_DATA_DIR") or platformdirs.user_data_dir("mise", appauthor=False)).resolve()
    shims = common.mise_shim_directories()
    directories = [
        directory
        for directory in os.environ.get("PATH", "").split(os.pathsep)
        if directory and (resolved := common.safe_resolve(Path(directory))) not in shims and not resolved.is_relative_to(data)
    ]
    gcloud = shutil.which("gcloud", path=os.pathsep.join(directories))
    return gcloud is not None and setup_cli_common.is_usable(Path(gcloud), tag="gcloud")


def _describe(versions: list[dict[str, object]]) -> tuple[str, str]:
    """miseのgcloudの実際の状態と、取れる操作を返す。  pyfltr: allow-comment"""
    installed = [version for version in versions if version.get("installed") is True]
    usable = [str(version.get("version")) for version in installed if setup_mise_common.is_installed(version)]
    if usable:
        return (
            f"miseで導入済みの{usable[-1]}を保持",
            f"通常の名前で見つからない場合は`mise exec gcloud@{usable[-1]} -- gcloud --version`で確認してください。",
        )
    broken = "、".join(str(version.get("version")) for version in installed)
    status = f"導入先が空の{broken}だけがあり、miseのgcloudは使えない" if broken else "miseでは未導入のまま"
    return (
        status,
        "Windowsの開発者モードなどでシンボリックリンクを作れるようにすると、その後の`update-dotfiles`がgcloudを導入します。",
    )


def _announce(versions: list[dict[str, object]]) -> None:
    if _usable_outside_mise():
        setup_mise_common.logger.info(
            log_format.format_status("mise", "mise外のgcloudを使えるため、gcloudの導入・更新を見送り。対応不要")
        )
    else:
        status, operation = _describe(versions)
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                f"シンボリックリンク作成の特権がないためgcloudだけ導入・更新を見送り（{status}）。{operation}"
                "私用端末では許可されている場合にGoogle公式のユーザー単位の導入も検討してください。"
                "組織管理端末では承認済みの導入経路を利用するか、管理者へ相談してください。",
            ),
        )


def skip_install(mise_bin: Path, *, cwd: Path | None, announce: bool = True) -> InstallWithoutGcloud | None:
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
    if announce:
        _announce(tools["gcloud"])
    return InstallWithoutGcloud(
        tuple(tool for tool in active if tool != "gcloud"),
        tuple(tool for tool in installed if tool != "gcloud"),
    )
