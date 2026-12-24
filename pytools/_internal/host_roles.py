import logging
import socket
import sys
import tomllib
from pathlib import Path

from pytools._internal import common, log_format

logger = logging.getLogger(__name__)

LINUX_SERVER = "linux_server"
MEDIA_REMOTE = "media_remote"
DESKTOP_COMMANDER_MCP = "desktop_commander_mcp"

_DATA_RELATIVE = Path(".chezmoi-source") / ".chezmoidata.toml"


def normalize_hostname(hostname: str) -> str:
    return hostname.lower().split(".")[0]


def has_role(role: str, *, hostname: str | None = None) -> bool:
    names = _role_hostnames(role)
    return normalize_hostname(socket.gethostname() if hostname is None else hostname) in names


def is_linux_server(*, hostname: str | None = None, platform: str | None = None) -> bool:
    return (sys.platform if platform is None else platform) == "linux" and has_role(LINUX_SERVER, hostname=hostname)


def _role_hostnames(role: str) -> frozenset[str]:
    root = common.find_dotfiles_root()
    if root is None:
        return frozenset()
    path = root / _DATA_RELATIVE
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        logger.warning(
            log_format.format_status(
                "host roles",
                f"{path} を読めないため役割なしとして扱う: {error}。"
                "役割に応じた設定が必要なら、このファイルの読み取り権限とTOMLの書式を修正して`update-dotfiles`を再実行する",
            ),
        )
        return frozenset()
    roles = data.get("host_roles")
    names = roles.get(role) if isinstance(roles, dict) else None
    if not isinstance(names, list):
        return frozenset()
    return frozenset(normalize_hostname(name) for name in names if isinstance(name, str))
