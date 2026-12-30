import json
import pathlib
from collections.abc import Callable, Iterator

from agent_toolkit._common import connection_limit, startup_features
lazy from agent_toolkit._atk import claude_code_mode
lazy from agent_toolkit._common import claude_connection, codex_models

from pytools._internal import codex_arguments

type TerminalChecker = Callable[[int], bool]

_CLAUDE_HIDDEN_VALUE_OPTIONS = frozenset({"--append-system-prompt-file", "--system-prompt-file"})
_CLAUDE_VALUE_OPTIONS = frozenset(
    {
        "--agent",
        "--agents",
        "--append-system-prompt",
        "--autocompact",
        "--debug-file",
        "--effort",
        "--environment",
        "--fallback-model",
        "--input-format",
        "--json-schema",
        "--max-budget-usd",
        "--model",
        "-n",
        "--name",
        "--output-format",
        "--permission-mode",
        "--permission-prompts",
        "--plugin-dir",
        "--plugin-url",
        "--remote-control-session-name-prefix",
        "--session-id",
        "--setting-sources",
        "--settings",
        "--system-prompt",
        "--system-prompt-snapshot",
    }
)
_CLAUDE_OPTIONAL_VALUE_OPTIONS = frozenset(
    {
        "--cloud",
        "-d",
        "--debug",
        "--from-pr",
        "--prompt-suggestions",
        "--remote-control",
        "-r",
        "--resume",
        "--teleport",
        "-w",
        "--worktree",
    }
)
_CLAUDE_VARIADIC_OPTIONS = frozenset(
    {
        "--add-dir",
        "--allowedTools",
        "--allowed-tools",
        "--betas",
        "--disallowedTools",
        "--disallowed-tools",
        "--file",
        "--mcp-config",
        "--tools",
    }
)
_CLAUDE_MANAGEMENT_COMMANDS = {
    "agents",
    "attach",
    "auth",
    "auto-mode",
    "doctor",
    "gateway",
    "import",
    "install",
    "kill",
    "logs",
    "mcp",
    "plugin",
    "plugins",
    "purge",
    "respawn",
    "rm",
    "setup-token",
    "stop",
    "ultrareview",
    "update",
    "upgrade",
}
_CLAUDE_NONTERMINAL_OPTIONS = {
    "-p",
    "--print",
    "-v",
    "--version",
    "-h",
    "--help",
    "--desktop",
    "--bg",
    "--background",
    "--cloud",
    "--environment",
}


def _claude_values_end(arguments: list[str], index: int) -> int:
    token = arguments[index]
    end = index + 1
    if end == len(arguments) or arguments[end] == "--":
        return end
    if token in _CLAUDE_VALUE_OPTIONS | _CLAUDE_HIDDEN_VALUE_OPTIONS | _CLAUDE_VARIADIC_OPTIONS or (
        token in _CLAUDE_OPTIONAL_VALUE_OPTIONS and not arguments[end].startswith("-")
    ):
        end += 1
    if token in _CLAUDE_VARIADIC_OPTIONS:
        while end < len(arguments) and not arguments[end].startswith("-"):
            end += 1
    return end


def _claude_options(arguments: list[str]) -> Iterator[str]:
    index = 0
    while index < len(arguments) and arguments[index] != "--":
        if arguments[index].startswith("-"):
            yield arguments[index]
        index = _claude_values_end(arguments, index)


def _is_claude_management(arguments: list[str]) -> bool:
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            # Claude CLIは -- の直後の位置引数も管理コマンド名として解釈する。 pyfltr: allow-comment(外部制約)
            return index + 1 < len(arguments) and arguments[index + 1] in _CLAUDE_MANAGEMENT_COMMANDS
        if not token.startswith("-"):
            return token in _CLAUDE_MANAGEMENT_COMMANDS
        index = _claude_values_end(arguments, index)
    return False


def has_claude_model(arguments: list[str]) -> bool:
    return any(option.partition("=")[0] == "--model" for option in _claude_options(arguments))


