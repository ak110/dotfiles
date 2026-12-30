from __future__ import annotations

from agent_toolkit._common.message_format import auto_message

_NORMATIVE_SOURCE = "agents-server"


KIND_MCP_INSTRUCTIONS = "mcp-instructions"


KIND_MCP_TOOL = "mcp-tool"


def schema_text(body: str, *, kind: str) -> str:
    return auto_message(body, source=_NORMATIVE_SOURCE, kind=kind)


def shell_prompt(command: str, summary_policy: str) -> str:
    return f"次のコマンドを実行し、結果を報告せよ。\n\n実行するコマンド:\n{command}\n\n要約方針:\n{summary_policy}"


WRITE_USE_POLICY = (
    "`write`は規範・開発文書・AWI・UWIなどの日本語の起草・改稿に使い、対象外はユーザー指定時だけ使う。"
    "対象は agent-toolkit:delegate/SKILL.md「日本語の起草と書き直し」。"
)


HANDOFF_MODEL_INPUTS = (
    "前任の役割設定内の候補列と記録済みのユーザー指定は、変更しない限り引き継ぐ。"
    "工程が不明な自由本文の直接指定から続ける場合などは、工程名か設定内の候補を`--step`へ書く。"
    "新たなユーザー指定には`--model-override=user_instruction`を添える。" + WRITE_USE_POLICY
)


START_MODE_INPUTS: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {
    "task": (("subagent_md_path",), frozenset({"subagent_md_path", "extra_params", "whole_contract_path"})),
    "delegate": (("prompt",), frozenset({"prompt", "whole_contract_path"})),
    "explore": (("prompt",), frozenset({"prompt"})),
    "write": (("prompt",), frozenset({"prompt"})),
    "shell": (("command",), frozenset({"command", "summary_policy"})),
}


START_RESULT_CONTRACT_EXEMPTIONS = {"shell": "コマンドの終了コードと保存出力で検収する"}
FREEFORM_RESULT_CONTRACT_KINDS = START_MODE_INPUTS.keys() - START_RESULT_CONTRACT_EXEMPTIONS.keys() - {"task"}


START_EXAMPLE = "`atk agents start --role explore '<依頼本文>'`"
