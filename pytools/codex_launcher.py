"""通常Codexの端末を保持し、管理daemon交代後も同じ会話の仕事を続行する。"""

from __future__ import annotations

import contextlib
import io
import math
import os
import pathlib
import sys
from collections.abc import Sequence

# 非対話の公開コマンドはhookから繰り返し起動される。対話端末の復旧だけが使う依存は、
# 実行体へ引き渡すまで読み込まない。  pyfltr: allow-comment
lazy import asyncio

lazy import psutil
lazy from agent_toolkit._common import process_identity, process_tree, startup_features

from pytools._internal import codex_runtime
lazy from pytools._internal import common
lazy from pytools._internal.codex_bridge import RecoveryBridge
lazy from pytools._internal.codex_recovery import RunningTurn

_VALUE_OPTIONS = frozenset(
    {
        "-c",
        "--config",
        "--enable",
        "--disable",
        "--remote",
        "--remote-auth-token-env",
        "-i",
        "--image",
        "-m",
        "--model",
        "--local-provider",
        "-p",
        "--profile",
        "-s",
        "--sandbox",
        "-a",
        "--ask-for-approval",
        "-C",
        "--cd",
        "--add-dir",
    }
)
_COMMANDS = frozenset(
    {
        "agents",
        "exec",
        "e",
        "review",
        "login",
        "logout",
        "mcp",
        "plugin",
        "app-server",
        "remote-control",
        "completion",
        "update",
        "doctor",
        "sandbox",
        "debug",
        "apply",
        "a",
        "resume",
        "queue",
        "archive",
        "delete",
        "migrate-rollouts",
        "migrate-nfs-db",
        "unarchive",
        "fork",
        "cloud",
        "exec-server",
        "features",
        "help",
    }
)
_INTERRUPTED = frozenset({130, 143, -2, -15, 0xC000013A, -1073741510})
_TOKEN_ENV = "DOTFILES_CODEX_RECOVERY_TOKEN"


def is_interactive(arguments: Sequence[str]) -> bool:
    options = arguments[: arguments.index("--")] if "--" in arguments else arguments
    if any(token.split("=", 1)[0] in {"--remote", "--no-daemon", "--help", "-h", "--version", "-V"} for token in options):
        return False
    index = 0
    while index < len(arguments):
        token = arguments[index]
        name = token.split("=", 1)[0]
        if name in {"--remote", "--no-daemon", "--help", "-h", "--version", "-V"}:
            return False
        if token == "--":
            return True
        if name in _VALUE_OPTIONS:
            index += 1 if "=" in token else 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token not in _COMMANDS or token in {"resume", "fork"}
    return True


def uses_startup_features(arguments: Sequence[str]) -> bool:
    tokens = iter(arguments)
    command = None
    for token in tokens:
        if token == "--":
            break
        option, equal, _value = token.partition("=")
        if option in {"--help", "-h", "--version", "-V"}:
            return False
        if option in _VALUE_OPTIONS and not equal:
            next(tokens, None)
        elif command is None and not token.startswith("-"):
            command = token
        elif command in {"exec", "e"} and token == "help":
            return False
    return command not in _COMMANDS or command in {"exec", "e", "review", "resume", "fork"}


def _with_cwd(arguments: Sequence[str], cwd: str) -> list[str]:
    """`-C`・`--cd`のない対話起動へ起動したディレクトリを補う。  pyfltr: allow-comment

    `--remote`で接続したTUIは自身のcwdを送らず、管理daemonのcwdで会話を始めるため、通常起動と同じ作業ルートを保つ。
    """

    options = arguments[: arguments.index("--")] if "--" in arguments else arguments
    if any(token in {"-C", "--cd"} or token.startswith(("-C", "--cd=")) for token in options):
        return list(arguments)
    return ["--cd", cwd, *arguments]


def _resume_arguments(arguments: Sequence[str], identifier: str, cwd: str) -> list[str]:

    result: list[str] = []
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            break
        if token.startswith(("-C", "-i")) and len(token) > 2:
            index += 1
            continue
        name = token.split("=", 1)[0]
        if name in _VALUE_OPTIONS:
            pair = [token] if "=" in token else list(arguments[index : index + 2])
            if name not in {"-i", "--image", "-C", "--cd"}:
                result.extend(pair)
            index += len(pair)
            continue
        if token.startswith("-") and name not in {"--worktree", "--last", "--all"}:
            result.append(token)
        index += 1
    return [*result, "--cd", cwd, "resume", identifier]


