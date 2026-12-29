import re

lazy from agent_toolkit._atk import run_script as _run_script

_RUN_SCRIPT = "run-script"

ALIASES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("wi", "search"): ("wi", "grep"),
    ("wi", "get"): ("wi", "show"),
    ("wi", "read"): ("wi", "show"),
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


_WI_FILENAME = re.compile(r"\d{8}-\d{6}-\d{3}(?:\.md)?")
_CONFIG_KEY = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)+")


def _resolve_wi_list(arguments: list[str]) -> list[str] | None:
    for index, argument in enumerate(arguments):
        name, separator, value = argument.partition("=")
        if name == "--grep" and (separator or index + 1 < len(arguments)):
            pattern, rest = (value, index + 1) if separator else (arguments[index + 1], index + 2)
            return ["wi", "grep", f"--regexp={pattern}", *arguments[:index], *arguments[rest:]]
    if any(
        _WI_FILENAME.fullmatch(argument) and (index == 0 or arguments[index - 1] != "--staleness-for")
        for index, argument in enumerate(arguments)
    ):
        return ["wi", "show", *arguments]
    return None


def _resolve_config(arguments: list[str]) -> list[str] | None:
    keys = arguments[1:] if arguments[:1] == ["show"] else arguments
    if keys and (keys[0] == "repositories" or _CONFIG_KEY.fullmatch(keys[0])):
        return ["config", "get", *keys]
    return None


def resolve(argv: list[str]) -> list[str]:
    command = _resolve_command(argv)
    if command[:2] != ["wi", "grep"]:
        return command
    result = command[:2]
    arguments = iter(command[2:])
    for argument in arguments:
        if argument == "--":
            result.extend([argument, *arguments])
            break
        short = re.fullmatch(r"-[niEFcl]*e", argument)
        if (short or argument == "--regexp") and (pattern := next(arguments, None)) is not None:
            if short and argument != "-e":
                result.append(argument[:-1])
            result.append(f"--regexp={pattern}")
        else:
            result.append(argument)
    return result


def _resolve_command(argv: list[str]) -> list[str]:
    if argv[:2] == ["agents", "status"]:
        command = "show" if len(argv) > 2 and not argv[2].startswith("-") else "list"
        return ["agents", command, *argv[2:]]
    if argv[:2] == ["agents", "result"]:
        return ["agents", "logs", "--responses", *argv[2:]]
    if argv[:2] == ["wi", "list"] and (resolved := _resolve_wi_list(argv[2:])) is not None:
        return resolved
    if argv[:1] == ["config"] and (resolved := _resolve_config(argv[1:])) is not None:
        return resolved
    if argv[:2] == ["wi", "attach"] and "--replace" in argv:
        return ["wi", "attach", "--replace", *(argument for argument in argv[2:] if argument != "--replace")]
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
