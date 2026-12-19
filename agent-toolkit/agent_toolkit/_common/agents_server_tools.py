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
起動の種類は`start`の`mode`で選ぶため、種類に応じた判定は`start_mode`の返り値を使う。
"""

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
"""省略時に使う工程。taskは役割文書から、delegateは必須の指定から決める。"""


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


def default_start_mode(
    *, subagent_md_path: str | None, prompt: str | None, whole_contract_path: str | None
) -> Literal["task", "delegate"]:
    if subagent_md_path is None and prompt is not None and whole_contract_path is not None:
        return "delegate"
    return "task"


def start_mode(operation: str, arguments: Mapping[str, Any] | None) -> StartMode | None:
    if operation in START_OPERATIONS:
        mode = arguments.get("mode") if isinstance(arguments, Mapping) else None
        if mode is None:
            data = arguments if isinstance(arguments, Mapping) else {}
            return default_start_mode(
                subagent_md_path=data.get("subagent_md_path"),
                prompt=data.get("prompt"),
                whole_contract_path=data.get("whole_contract_path"),
            )
        return mode if mode in START_MODES else None
    return LEGACY_START_MODES.get(operation)
