from __future__ import annotations

import pathlib
import re
from collections.abc import Iterable

from agent_toolkit._common import storage_locations

HOME_ENVIRONMENT_NAMES = ("HOME", "USERPROFILE")
CONFIG_DIRECTORY_ENVIRONMENT_NAMES = (
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "ALLUSERSPROFILE",
    "WIN_PD_OVERRIDE_APPDATA",
    "WIN_PD_OVERRIDE_LOCAL_APPDATA",
    "WIN_PD_OVERRIDE_COMMON_APPDATA",
    "AGENT_TOOLKIT_RUNTIME_DATA",
)

DEVELOPMENT_SESSION_ENVIRONMENT_PREFIXES = (
    "AGENT_TOOLKIT_",
    "CLAUDE",
    "CODEX_",
    "ANTIGRAVITY_",
    "HERDR_",
    "UPDATE_DOTFILES_",
    "DOTFILES_",
)
"""名前を列挙すると、新しい変数が出るたびに追記が漏れて試験の結果が実行環境で変わったため、接頭辞で除く。
pyfltr: allow-comment(判断の理由)
"""

DEVELOPMENT_SESSION_ENVIRONMENT_NAMES = ("AI_AGENT", "CURSOR_AGENT")

INHERITED_ENVIRONMENT_NAMES = frozenset(
    {
        "AGENT_TOOLKIT_NETWORK_ISOLATED",
        "AGENT_TOOLKIT_RUNTIME_DATA",
        "AGENT_TOOLKIT_PERF_BASE",
        "AGENT_TOOLKIT_WORK_RECORD",
    }
)

_CREDENTIAL_NAME = re.compile(r"(?:TOKEN|API_?KEY|SECRET|PASSWORD|CREDENTIALS?)$")

_INTERLEAVINGS_NAME = re.compile(r"AGENT_TOOLKIT_[A-Z_]+_INTERLEAVINGS(?:_MUTANT)?")
"""各総当たり試験は既定でスキップし、スキルの手順がこの変数を付けて起動するため、除くと試験が実行されなくなる。
pyfltr: allow-comment(判断の理由)
"""


def is_development_session_name(name: str) -> bool:
    if name in INHERITED_ENVIRONMENT_NAMES or _CREDENTIAL_NAME.search(name) or _INTERLEAVINGS_NAME.fullmatch(name):
        return False
    return name in DEVELOPMENT_SESSION_ENVIRONMENT_NAMES or name.startswith(DEVELOPMENT_SESSION_ENVIRONMENT_PREFIXES)


def development_session_names(names: Iterable[str]) -> list[str]:
    return [name for name in names if is_development_session_name(name)]


def directory_variables(root: pathlib.Path) -> dict[str, str]:
    home = root / "home"
    variables = {name: str(home) for name in HOME_ENVIRONMENT_NAMES}
    variables.update({name: str(home / name.lower()) for name in CONFIG_DIRECTORY_ENVIRONMENT_NAMES})
    variables[storage_locations.PRIVATE_NOTES_ENV] = str(root / "private-notes")
    return variables
