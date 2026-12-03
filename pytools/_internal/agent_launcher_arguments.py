"""モデル別ランチャーで扱うClaude CodeとCodexの引数を組み立てる。pyfltr: allow-comment"""

import json
import pathlib
from collections.abc import Callable

from agent_toolkit._common import connection_limit, startup_features
lazy from agent_toolkit._atk import claude_code_mode
lazy from agent_toolkit._common import claude_connection, codex_models

type TerminalChecker = Callable[[int], bool]


# pyfltr: allow-comment -- 2.1.332のヘルプ本文では [-file] と略記される。値付きでmcp --helpへ渡して解釈を確認した。
_CLAUDE_LAUNCH_HIDDEN_VALUE_OPTIONS = {"--append-system-prompt-file", "--system-prompt-file"}
_CLAUDE_VALUE_OPTIONS = frozenset(
    {
        *_CLAUDE_LAUNCH_HIDDEN_VALUE_OPTIONS,
        "--add-dir",
        "--agent",
        "--agents",
        "--append-system-prompt",
        "--betas",
        "--debug-file",
        "--disallowedTools",
        "--disallowed-tools",
        "--effort",
        "--fallback-model",
        "--input-format",
        "--json-schema",
        "--max-budget-usd",
        "--mcp-config",
        "--name",
        "-n",
        "--output-format",
        "--permission-mode",
        "--plugin-dir",
        "--resume",
        "-r",
        "--session-id",
        "--setting-sources",
        "--settings",
        "--system-prompt",
        "--tools",
        "--allowedTools",
        "--allowed-tools",
    }
)


def has_claude_model(arguments: list[str]) -> bool:
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            return False
        name, equal, _value = token.partition("=")
        if name == "--model":
            return True
        if (
            name in _CLAUDE_VALUE_OPTIONS
            and not equal
            and (name not in {"--resume", "-r"} or (index + 1 < len(arguments) and not arguments[index + 1].startswith("-")))
        ):
            index += 1
        index += 1
    return False


