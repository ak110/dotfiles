# PYTHON_ARGCOMPLETE_OK
"""モデルごとに決めた引数を付けてClaude CodeまたはCodexを起動する。

公式の claude・codex を置き換えず、独自処理は補助入口に置く（docs/development/concepts-environment.md、pyfltr: allow-comment）。
"""

import argparse
import contextlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable
from typing import NoReturn

from agent_toolkit._common import connection_limit, startup_features
lazy from agent_toolkit._atk import claude_code_mode, codex_connection
lazy from agent_toolkit._atk import claude_connection as claude_selection
lazy from agent_toolkit._common import claude_connection, codex_models, completion_exit, host_homes

from pytools._internal import common
from pytools._internal.cli import enable_completion
lazy from pytools import codex_launcher

_LONG_OPTION_PATTERN = re.compile(r"(?<!\S)(--[A-Za-z0-9][A-Za-z0-9-]*)")

type CommandResolver = Callable[[str], str | None]
type ExecutableResolver = Callable[[str, tuple[pathlib.Path, ...]], pathlib.Path | None]
type CommandRunner = Callable[[list[str]], int]
type HelpRunner = Callable[[list[str]], subprocess.CompletedProcess[str] | None]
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


def _has_claude_model(arguments: list[str]) -> bool:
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


def _run_command(command: list[str]) -> int:
    return subprocess.run(command, check=False).returncode


