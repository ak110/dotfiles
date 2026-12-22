import re

lazy from agent_toolkit._common.runtime_inserted import report_lines

COMPLETION_KIND = "completion"
COMPLETION_ENDING = "以上で、このセッションの作業は全て終わった。"
CLAUDE_TOOL_NAME = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
UNKNOWN_DELIVERY_ACTION = "配置結果を確認できないため再送せず、必要な情報だけを通常の応答本文で伝える"
DELIVERED_NEXT_ACTION = (
    "表示済み。後の送達と最後の回答では、この本文を繰り返さず言い換えもしない。"
    "この後に決まった結果、変わった点、残る依頼を書き、この本文の結論が要る時は「先に送ったとおり」と指す"
    "（agent-toolkit:confirm-with-user/references/presentation.md「手段の選択」）"
)


def normalize_completion_message(message: str) -> str:
    endings = (COMPLETION_ENDING, COMPLETION_ENDING.removesuffix("。"))
    end = len(message)
    while end:
        if message[end - 1].isspace() or message[end - 1] == "…":
            end -= 1
        elif ending := next((suffix for suffix in endings if message.endswith(suffix, 0, end)), ""):
            end -= len(ending)
        else:
            break
    return f"{message[:end]}\n\n{COMPLETION_ENDING}" if end else COMPLETION_ENDING


def is_completion(message: object, kind: object) -> bool:
    return isinstance(message, str) and (
        kind == COMPLETION_KIND or message.lstrip().partition("\n")[0].strip() == "## 作業完了報告"
    )


def from_repl(tool_use_id: object) -> bool:
    return isinstance(tool_use_id, str) and tool_use_id.startswith("repl_")


_DECISION_REQUEST = re.compile(
    r"(?:(?:判断|決定|選択)して|決めて)(?:ほしい|ください)"
    r"|(?:か、|かを)[^。！？?]{1,120}ことを提案(?:する|します)"
    r"|(?:として[一-龥]{2,8}しますか|しましょうか)[？?]"
)
_QUOTED = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”|`[^`]*`")


def requests_decision(message: str) -> bool:
    for line in report_lines(message):
        if re.match(r"^\*\*Q[0-9]+\*\* - ", line):
            continue
        prose = _QUOTED.sub("", line)
        for sentence in re.split(r"[。！]", prose):
            if _DECISION_REQUEST.search(sentence) and not re.search(
                r"(?:なら|場合は|れば|たら)、|[？?](?:と|\s*いいえ)", sentence
            ):
                return True
    return False