# pyfltr: allow-comment -- Claude Code 2.1.332 の claude --help にある値付きのオプションと管理サブコマンド。
_CLAUDE_LAUNCH_VALUE_OPTIONS = {
    "--agent",
    "--agents",
    "--append-system-prompt",
    "--autocompact",
    "--cloud",
    "-d",
    "--debug",
    "--debug-file",
    "--effort",
    "--environment",
    "--fallback-model",
    "--from-pr",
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
    "--prompt-suggestions",
    "--remote-control",
    "--remote-control-session-name-prefix",
    "-r",
    "--resume",
    "--session-id",
    "--setting-sources",
    "--settings",
    "--system-prompt",
    "--system-prompt-snapshot",
    "--teleport",
    "-w",
    "--worktree",
}
_CLAUDE_LAUNCH_VARIADIC_OPTIONS = {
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


def can_retain_claude_output(argv: list[str], isatty: TerminalChecker) -> bool:
    if not (isatty(0) and isatty(1)):
        return False
    separator = argv.index("--") if "--" in argv else len(argv)
    options = argv[:separator]
    if any(token.partition("=")[0] in _CLAUDE_NONTERMINAL_OPTIONS for token in options):
        return False

    index = 0
    while index < len(options):
        token = options[index]
        if not token.startswith("-"):
            return token not in _CLAUDE_MANAGEMENT_COMMANDS
        index += 1
        if (
            token in (_CLAUDE_LAUNCH_VALUE_OPTIONS | _CLAUDE_LAUNCH_HIDDEN_VALUE_OPTIONS)
            and index < len(options)
            and not options[index].startswith("-")
        ):
            index += 1
        elif token in _CLAUDE_LAUNCH_VARIADIC_OPTIONS:
            while index < len(options) and not options[index].startswith("-"):
                index += 1
    # pyfltr: allow-comment -- Claude CLIは -- の直後の位置引数も管理コマンド名として解釈する。
    return separator + 1 >= len(argv) or argv[separator + 1] not in _CLAUDE_MANAGEMENT_COMMANDS


def connection_arguments(command_name: str, arguments: list[str]) -> tuple[connection_limit.ConnectionLimit | None, list[str]]:
    value_options = (
        (_CLAUDE_VALUE_OPTIONS - {"-r", "--resume"}) | {"--model"} if command_name == "claude" else _CODEX_VALUE_OPTIONS
    )
    result: list[str] = []
    selected = None
    index = 0
    while index < len(arguments):
        token = arguments[index]
        index += 1
        if token == "--":
            result.extend(arguments[index - 1 :])
            break
        if token in {"--payg", "--subscription", "--credits"}:
            if selected is not None:
                raise ValueError("--payg・--subscription・--credits は同時に指定できません。")
            selected = connection_limit.ConnectionLimit(command_name, token[2:])
            continue
        result.append(token)
        if token in value_options and index < len(arguments) and arguments[index] != "--":
            result.append(arguments[index])
            index += 1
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
        elif name in _CODEX_VALUE_OPTIONS and not equals:
            next(tokens, None)


_CODEX_CONFIG_OPTIONS = frozenset({"-c", "--config", "--enable", "--disable", "-p", "--profile"})
_CODEX_CWD_OPTIONS = frozenset({"-C", "--cd"})
_CODEX_CATALOG_SWITCHES = frozenset({"--ignore-user-config", "--strict-config"})
_CODEX_VALUE_OPTIONS = (
    _CODEX_CONFIG_OPTIONS
    | _CODEX_CWD_OPTIONS
    | {
        "--remote",
        "--remote-auth-token-env",
        "-i",
        "--image",
        "-s",
        "--sandbox",
        "-a",
        "--ask-for-approval",
        "--add-dir",
        "--color",
        "--thread-source",
        "--cyber-access-program",
        "--output-schema",
        "-o",
        "--output-last-message",
    }
)
_CODEX_MANAGEMENT = frozenset(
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


def has_wrapper_help(command_name: str, arguments: list[str]) -> bool:
    value_options = (
        (_CLAUDE_VALUE_OPTIONS - {"-r", "--resume"}) | {"--model"}
        if command_name == "claude"
        else _CODEX_VALUE_OPTIONS | {"-m", "--model"}
    )
    tokens = iter(arguments)
    for token in tokens:
        if token == "--":
            break
        if token in {"-h", "--help"}:
            return True
        if token in value_options:
            value = next(tokens, None)
            if value == "--":
                break
    return False


def claude_conversation(arguments: list[str]) -> bool:
    tokens = iter(arguments)
    for token in tokens:
        if token == "--":
            return True
        if token in {"--version", "-v", "auth", "agents", "mcp", "plugin", "doctor", "install", "update"}:
            return False
        if token in _CLAUDE_VALUE_OPTIONS | {"--model"} and token not in {"-r", "--resume"}:
            next(tokens, None)
        elif not token.startswith("-"):
            return True
    return True


def _settings_value(value: str) -> dict[str, object]:
    text = value if value.lstrip().startswith("{") else pathlib.Path(value).read_text(encoding="utf-8")
    settings = json.loads(text)
    if not isinstance(settings, dict):
        raise ValueError("設定がJSONのオブジェクトではない")
    return settings


def claude_conversation_arguments(
    model_args: tuple[str, ...], argv: list[str], *, full: bool, connection: claude_connection.Connection | None = None
) -> tuple[tuple[str, ...], list[str], claude_connection.SettingsFile | None]:
    """会話を始める起動の引数へ、起動単位の設定を1つの`--settings`にまとめて加える。

    Claude Codeはユーザー設定の`env`をプロセスの環境変数より優先するため、`claude_code_mode`の値は
    ユーザー設定より優先される`--settings`の`env`で渡す。
    既定の設定、ラッパー固有の設定、ユーザーが渡した設定の順に重ね、Code Modeの値は設定どおりにする。
    ファイルの指定は内容を読んで同じJSONへまとめる。読めない値は`ValueError`を送出する。pyfltr: allow-comment
    """
    settings: dict[str, object] = {} if full else dict(startup_features.CLAUDE_SETTINGS)
    result: list[str] = []
    for option in model_args:
        if option.startswith("--settings="):
            settings.update(_settings_value(option.partition("=")[2]))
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
            settings.update(_settings_value(token.partition("=")[2]))
        elif token == "--settings":
            user_settings = True
            if index == len(argv):
                raise ValueError("--settingsに値が無い")
            settings.update(_settings_value(argv[index]))
            index += 1
        else:
            remaining.append(token)
            if token in _CLAUDE_VALUE_OPTIONS | {"--model"} and index < len(argv) and not argv[index].startswith("-"):
                remaining.append(argv[index])
                index += 1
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
                connection_limit.ENV: connection_limit.ConnectionLimit("claude", connection.kind).to_environment(),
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
        # pyfltr: allow-comment -- app-serverは--profile非対応。通常起動に渡し、別条件での一覧取得はしない。
        if option in {"-m", "--model", "-p", "--profile", "--oss", "--local-provider", "--help", "-h", "--version", "-V"}:
            return ()
        if option == "--remote":
            remote = True
        if token in _CODEX_CATALOG_SWITCHES:
            settings.append(token)
        if option in _CODEX_VALUE_OPTIONS:
            if not equal:
                index += 1
                if index == len(argv) or argv[index].startswith("-"):
                    return ()
                value = argv[index]
            if option in _CODEX_CONFIG_OPTIONS:
                settings.extend((option, value))
                if option in {"-c", "--config"}:
                    key, separator, raw = value.partition("=")
                    if separator and key.strip().strip("\"'") == "model_provider":
                        provider = raw.strip().strip("\"'")
                    if separator and key.strip() == "model":
                        return ()
            elif option in _CODEX_CWD_OPTIONS:
                cwd = value
        elif exec_subcommand and not option.startswith("-"):
            if option == "help":
                return ()
            exec_subcommand = False
        elif first_positional and not option.startswith("-"):
            if option in _CODEX_MANAGEMENT:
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