def _run_help(command: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None


def _get_claude_options(claude_bin: str, *, run_help: HelpRunner = _run_help) -> list[str]:
    result = run_help([claude_bin, "--help"])
    if result is None or result.returncode != 0:
        return []
    return sorted(set(_LONG_OPTION_PATTERN.findall(result.stdout or "")))


def _resolve_executable(name: str, preferred_directories: tuple[pathlib.Path, ...]) -> pathlib.Path | None:
    shim_directories = common.mise_shim_directories()
    path_directories = (pathlib.Path(entry) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry)
    seen: set[pathlib.Path] = set()
    for directory in (*preferred_directories, *path_directories):
        resolved_directory = common.safe_resolve(directory)
        if resolved_directory in seen or resolved_directory in shim_directories:
            continue
        seen.add(resolved_directory)
        found = shutil.which(name, path=str(directory))
        if found is not None:
            return pathlib.Path(found).absolute()
    return None


def _resolve_command(name: str, home: pathlib.Path, resolve: ExecutableResolver) -> str | None:
    """公式導入先を優先し、実行名を保ったCLIのパスを返す。"""
    resolved = resolve(name, (home / ".local" / "bin",))
    return str(resolved) if resolved is not None else None


def _resolve_claude_bin(os_name: str, home: pathlib.Path, resolve: ExecutableResolver) -> str | None:
    del os_name
    return _resolve_command("claude", home, resolve)


def _complete_claude_options(prefix: str, **_: object) -> list[str]:
    claude_bin = _resolve_claude_bin(os.name, pathlib.Path.home(), _resolve_executable)
    if claude_bin is None:
        return []
    return [option for option in _get_claude_options(claude_bin) if option.startswith(prefix)]


def _complete_codex_options(prefix: str, **_: object) -> list[str]:
    codex_bin = _resolve_command("codex", pathlib.Path.home(), _resolve_executable)
    if codex_bin is None:
        return []
    return [option for option in _get_claude_options(codex_bin) if option.startswith(prefix)]


def _enable_model_completion(command_name: str) -> None:
    parser = argparse.ArgumentParser(add_help=False, prefix_chars="+")
    action = parser.add_argument("model_arguments", nargs="*")
    vars(action)["completer"] = _complete_claude_options if command_name == "claude" else _complete_codex_options
    enable_completion(parser)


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


def _can_retain_claude_output(argv: list[str], isatty: TerminalChecker) -> bool:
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


def _wait_for_claude(command: list[str], env: dict[str, str]) -> int:
    with subprocess.Popen(command, env=env) as child:
        while True:
            try:
                return child.wait()
            except KeyboardInterrupt:
                # pyfltr: allow-comment -- 同じ端末の子にもCtrl+Cは届く。親から送り直さず、子の終了を待つ。
                continue


def _run_completion_launcher(
    command: list[str],
    wrapper: str,
    home: pathlib.Path,
    os_name: str,
    *,
    environment: dict[str, str] | None = None,
    flag: str | None = None,
) -> int:
    launch = uuid.uuid4().hex
    env = {**(os.environ if environment is None else environment), completion_exit.LAUNCH_ENV: launch}
    root = host_homes.claude_config_dir(env, home=home)
    status = _wait_for_claude(command, env)
    path = completion_exit.state_path(launch, root=root)
    if path is not None and status == 0:
        try:
            state = completion_exit.read_state(path)
            message = completion_exit.report_text(state, root=root)
            if message is not None:
                path.unlink()
                session = state["session"]
                print("このセッションの完了報告:")
                print(message)
                print("同じ起動方法で再開:")
                print(f"{wrapper}{f' --{flag}' if flag else ''} --resume {session}")
        except OSError:
            pass
    return status if os_name == "nt" or status >= 0 else 128 - status


def _connection_arguments(command_name: str, arguments: list[str]) -> tuple[connection_limit.ConnectionLimit | None, list[str]]:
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


def _require_codex_connection_arguments(arguments: list[str]) -> None:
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


def _run_selected_model(
    selection: connection_limit.ConnectionLimit,
    command_bin: str,
    model_args: tuple[str, ...],
    argv: list[str],
    *,
    home: pathlib.Path,
    os_name: str,
    family: str | None,
    full: bool,
    wrapper: str | None,
    isatty: TerminalChecker,
) -> int:
    prefix = argv[: argv.index("--")] if "--" in argv else argv
    environment = dict(os.environ)
    try:
        if inherited := connection_limit.read(environment):
            inherited.require_match(*selection)
        if selection.engine == "claude":
            if not _claude_conversation(argv):
                raise ValueError("接続指定はClaudeの会話起動でのみ使用できます。")
            if any(
                flag.partition("=")[0]
                in {"--cloud", "--desktop", "--remote", "--remote-control", "--teleport", "--bg", "--background"}
                for flag in prefix
            ):
                raise ValueError("接続指定は、環境を引き継げない別の起動先とは併用できません。")
            connection = claude_selection.configured_connection(
                selection.kind, env=environment, interactive=not any(option in {"-p", "--print"} for option in prefix)
            )
            environment = claude_connection.connection_environment(environment, connection)
            environment.pop("ANTHROPIC_API_KEY", None)
            environment[connection_limit.ENV] = selection.to_environment()
            model_args, argv, settings_file = _claude_conversation_arguments(model_args, argv, full=full, connection=connection)
            command = [command_bin, *model_args, *argv]
            with settings_file if settings_file is not None else contextlib.nullcontext():
                if wrapper is not None and _can_retain_claude_output(argv, isatty):
                    return _run_completion_launcher(
                        command, wrapper, home, os_name, environment=environment, flag=selection.kind
                    )
                status = _wait_for_claude(command, environment)
                return status if os_name == "nt" or status >= 0 else 128 - status

        _require_codex_connection_arguments(prefix)
        if not codex_launcher.uses_startup_features(argv):
            raise ValueError("接続指定はCodexの会話起動でのみ使用できます。")
        provider = codex_connection.configured_provider(selection.kind)
        if selection.kind == "subscription":
            environment = codex_connection.subscription_environment(environment)
            if not codex_connection.chatgpt_login(environment, executable=command_bin):
                raise ValueError("codex loginでChatGPTにログインしてください。")
        elif provider == codex_connection.SUBSCRIPTION_PROVIDER:
            if not codex_connection.api_key_login(environment, executable=command_bin):
                raise ValueError("従量課金にはCodexへのAPIキーのログインが必要です。")
        elif not codex_connection.independent_api_auth(
            codex_connection.provider_definition(provider, environment), environment
        ):
            raise ValueError(f"{selection.kind} 用providerの専用API認証を確認できません。")
        environment[connection_limit.ENV] = selection.to_environment()
        assert family is not None
        provider_args = codex_connection.provider_arguments(provider)
        model_args = _codex_model_args(command_bin, family, [*provider_args, *argv], environment=environment)
        startup_args = [] if full else startup_features.codex_arguments()
        args = [*(() if "--no-daemon" in prefix else ("--no-daemon",)), *startup_args, *provider_args, *model_args, *argv]
        if os_name != "nt":
            os.execve(command_bin, ["codex", *args], environment)
        return subprocess.run([command_bin, *args], env=environment, check=False).returncode
    except (OSError, ValueError) as error:
        print(f"指定された接続で起動できません: {error}", file=sys.stderr)
        return 2


def _run_model(
    command_name: str,
    model_args: tuple[str, ...],
    argv: list[str],
    *,
    os_name: str,
    home: pathlib.Path,
    which: CommandResolver,
    resolve: ExecutableResolver,
    run: CommandRunner,
    isatty: TerminalChecker,
    family: str | None = None,
    full: bool = True,
    wrapper: str | None = None,
    selection: connection_limit.ConnectionLimit | None = None,
) -> int:
    command_bin = _resolve_command(command_name, home, resolve)
    if command_bin is None:
        print(
            (
                f"{command_name}コマンドが見つかりません。"
                f"~/.local/binとPATHの導入先を確認し、update-dotfilesを再実行してください。"
            ),
            file=sys.stderr,
        )
        return 127

    del which
    if command_name == "claude" and _has_claude_model(argv):
        model_args = tuple(option for option in model_args if not option.startswith("--model="))
    if selection is not None:
        return _run_selected_model(
            selection,
            command_bin,
            model_args,
            argv,
            home=home,
            os_name=os_name,
            family=family,
            full=full,
            wrapper=wrapper,
            isatty=isatty,
        )
    if command_name == "claude" and _claude_conversation(argv):
        try:
            model_args, argv, settings_file = _claude_conversation_arguments(model_args, argv, full=full)
        except (OSError, ValueError) as error:
            print(f"--settingsを準備できません: {type(error).__name__}", file=sys.stderr)
            return 2
        if settings_file is not None:
            with settings_file:
                command = [command_bin, *model_args, *argv]
                try:
                    if wrapper in {"opus", "sonnet", "fable"} and _can_retain_claude_output(argv, isatty):
                        return _run_completion_launcher(command, wrapper, home, os_name)
                    if os_name == "nt" and run is not _run_command:
                        return run(command)
                    status = _wait_for_claude(command, dict(os.environ))
                except FileNotFoundError:
                    print(f"{command_name}コマンドが見つかりません。", file=sys.stderr)
                    return 127
                return status if os_name == "nt" or status >= 0 else 128 - status
    if family is not None:
        try:
            model_args = _codex_model_args(command_bin, family, argv)
        except ValueError as error:
            print(f"{error} --modelで完全なIDを指定して再実行できます。", file=sys.stderr)
            return 1
        if isatty(0) and codex_launcher.is_interactive(argv):
            return codex_launcher.run_interactive(pathlib.Path(command_bin), [*model_args, *argv], full=full)
        if not full and codex_launcher.uses_startup_features(argv):
            model_args = (*startup_features.codex_arguments(), *model_args)
    if wrapper in {"opus", "sonnet", "fable"} and _can_retain_claude_output(argv, isatty):
        assert wrapper is not None
        try:
            return _run_completion_launcher([command_bin, *model_args, *argv], wrapper, home, os_name)
        except FileNotFoundError:
            return 127
    if os_name != "nt":
        try:
            os.execv(command_bin, [command_name, *model_args, *argv])
        except FileNotFoundError:
            print(
                (
                    f"{command_name}コマンドが見つかりません。"
                    f"~/.local/binとPATHの導入先を確認し、update-dotfilesを再実行してください。"
                ),
                file=sys.stderr,
            )
            return 127
    return run([command_bin, *model_args, *argv])


def _run_claude(
    model_args: tuple[str, ...],
    argv: list[str],
    *,
    os_name: str,
    home: pathlib.Path,
    which: CommandResolver,
    resolve: ExecutableResolver,
    run: CommandRunner,
    isatty: TerminalChecker,
) -> int:
    return _run_model(
        "claude",
        model_args,
        argv,
        os_name=os_name,
        home=home,
        which=which,
        resolve=resolve,
        run=run,
        isatty=isatty,
    )


def _main(
    command_name: str,
    model_args: tuple[str, ...],
    argv: list[str] | None,
    *,
    wrapper: str,
    os_name: str,
    home: pathlib.Path | None,
    which: CommandResolver,
    resolve: ExecutableResolver,
    run: CommandRunner,
    isatty: TerminalChecker,
    family: str | None = None,
) -> NoReturn:
    _enable_model_completion(command_name)
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    full = actual_argv[:1] == ["--full"]
    if full:
        actual_argv.pop(0)
    try:
        selection, actual_argv = _connection_arguments(command_name, actual_argv)
    except ValueError as error:
        print(error, file=sys.stderr)
        sys.exit(2)
    if _has_wrapper_help(command_name, actual_argv):
        defaults = f"-m <利用可能な最新の{family}系列>" if family else " ".join(model_args)
        print(f"使い方: {wrapper} [引数 ...]\n{command_name}を起動する。既定: {defaults}")
        print(f"残りの引数は{command_name}へ渡す。本体のヘルプは `{command_name} --help` で表示する。")
        print("先頭の --full で追加機能を止めずに起動する。")
        print("--payg・--subscription・--credits のいずれかで、この会話と委譲先の接続を指定する。")
        sys.exit(0)
    actual_home = pathlib.Path.home() if home is None else home
    sys.exit(
        _run_model(
            command_name,
            model_args,
            actual_argv,
            os_name=os_name,
            home=actual_home,
            which=which,
            resolve=resolve,
            run=run,
            isatty=isatty,
            family=family,
            full=full,
            wrapper=wrapper,
            selection=selection,
        )
    )


def main_sonnet(
    argv: list[str] | None = None,
    *,
    os_name: str = os.name,
    home: pathlib.Path | None = None,
    which: CommandResolver = shutil.which,
    resolve: ExecutableResolver = _resolve_executable,
    run: CommandRunner = _run_command,
    isatty: TerminalChecker = os.isatty,
) -> NoReturn:
    """SonnetモデルでClaude Codeを起動する。"""
    _main(
        "claude",
        ("--permission-mode=auto", "--model=sonnet[1m]"),
        argv,
        wrapper="sonnet",
        os_name=os_name,
        home=home,
        which=which,
        resolve=resolve,
        run=run,
        isatty=isatty,
    )


def main_opus(
    argv: list[str] | None = None,
    *,
    os_name: str = os.name,
    home: pathlib.Path | None = None,
    which: CommandResolver = shutil.which,
    resolve: ExecutableResolver = _resolve_executable,
    run: CommandRunner = _run_command,
    isatty: TerminalChecker = os.isatty,
) -> NoReturn:
    """OpusモデルでClaude Codeを起動する。"""
    _main(
        "claude",
        ("--permission-mode=auto", "--model=opus[1m]"),
        argv,
        wrapper="opus",
        os_name=os_name,
        home=home,
        which=which,
        resolve=resolve,
        run=run,
        isatty=isatty,
    )


# poteto-modeではagent-basics・agent-toolkitを無効にし、pstackを有効にする。
# `--settings`は起動単位の設定として、ユーザー設定の`enabledPlugins`より優先して読まれる。
# claude.aiのアカウントから同期された写し（`@synced`）は、同名の`@ak110-dotfiles`を無効にすると
# 代わりに読み込まれるため、併せて無効にする。
_POTETO_MODE_SETTINGS = json.dumps(
    {
        "enabledPlugins": {
            "agent-basics@ak110-dotfiles": False,
            "agent-toolkit@ak110-dotfiles": False,
            "agent-basics@synced": False,
            "agent-toolkit@synced": False,
            "pstack@pstack-claude": True,
        }
    },
    separators=(",", ":"),
)


def main_poteto_mode(
    argv: list[str] | None = None,
    *,
    os_name: str = os.name,
    home: pathlib.Path | None = None,
    which: CommandResolver = shutil.which,
    resolve: ExecutableResolver = _resolve_executable,
    run: CommandRunner = _run_command,
    isatty: TerminalChecker = os.isatty,
) -> NoReturn:
    """agent-basics・agent-toolkitを無効にしpstackを有効にしてClaude Codeを起動する。"""
    _main(
        "claude",
        ("--permission-mode=auto", "--model=opus[1m]", f"--settings={_POTETO_MODE_SETTINGS}"),
        argv,
        wrapper="poteto-mode",
        os_name=os_name,
        home=home,
        which=which,
        resolve=resolve,
        run=run,
        isatty=isatty,
    )


def main_fable(
    argv: list[str] | None = None,
    *,
    os_name: str = os.name,
    home: pathlib.Path | None = None,
    which: CommandResolver = shutil.which,
    resolve: ExecutableResolver = _resolve_executable,
    run: CommandRunner = _run_command,
    isatty: TerminalChecker = os.isatty,
) -> NoReturn:
    """FableモデルでClaude Codeを起動する。

    `--fallback-model`は`--print`を伴う実行でだけ有効である。
    """
    _main(
        "claude",
        (
            "--permission-mode=auto",
            "--model=fable",
            "--fallback-model=opus[1m]",
        ),
        argv,
        wrapper="fable",
        os_name=os_name,
        home=home,
        which=which,
        resolve=resolve,
        run=run,
        isatty=isatty,
    )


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


def _has_wrapper_help(command_name: str, arguments: list[str]) -> bool:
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


def _claude_conversation(arguments: list[str]) -> bool:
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


def _claude_conversation_arguments(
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


def _codex_model_args(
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
        # 公式app-serverは--profileを受理しない。通常起動にはそのまま渡し、一覧で別条件のモデルを選ばない。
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


def _main_codex(
    family: str,
    argv: list[str] | None,
    *,
    os_name: str,
    home: pathlib.Path | None,
    resolve: ExecutableResolver,
    run: CommandRunner,
) -> NoReturn:
    _main(
        "codex",
        (),
        argv,
        wrapper=family,
        os_name=os_name,
        home=home,
        which=shutil.which,
        resolve=resolve,
        run=run,
        isatty=os.isatty,
        family=family,
    )


def main_astra(
    argv: list[str] | None = None,
    *,
    os_name: str = os.name,
    home: pathlib.Path | None = None,
    resolve: ExecutableResolver = _resolve_executable,
    run: CommandRunner = _run_command,
) -> NoReturn:
    """AstraモデルでCodexを起動する。"""
    _main_codex("astra", argv, os_name=os_name, home=home, resolve=resolve, run=run)


def main_sol(
    argv: list[str] | None = None,
    *,
    os_name: str = os.name,
    home: pathlib.Path | None = None,
    resolve: ExecutableResolver = _resolve_executable,
    run: CommandRunner = _run_command,
) -> NoReturn:
    """SolモデルでCodexを起動する。"""
    _main_codex("sol", argv, os_name=os_name, home=home, resolve=resolve, run=run)


def main_terra(
    argv: list[str] | None = None,
    *,
    os_name: str = os.name,
    home: pathlib.Path | None = None,
    resolve: ExecutableResolver = _resolve_executable,
    run: CommandRunner = _run_command,
) -> NoReturn:
    """TerraモデルでCodexを起動する。"""
    _main_codex("terra", argv, os_name=os_name, home=home, resolve=resolve, run=run)