async def _run(binary: pathlib.Path, arguments: list[str], *, timeout: float, full: bool) -> int:
    environment = dict(os.environ)

    started = await asyncio.to_thread(
        common.run_subprocess,
        [str(binary), "app-server", "daemon", "start"],
        timeout=timeout,
        tag="codex",
        env=codex_runtime.shared_daemon_environment(environment),
    )
    if started is None or started.returncode != 0:
        print(f"Codexの管理daemonを起動できない: {common.format_cli_error(started)}。codex doctorで確認する", file=sys.stderr)
        return 1
    async with RecoveryBridge(str(binary), environment, codex_runtime.codex_home(), timeout=timeout, full=full) as bridge:
        environment[_TOKEN_ENV] = bridge.token
        command = _with_cwd(arguments, os.getcwd())
        while True:
            process = await asyncio.create_subprocess_exec(
                str(binary),
                "--remote",
                bridge.endpoint,
                "--remote-auth-token-env",
                _TOKEN_ENV,
                *command,
                env=environment,
            )
            identity = None
            try:
                with contextlib.suppress(psutil.NoSuchProcess):
                    identity = psutil.Process(process.pid)
                    process_identity.start_id(identity)
                waited = asyncio.create_task(process.wait())
                try:
                    assert bridge.failure is not None
                    done, _ = await asyncio.wait((waited, bridge.failure), return_when=asyncio.FIRST_COMPLETED)
                    if bridge.failure in done:
                        raise bridge.failure.result()
                    code = waited.result()
                    if code == 0 or code in _INTERRUPTED:
                        return code if code >= 0 else 128 - code
                    await bridge.wait_tui_closed()
                finally:
                    waited.cancel()
                    await asyncio.gather(waited, return_exceptions=True)
            finally:
                if process.returncode is None:
                    result = await asyncio.to_thread(process_tree.stop_tree, identity)
                    process_tree.log_residual(result.descriptions(), context="Codex TUI")
                    try:
                        await asyncio.wait_for(process.wait(), process_tree.RECLAIM_TIMEOUT_SECONDS)
                    except TimeoutError as error:
                        raise TimeoutError("TUIプロセスの終了待機") from error
            conversation = bridge.state.conversation
            if code == 0 or code in _INTERRUPTED or not isinstance(conversation, RunningTurn):
                return code if code >= 0 else 128 - code
            current = bridge.daemon_generation()
            generation = bridge.connected_generation
            if current is None or generation is None or current == generation:
                return code if code >= 0 else 128 - code
            bridge.prepare_tui_resume()
            command = _resume_arguments(arguments, conversation.thread_id, conversation.cwd)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    arguments = list(sys.argv[1:] if argv is None else argv)
    full_index = 0
    if arguments[:2] in (["--config", "model_reasoning_effort=medium"], ["--config", "model_reasoning_effort=xhigh"]):
        full_index = 2
    full = arguments[full_index : full_index + 1] == ["--full"]
    if full:
        arguments.pop(full_index)
    binary = codex_runtime.find_runtime_launcher(windows=sys.platform == "win32")
    if binary is None:
        print("管理対象のCodexが見つからない。update-dotfilesでCodexを導入して再実行する", file=sys.stderr)
        return 1
    if not is_interactive(arguments) or not sys.stdin.isatty():
        if not full and uses_startup_features(arguments):
            arguments[:0] = startup_features.codex_arguments()
        if sys.platform == "win32":
            # WindowsのCRT execvは空白を含むargvと子の終了状態を保持しない。
            return process_tree.run_with_timeout([str(binary), *arguments]).returncode
        os.execv(str(binary), [str(binary), *arguments])
    return run_interactive(binary, arguments, full=full)


def run_interactive(binary: pathlib.Path, arguments: list[str], *, full: bool = False) -> int:
    """選択済みの公式実行体で対話の自動復旧を行う。"""
    try:
        timeout = float(os.environ.get("DOTFILES_CODEX_RECOVERY_TIMEOUT_SECONDS", "60"))
        if timeout <= 0 or not math.isfinite(timeout):
            raise ValueError("復旧待機時間には有限の正数が必要")
        return asyncio.run(_run(binary, arguments, timeout=timeout, full=full))
    except KeyboardInterrupt:
        return 130
    except Exception as error:  # noqa: BLE001  # CLIの境界。診断を出力して終了コードへ変換する
        diagnostic = _safe_error(error)
        print(f"Codexの自動復旧に失敗: {diagnostic}。codex doctorで確認し、元の会話をcodex resumeで再開する", file=sys.stderr)
        return 1


def _safe_error(error: BaseException) -> str:
    if isinstance(error, BaseExceptionGroup):
        return "; ".join(_safe_error(child) for child in error.exceptions)
    if isinstance(error, TimeoutError):
        detail = str(error).strip()
        if detail:
            return f"復旧の応答待機が設定した期限に達した（{detail}）"
        return "復旧の応答待機が設定した期限に達した"
    return str(error) if isinstance(error, (OSError, RuntimeError, TimeoutError)) else type(error).__name__


if __name__ == "__main__":
    sys.exit(main())
