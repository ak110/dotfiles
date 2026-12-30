from collections.abc import Iterator, Sequence

CONFIG_OPTIONS = frozenset({"-c", "--config", "--enable", "--disable", "-p", "--profile"})
CWD_OPTIONS = frozenset({"-C", "--cd"})
HELP_OPTIONS = frozenset({"--help", "-h", "--version", "-V"})
VALUE_OPTIONS = (
    CONFIG_OPTIONS
    | CWD_OPTIONS
    | {
        "--remote",
        "--remote-auth-token-env",
        "--env",
        "-i",
        "--image",
        "-m",
        "--model",
        "--local-provider",
        "-s",
        "--sandbox",
        "-a",
        "--ask-for-approval",
        "--add-dir",
        "--color",
        "--web-search",
        "--approvals-reviewer",
        "--service-tier",
        "--reasoning-summary",
        "--verbosity",
        "--effort",
        "--listen",
        "--log-dir",
        "--forced-login-method",
        "--startup-client-info",
        "--cloud-skills-snapshot",
        "--code-mode-host",
        "--thread",
        "--message",
        "--thread-source",
        "--cyber-access-program",
        "--output-schema",
        "-o",
        "--output-last-message",
    }
)
NONINTERACTIVE_COMMANDS = frozenset({"exec", "e", "review"})
MANAGEMENT_COMMANDS = frozenset(
    {
        "a",
        "agents",
        "app-server",
        "apply",
        "archive",
        "cloud",
        "completion",
        "debug",
        "delete",
        "doctor",
        "exec-server",
        "features",
        "help",
        "login",
        "logout",
        "mcp",
        "migrate-nfs-db",
        "migrate-rollouts",
        "plugin",
        "queue",
        "remote-control",
        "sandbox",
        "unarchive",
        "update",
    }
)


def values_end(arguments: Sequence[str], index: int) -> int:
    end = index + 1
    return end + (arguments[index] in VALUE_OPTIONS and end < len(arguments) and arguments[end] != "--")


def groups(arguments: Sequence[str]) -> Iterator[Sequence[str]]:
    index = 0
    while index < len(arguments) and arguments[index] != "--":
        end = values_end(arguments, index)
        yield arguments[index:end]
        index = end


def option_value(group: Sequence[str]) -> tuple[str, str | None]:
    token = group[0]
    name, equal, value = token.partition("=")
    if len(name) > 2 and name[:2] in VALUE_OPTIONS:
        return name[:2], token[2:]
    if equal:
        return name, value
    return name, group[1] if len(group) == 2 else None


def options_and_positionals(arguments: Sequence[str]) -> tuple[dict[str, str | None], list[str]]:
    options: dict[str, str | None] = {}
    positionals: list[str] = []
    for group in groups(arguments):
        token = group[0]
        if not token.startswith("-"):
            positionals.append(token)
            continue
        name, value = option_value(group)
        options[name] = value
    return options, positionals