def claude_conversation(arguments: list[str]) -> bool:
    return not _is_claude_management(arguments) and not {"--version", "-v"}.intersection(_claude_options(arguments))


def can_retain_claude_output(argv: list[str], isatty: TerminalChecker) -> bool:
    return (
        isatty(0)
        and isatty(1)
        and not any(option.partition("=")[0] in _CLAUDE_NONTERMINAL_OPTIONS for option in _claude_options(argv))
        and not _is_claude_management(argv)
    )


def _values_end(command_name: str, arguments: list[str], index: int) -> int:
    if command_name == "claude":
        return _claude_values_end(arguments, index)
    end = index + 1
    takes_value = arguments[index] in codex_arguments.VALUE_OPTIONS and end < len(arguments) and arguments[end] != "--"
    return end + takes_value


def connection_arguments(command_name: str, arguments: list[str]) -> tuple[connection_limit.ConnectionLimit | None, list[str]]:
    result: list[str] = []
    selected = None
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            result.extend(arguments[index:])
            break
        if token in {"--payg", "--subscription", "--credits"}:
            if selected is not None:
                raise ValueError("--payg・--subscription・--credits は同時に指定できません。")
            selected = connection_limit.ConnectionLimit(command_name, token[2:])
            index += 1
            continue
        end = _values_end(command_name, arguments, index)
        result.extend(arguments[index:end])
        index = end
    return selected, result


def require_codex_connection_arguments(arguments: list[str]) -> None:
    tokens = iter(arguments)
    for token in tokens:
        name, equals, value = token.partition("=")
        if name in {"--remote", "--profile", "--oss", "--local-provider", "-p"} or token.startswith("-p"):
            raise ValueError("Codexの接続指定と、別の接続を選ぶ引数は併用できません。")
        if name in {"-c", "--config"} or token.startswith("-c"):
            setting = (
                value
                if equals and name in {"-c", "--config"}
                else token[2:]
                if name not in {"-c", "--config"}
                else next(tokens, "")
            )
            key, sep, _ = setting.partition("=")
            if not sep or key.strip() not in {"model", "model_reasoning_effort"}:
                raise ValueError("Codexの接続指定と併用できる -c の項目は model と model_reasoning_effort です。")
        elif name in codex_arguments.VALUE_OPTIONS and not equals:
            next(tokens, None)


_CODEX_CATALOG_SWITCHES = frozenset({"--ignore-user-config", "--strict-config"})


def has_wrapper_help(command_name: str, arguments: list[str]) -> bool:
    index = 0
    while index < len(arguments) and arguments[index] != "--":
        if arguments[index] in {"-h", "--help"}:
            return True
        index = _values_end(command_name, arguments, index)
    return False


def _settings_value(value: str) -> dict[str, object]:
    text = value if value.lstrip().startswith("{") else pathlib.Path(value).read_text(encoding="utf-8")
    settings = json.loads(text)
    if not isinstance(settings, dict):
        raise ValueError("設定がJSONのオブジェクトではない")
    return settings


