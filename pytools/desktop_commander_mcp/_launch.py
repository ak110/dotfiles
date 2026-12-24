"""DesktopCommanderBridgeとMcpAuthProxyのプロセスを起動し、終了まで待つ。  pyfltr: allow-comment

タスクは`pythonw.exe -m pytools.desktop_commander_mcp <bridge|proxy>`で起動する。
pythonwは標準出力を持たないため、子プロセスの出力と起動の失敗は設定ディレクトリのログへ書く。
"""

import argparse
import datetime
import os
import pathlib
import shlex
import subprocess
import sys
import traceback

CONF_ENV = "MCP_PROXY_CONF"
DEFAULT_CONF = "~/.config/mcp-auth-proxy"
PUBLIC_HOST_FILE = "public_host"
BRIDGE_LOG = "bridge.log"
PROXY_LOG = "proxy.log"
BRIDGE_PORT = 8010
PROXY_PORT = 8020
LOG_ROTATE_BYTES = 10 * 1024 * 1024

# Windowsでコンソール窓を出さずに子プロセスを起動する。他のOSでは0（指定なし）になる。  pyfltr: allow-comment
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def conf_dir() -> pathlib.Path:
    return pathlib.Path(os.path.expanduser(os.environ.get(CONF_ENV) or DEFAULT_CONF))


def rotate_log(path: pathlib.Path, limit: int = LOG_ROTATE_BYTES) -> bool:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if size <= limit:
        return False
    os.replace(path, path.with_name(path.name + ".1"))
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pytools.desktop_commander_mcp",
        description="DesktopCommanderBridgeとMcpAuthProxyのプロセスを起動し、終了まで待つ。",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    bridge = commands.add_parser("bridge", help=f"desktop-commanderを127.0.0.1:{BRIDGE_PORT}で待ち受けさせる")
    bridge.add_argument("--node", required=True, type=pathlib.Path, help="node実行ファイル")
    bridge.add_argument("--supergateway", required=True, type=pathlib.Path, help="supergatewayの入口のJavaScript")
    bridge.add_argument("--desktop-commander", required=True, type=pathlib.Path, help="desktop-commanderの入口のJavaScript")
    commands.add_parser("proxy", help=f"OAuthの認可とBearerの検証を127.0.0.1:{PROXY_PORT}で行う")
    args = parser.parse_args(argv)
    directory = conf_dir()
    log = directory / (BRIDGE_LOG if args.command == "bridge" else PROXY_LOG)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        rotate_log(log)
        if args.command == "bridge":
            return _run_bridge(log, args.node, args.supergateway, args.desktop_commander)
        return _run_proxy(log, directory)
    except Exception:  # noqa: BLE001 -- pythonwでは例外の表示先がないため、ログへ残して失敗で終える。
        _append(log, f"{_now()} ERROR {traceback.format_exc()}")
        return 1


def _run_bridge(log: pathlib.Path, node: pathlib.Path, supergateway: pathlib.Path, desktop_commander: pathlib.Path) -> int:
    # supergatewayは`--stdio`の文字列をシェル（Windowsではcmd.exe）で起動する。  pyfltr: allow-comment
    stdio = _shell_join([str(node), str(desktop_commander)])
    command = [
        str(node),
        str(supergateway),
        "--stdio",
        stdio,
        "--outputTransport",
        "streamableHttp",
        "--stateful",
        # 8010をこのPCの外へ出さず、OAuthのproxyを経ない接続を受けない。  pyfltr: allow-comment
        "--host",
        "127.0.0.1",
        "--port",
        str(BRIDGE_PORT),
        "--streamableHttpPath",
        "/mcp",
    ]
    # stdinを閉じるとsupergatewayが`stdin closed`で終了するため、PIPEで開いたまま待つ。  pyfltr: allow-comment
    return _run_child(log, command, os.environ.copy(), stdin=subprocess.PIPE)


def _run_proxy(log: pathlib.Path, directory: pathlib.Path) -> int:
    environment = os.environ.copy()
    if not environment.get("MCP_PUBLIC_HOST"):
        host_file = directory / PUBLIC_HOST_FILE
        public_host = host_file.read_text(encoding="utf-8").strip() if host_file.is_file() else ""
        if not public_host:
            _append(
                log,
                f"{_now()} ERROR MCP_PUBLIC_HOSTが未設定で、{host_file}もありません。"
                "公開ホスト名をこのファイルへ書いてください。\n",
            )
            return 1
        environment["MCP_PUBLIC_HOST"] = public_host
    environment.update(
        {
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            CONF_ENV: str(directory),
            "MCP_PROXY_PORT": environment.get("MCP_PROXY_PORT") or str(PROXY_PORT),
            "MCP_UPSTREAM_PORT": environment.get("MCP_UPSTREAM_PORT") or str(BRIDGE_PORT),
        }
    )
    return _run_child(
        log, [sys.executable, "-m", "pytools.desktop_commander_mcp.server"], environment, stdin=subprocess.DEVNULL
    )


def _run_child(log: pathlib.Path, command: list[str], environment: dict[str, str], *, stdin: int) -> int:
    _append(log, f"{_now()} INFO 起動: {_shell_join(command)}\n")
    with log.open("ab") as output:
        process = subprocess.Popen(  # noqa: S603
            command, stdin=stdin, stdout=output, stderr=subprocess.STDOUT, env=environment, creationflags=_NO_WINDOW
        )
        try:
            code = process.wait()
        finally:
            if process.stdin is not None:
                process.stdin.close()
    _append(log, f"{_now()} {'ERROR' if code else 'INFO'} 終了: exit={code}\n")
    return code


def _shell_join(parts: list[str]) -> str:
    return subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)


def _append(log: pathlib.Path, text: str) -> None:
    with log.open("a", encoding="utf-8") as stream:
        stream.write(text)


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")
