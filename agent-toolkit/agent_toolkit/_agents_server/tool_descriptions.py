from __future__ import annotations

import logging

from agent_toolkit._common.message_format import auto_message

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


_NORMATIVE_SOURCE = "agents-server"


KIND_MCP_INSTRUCTIONS = "mcp-instructions"


KIND_MCP_TOOL = "mcp-tool"


_KIND_MCP_PARAMETER = "mcp-parameter"


def schema_text(body: str, *, kind: str) -> str:
    return auto_message(body, source=_NORMATIVE_SOURCE, kind=kind)


def parameter_description(body: str) -> str:
    return schema_text(body, kind=_KIND_MCP_PARAMETER)


def shell_prompt(command: str, summary_policy: str) -> str:
    return f"次のコマンドを実行し、結果を報告せよ。\n\n実行するコマンド:\n{command}\n\n要約方針:\n{summary_policy}"


SEND_MESSAGE_DESCRIPTION = """実行中の担当へ追加の指示を送るか、終了済みの担当に同じ会話で次のturnを始めさせる。

本文は`prompt`、役割が決めた定型の指示（`再レビューせよ`・`再判定せよ`など）は`instruction`と`params`で渡す。
指示と入力の名前は`atk run-script delegation-prompt -- --kind inputs <役割名>`で確かめる。

完了した担当へ別の仕事を頼む時も、`new_assignment`を付けなければ同じ会話を続ける。
待つのは届くまでで（最長270秒）、担当の応答は待たない。結果の受け取り方は、このサーバーの説明に従う。

応答の`delivery`:
- `steered`: 実行中のturnへ届いた。既読は示さず、長いコマンドの実行中はturnの区切りまで届かない。
  読まれる前にturnが終わるか止まった時は、同じ会話へ1回だけ渡し直す。
  渡せないまま終わった時だけ、未配送の通知が届く。
- `queued`: 預かった。今のturnの終了の後、預かった順に1つの次のturnとして渡す。
- `reply_started`: 新しいturnを始めた。
- `reply_handoff_required`・`reply_failed`・`reply_ambiguous`: 応答の`next_action`に従う。
応答の`label`で、意図した担当へ届いたかを確かめる。
届いたか分からない時（`reply_ambiguous`や応答の喪失）は、届いていないと確かめるまで送り直さず、
応答の`delivery_id`で`show`を照会する（`agent-toolkit:delegate/references/wait.md`「追送の配送が未確定の場合」）。
前のturnの未回収の結果は、追送の後も同じ方法で受け取れる。
IDが`a2-`で始まらない担当（更新の前の版が起動した担当）だけは、受け取った前の結果を応答の`previous_result`で返し、再取得できない。
"""


WRITE_USE_POLICY = (
    "`write`は規範・開発文書・AWI・UWIなどの日本語の起草・改稿に使い、対象外はユーザー指定時だけ使う。"
    "対象は agent-toolkit:delegate/SKILL.md「日本語の起草と書き直し」。"
)


HANDOFF_MODEL_INPUTS = (
    "前任の役割設定内の候補列と記録済みのユーザー指定は、変更しない限り引き継ぐ。"
    "工程が不明な自由本文の直接指定から続ける場合などは、工程名か設定内の候補を`step`へ書く。"
    "新たなユーザー指定には`model_override=user_instruction`を添える。" + WRITE_USE_POLICY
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


START_EXAMPLE = '`{"prompt": "<依頼本文>", "role": "explore"}`'
"""入力の誤りを断る文に載せる、最も短い呼び出し。  pyfltr: allow-comment"""


# Claude Codeは初期送信のツール説明とserver instructionsを、設定を変えない状態で各4,096文字に切り詰める
# （ツール検索で後から読む説明は16,384文字）。初期送信の上限内に収め、観測と結果受領の手順を先頭に置く。
START_DESCRIPTION = "\n".join(
    (
        '担当交代は`{"handoff_from": "<終了した前任session_id>"}`を渡す。'
        "前任の役割・作業場・起動時の依頼を引き継ぎ、会話と記録から進捗を復元する。" + HANDOFF_MODEL_INPUTS,
        "新規起動は、Agentツールと同様に依頼を`prompt`へ書く。"
        "定型作業は`role`に役割名を渡し、軽い仕事は`role`に`explore`（調査）・`write`（起草）・`shell`（コマンド）を渡す。",
        "省いた値は、作業ディレクトリは呼出元、工程は役割の設定から決め、決めた値を応答の`defaults`に示す。",
        "返った`session_id`の終了と結果本文の受け取り方は、このサーバーの説明に従う。",
        "Claude Codeでは`start`を他のツール呼び出しと同じ応答に並べず、単独の応答で出す。"
        "hookがstartの入力を書き換えるため、同じ応答の他の呼び出しの判定が取り消される。"
        "起動した担当を待つか中断する操作は、startの応答を受け取った後の別の応答で出す。",
        "",
        "例:",
        '- 通常の委譲: `{"prompt": "<依頼本文>", "step": "chores"}`',
        '- 役割: `{"role": "<役割名>", "params": {...}, "prompt": "<補足>"}`',
        '- レーン: `{"role": "<役割名>", "params": {...}, "lane": "lane-03"}`',
        '- explore: `{"role": "explore", "prompt": "<質問と範囲>"}`',
        '- write: `{"role": "write", "prompt": "<起草の依頼>"}`',
        '- shell: `{"role": "shell", "prompt": "make test"}`',
        "",
        "応答は`session_id`・`status`・担当名の`label`。"
        "起動できない候補は除外して次を試し、切り替えた時は除外理由と採用した`engine`・`model`・`effort`を加える。"
        "起動後の失敗と警告は応答や終了時の結果の`next_action`に従う。",
    )
)
