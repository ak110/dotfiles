"""対話Claude CodeのCode Modeを共有設定`claude_code_mode`の値へそろえる。

Claude Codeはユーザー設定（`~/.claude/settings.json`）の`env`をプロセスの環境変数より優先する（2026年12月1日、2.1.333で観測）。
このため起動ごとの切り替えは、ユーザー設定より優先される`--settings`の`env`で渡す（`settings_env`）。
起動ごとの層を持たない素の`claude`のために、設定の変更時と起動時のhookでユーザー設定の同じ1キーを書き換える
（`sync_user_settings`）。pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from agent_toolkit._atk import config_resolution
from agent_toolkit._common import atomic_file, host_homes

if TYPE_CHECKING:
    from agent_toolkit._common.claude_connection import ConnectionKind

ENV = "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"
SETTING = "claude_code_mode"
_VALUE_PATTERN = re.compile(rf'("{ENV}"\s*:\s*)"(?:[^"\\]|\\.)*"')


def enabled() -> bool:
    try:
        return config_resolution.resolve_mutable_setting(SETTING) != "false"
    except OSError, ValueError:
        return True


def settings_env(*, connection_kind: ConnectionKind | None = None) -> dict[str, str]:
    return {ENV: "1" if connection_kind != "payg" and enabled() else "0"}


def sync_user_settings(environ: Mapping[str, str] | None = None) -> tuple[pathlib.Path, str] | None:
    """ユーザー設定の`env`に同じキーがあり、値が設定と一致しないときだけ、その1キーを書き換える。

    キーがない設定には足さない（`update-dotfiles`が配る設定と同じ規則で、配っていない環境の設定を変えない）。
    他の内容と書式を保つため、該当する値の文字列だけを置き換える。
    書き換えた場合はファイルと新しい値を返し、変更がない場合と読めない場合は`None`を返す。pyfltr: allow-comment
    """
    path = host_homes.claude_config_dir(environ) / "settings.json"
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except OSError, ValueError:
        return None
    env = data.get("env") if isinstance(data, dict) else None
    if not isinstance(env, dict) or ENV not in env:
        return None
    value = "1" if enabled() else "0"
    if env[ENV] == value:
        return None
    expected = {**data, "env": {**env, ENV: value}}
    updated, count = _VALUE_PATTERN.subn(lambda match: f'{match.group(1)}"{value}"', text)
    try:
        if count != 1 or json.loads(updated) != expected:
            # pyfltr: allow-comment -- 同じキー名が別の場所にもあり、文字列の置換で1キーだけを変えられないときは全体を書き直す。
            updated = json.dumps(expected, ensure_ascii=False, indent=2) + "\n"
        atomic_file.atomic_write(path, updated)
    except OSError:
        return None
    return path, value
