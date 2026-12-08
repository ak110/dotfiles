"""試験の隔離と手動検証の隔離環境が共有する定義。  pyfltr: allow-comment

使う側は`agent_toolkit._testing.isolation`と`scripts/atk_sandbox.py`である。

2つの隔離が同じ変数の集合を同じ配置へ向けるよう、ホームと設定ディレクトリの変数、開発セッションから
持ち込ませない変数の判定をここに置く。pytestに依存せず、標準ライブラリだけで読める。
"""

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
"""開発セッションから試験へ持ち込ませない変数の接頭辞。  pyfltr: allow-comment

名前を列挙すると、新しい変数が出るたびに追記が漏れて試験の結果が実行環境で変わったため、接頭辞で除く。
"""

DEVELOPMENT_SESSION_ENVIRONMENT_NAMES = ("AI_AGENT", "CURSOR_AGENT")

INHERITED_ENVIRONMENT_NAMES = frozenset(
    {
        "AGENT_TOOLKIT_TEST_GIT",
        "AGENT_TOOLKIT_RUNTIME_DATA",
        "DOTFILES_IMPACT_LAUNCHES",
        # CIが性能回帰の試験へ渡す比較の基点と、測った仕事量の記録先。  # pyfltr: allow-comment
        "AGENT_TOOLKIT_PERF_BASE",
        "AGENT_TOOLKIT_WORK_RECORD",
    }
)

_CREDENTIAL_NAME = re.compile(r"(?:TOKEN|API_?KEY|SECRET|PASSWORD|CREDENTIALS?)$")
"""接頭辞に当たっても通す認証情報の名前。  pyfltr: allow-comment

試験の結果を変える標識ではなく、実ホストを使う試験が引き継ぐ。
"""

_INTERLEAVINGS_NAME = re.compile(r"AGENT_TOOLKIT_[A-Z_]+_INTERLEAVINGS(?:_MUTANT)?")
"""網羅検査を明示して起動する変数。  pyfltr: allow-comment

各網羅検査は既定でskipし、スキルの手順がこの変数を付けて起動するため、除くと検査が実行されなくなる。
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
