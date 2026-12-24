"""名前だけを推測で書いた呼び出しを、同じ働きの操作へ読み替える。

読み替えるのは、登録済みの補助スクリプトの名前と、読み取るだけの操作か、MCPと綴りだけが違う操作に限る。
状態を変える操作へ、意味の違う名前を割り当てない。  pyfltr: allow-comment
"""

lazy from agent_toolkit._atk import run_script as _run_script

_RUN_SCRIPT = "run-script"

ALIASES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("wi", "search"): ("wi", "grep"),
    ("wi", "get"): ("wi", "show"),
    ("wi", "attachment"): ("wi", "attachments"),
    ("usage",): ("config", "usage"),
    ("agents", "usage"): ("config", "usage"),
    ("agents", "quota"): ("config", "usage"),
    ("agents", "send_message"): ("agents", "send-message"),
    ("agents", "start_submit"): ("agents", "start-submit"),
    ("agents", "start_status"): ("agents", "start-status"),
    ("agents", "transfer_ownership"): ("agents", "transfer-ownership"),
}

SCRIPT_PREFIXES: tuple[tuple[str, ...], ...] = (
    (_RUN_SCRIPT,),
    (),
    ("wi",),
    ("wi", "process-loop"),
    ("agents",),
    ("lane",),
)
"""補助スクリプトの名前を、サブコマンドのように続けて書いた時に受け付ける前置き。  pyfltr: allow-comment"""


def resolve(argv: list[str]) -> list[str]:
    for guessed, actual in ALIASES.items():
        if tuple(argv[: len(guessed)]) == guessed:
            return [*actual, *argv[len(guessed) :]]
    for prefix in SCRIPT_PREFIXES:
        size = len(prefix)
        # 補助スクリプトの名前は全て語を`-`でつなぐため、ほかの呼び出しでは登録を読まない。  # pyfltr: allow-comment
        if tuple(argv[:size]) != prefix or len(argv) <= size or "-" not in argv[size].strip("-"):
            continue
        if argv[size] in _run_script.SCRIPT_PATHS:
            rest = argv[size + 1 :]
            return [_RUN_SCRIPT, argv[size], "--", *(rest[1:] if rest[:1] == ["--"] else rest)]
    return argv
