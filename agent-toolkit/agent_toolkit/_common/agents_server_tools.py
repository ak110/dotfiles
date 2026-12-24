"""agents_serverのMCPツール名の判定に使う値をまとめる。

Claude Codeはplugin経由で配布したMCPサーバーのツール名を`mcp__plugin_<plugin-name>_<server-key>__`で、
Codexは`mcp__<server-key>__`で修飾する。この修飾と、子sessionを生成する起動ツールの操作名を判定する箇所は、
session状態側の孫session追跡、PreToolUse・PostToolUseの各フック、
review-sessionの`atk run-script session-review-evidence`に分かれるため、
受理する値の集合を本モジュールへ集約し、判定箇所が同じ値を参照する。

判定箇所が値を個別に保持すると、新しい修飾形式や起動ツールへ追随した箇所と追随しない箇所が混在する。
追随しない箇所では実行環境が配送したツール名が未知の名前として扱われ、そうした箇所の判定が
その呼び出しに対して働かない（孫sessionが追跡対象へ入らない、親sessionが自動再開しない、
振り返りの証拠抽出が委譲先を収集しないなど）。起動ツールの集合と`agents_server`の登録ツールの一致は
`_agents_server/mcp_tools_test.py`が確かめる。
引数の名前は`canonical_arguments`でそろえてから読み、起動の種類に応じた判定は`start_mode`の返り値を使う。
pyfltr: allow-comment
"""

import json
from collections.abc import Mapping
from typing import Any, Literal

from agent_toolkit._common import session_layout

MCP_NAMESPACES: tuple[str, ...] = (
    "mcp__plugin_agent-toolkit_agents_server__",
    "mcp__agents_server__",
)
"""ホストがagents_serverのMCPツール名へ付ける修飾接頭辞。"""

_SEND_TO_USER_TOOLS = {prefix + "send_to_user" for prefix in MCP_NAMESPACES} | {
    "mcp__plugin_agent-toolkit_agent-toolkit__send_to_user",
    "mcp__agent-toolkit__send_to_user",
}


def is_send_to_user_tool(name: object) -> bool:
    return isinstance(name, str) and name in _SEND_TO_USER_TOOLS


START_OPERATIONS: frozenset[str] = frozenset(("start",))
"""子sessionを生成するagents_serverの公開起動ツールの操作名（修飾接頭辞を除いた名前）。"""

type StartMode = Literal["task", "delegate", "explore", "write", "shell"]

START_MODES: tuple[StartMode, ...] = ("task", "delegate", "explore", "write", "shell")

START_MODE_MODEL_TYPES: Mapping[str, str] = {"explore": "chores_fast", "write": "write", "shell": "chores_fast"}
"""軽い起動で工程を省いた時に使う工程。taskは役割文書から決める。  pyfltr: allow-comment"""


LEGACY_START_MODES: Mapping[str, StartMode] = {
    "start_custom": "delegate",
    "start_explore": "explore",
    "start_write": "write",
    "start_shell": "shell",
}
"""`start`へ統合する前の起動ツール名と、統合後の`mode`の対応。

公開ツールとしては登録しない。
統合前に保存されたセッション記録を読む処理（review-sessionの`atk run-script session-review-evidence`など）が、
旧名の起動も委譲として認識するために使う。
"""

RECORDED_START_OPERATIONS: frozenset[str] = START_OPERATIONS | frozenset(LEGACY_START_MODES)
"""セッション記録に現れ得る起動ツールの操作名。統合前の旧名を含む。"""

ASYNC_START_RESULT_OPERATIONS = frozenset({"start_submit", "start_status"})
"""初回受付ではなく、起動済みの応答だけが子の終了観測を必要とする操作。 pyfltr: allow-comment"""


def async_started_child_id(result: Mapping[str, object]) -> str | None:
    child = result.get("session_id")
    if result.get("request_status") == "started" and isinstance(child, str) and session_layout.valid_session_id(child):
        return child
    return None


LIGHT_ROLES: frozenset[str] = frozenset({"explore", "write", "shell"})
"""役割文書を持たず、`role`へ名前だけを渡して軽く起動する役割。  pyfltr: allow-comment"""

DELEGATE_STEP = "execute"
"""自由な本文の委譲で、工程を省いた時に使う工程。  pyfltr: allow-comment"""


def text_value(value: object) -> str:
    """名前付き入力の値を文字列にそろえる。文字列はそのまま、ほかはJSONの文字列にする。  pyfltr: allow-comment"""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def text_value_or_none(value: object) -> str | None:
    return None if value is None else text_value(value)


def canonical_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """`start`・`send_message`の引数を、公開する名前でも以前の名前でも、処理と記録が使う1組の名前へそろえる。

    値のない引数は省いたものとして除く。同じ意味の引数が両方あれば、公開する名前の方を使う。
    以前の版の担当と保存済みの記録は以前の名前を使うため、読む側もこの関数を通す。  pyfltr: allow-comment
    """
    given = {name: value for name, value in arguments.items() if value is not None}
    role = given.pop("role", None)
    if role == "delegate" or role in LIGHT_ROLES:
        given["mode"] = role
    elif role and role != "task":
        given["subagent_md_path"] = role
    if step := given.pop("step", None):
        given["model_type"] = step
    named = [given.pop(name, None) for name in ("extra_params", "params")]
    if any(isinstance(params, Mapping) for params in named):
        given["extra_params"] = {
            name: text_value(value)
            for params in named
            if isinstance(params, Mapping)
            for name, value in params.items()
            if value is not None
        }
    return given


def _start_mode(given: Mapping[str, Any]) -> StartMode | None:
    if given.get("subagent_md_path"):
        return "task"
    mode = given.get("mode")
    if mode not in {None, "task"}:
        return mode if mode in START_MODES else None
    if given.get("prompt") is not None:
        return "delegate"
    return "shell" if given.get("command") is not None else "task"


def start_mode(operation: str, arguments: Mapping[str, Any] | None) -> StartMode | None:
    if operation in START_OPERATIONS:
        return _start_mode(canonical_arguments(arguments) if isinstance(arguments, Mapping) else {})
    return LEGACY_START_MODES.get(operation)