def claude_conversation_arguments(
    model_args: tuple[str, ...], argv: list[str], *, full: bool, connection: claude_connection.Connection | None = None
) -> tuple[tuple[str, ...], list[str], claude_connection.SettingsFile | None]:
    settings: dict[str, object] = {} if full else dict(startup_features.CLAUDE_SETTINGS)
    result: list[str] = []
    for option in model_args:
        if option.startswith("--settings="):
            settings = claude_connection.overlay_settings(settings, _settings_value(option.partition("=")[2]))
        else:
            result.append(option)
    remaining: list[str] = []
    user_settings = False
    index = 0
    while index < len(argv):
        token = argv[index]
        index += 1
        if token == "--":
            remaining.extend(argv[index - 1 :])
            break
        if token.startswith("--settings="):
            user_settings = True
            settings = claude_connection.overlay_settings(settings, _settings_value(token.partition("=")[2]))
        elif token == "--settings":
            user_settings = True
            if index == len(argv):
                raise ValueError("--settingsに値が無い")
            settings = claude_connection.overlay_settings(settings, _settings_value(argv[index]))
            index += 1
        else:
            end = _claude_values_end(argv, index - 1)
            remaining.extend(argv[index - 1 : end])
            index = end
    if connection is None:
        merged = claude_connection.merge_settings(
            json.dumps(settings), claude_code_mode.settings_env(), None, force_file=user_settings, isolate_auth=False
        )
    else:
        overrides = claude_connection.connection_overrides(connection)
        overrides.pop("ANTHROPIC_API_KEY", None)
        merged = claude_connection.merge_settings(
            json.dumps(settings),
            {
                **overrides,
                **claude_code_mode.settings_env(connection_kind=connection.kind),
                connection_limit.ENV: f"claude:{connection.kind}",
            },
            None,
            force_file=user_settings or bool(connection.api_env_file),
            isolate_auth=True,
            isolation_keys=claude_connection.isolation_keys(connection),
            drop_parent_env=frozenset({connection_limit.ENV}),
            key_helper_command=claude_connection.api_key_helper(connection.api_env_file) if connection.api_env_file else None,
        )
    return (
        (*result, f"--settings={merged}", *(() if full else ("--no-chrome",))),
        remaining,
        merged if isinstance(merged, claude_connection.SettingsFile) else None,
    )


def codex_model_args(
    binary: str, family: str, argv: list[str], *, environment: dict[str, str] | None = None
) -> tuple[str, ...]:
    settings: list[str] = []
    cwd = None
    remote = False
    provider = None
    exec_subcommand = False
    first_positional = True
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            break
        option, equal, value = token.partition("=")
        if len(option) > 2 and option[:2] in {"-m", "-p", "-c", "-C", "-i", "-s", "-a", "-o"}:
            option, value, equal = option[:2], token[2:], "="
        if option in {"-m", "--model", "-p", "--profile", "--oss", "--local-provider", "--help", "-h", "--version", "-V"}:
            return ()
        if option == "--remote":
            remote = True
        if token in _CODEX_CATALOG_SWITCHES:
            settings.append(token)
        if option in codex_arguments.VALUE_OPTIONS:
            if not equal:
                index += 1
                if index == len(argv) or argv[index].startswith("-"):
                    return ()
                value = argv[index]
            if option in codex_arguments.CONFIG_OPTIONS:
                settings.extend((option, value))
                if option in {"-c", "--config"}:
                    key, separator, raw = value.partition("=")
                    if separator and key.strip().strip("\"'") == "model_provider":
                        provider = raw.strip().strip("\"'")
                    if separator and key.strip() == "model":
                        return ()
            elif option in codex_arguments.CWD_OPTIONS:
                cwd = value
        elif exec_subcommand and not option.startswith("-"):
            if option == "help":
                return ()
            exec_subcommand = False
        elif first_positional and not option.startswith("-"):
            if option in codex_arguments.MANAGEMENT_COMMANDS:
                return ()
            exec_subcommand = option in {"exec", "e"}
            first_positional = False
        index += 1
    if provider not in (None, "openai") and environment is None:
        return ()
    if remote:
        raise ValueError("リモート接続のモデル一覧を取得できません。")
    try:
        command = (binary, *settings, "app-server", "--stdio")
        if environment is None:
            catalog = codex_models.list_models_at(command, cwd=cwd)
        else:
            catalog = codex_models.list_models_at(command, cwd=cwd, environment=environment)
    except OSError, ValueError:
        raise ValueError("Codexのモデル一覧を取得できません。接続とログインを確認してください。") from None
    try:
        return ("-m", codex_models.latest_model(family, catalog))
    except ValueError:
        raise ValueError(f"Codexのモデル一覧に利用可能な{family}系列がありません。") from None
