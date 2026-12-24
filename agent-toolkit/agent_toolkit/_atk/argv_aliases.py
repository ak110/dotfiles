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


def resolve(argv: list[str]) -> list[str]:
    for guessed, actual in ALIASES.items():
        if tuple(argv[: len(guessed)]) == guessed:
            return [*actual, *argv[len(guessed) :]]
    for prefix in SCRIPT_PREFIXES:
        size = len(prefix)
        if tuple(argv[:size]) != prefix or len(argv) <= size or "-" not in argv[size].strip("-"):
            continue
        if argv[size] in _run_script.SCRIPT_PATHS:
            rest = argv[size + 1 :]
            return [_RUN_SCRIPT, argv[size], "--", *(rest[1:] if rest[:1] == ["--"] else rest)]
    return argv
