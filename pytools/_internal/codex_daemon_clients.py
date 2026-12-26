"""Codexの管理デーモンへの接続と実行中のターンを調べ、再起動してよいかを判定する。

app-serverのRPCとCLIには接続中のクライアントを返す照会がない（codex-cli 0.174.0）。
`daemon version`と`thread/loaded/list`も接続の一覧ではないため、OSの観測で判定する。
デーモンの診断ログ（`logs_2.sqlite`）には接続の初期化は出るが切断は確実には出ないため、判定に使わない。

- Linux: `/proc/net/unix`で、デーモンが待ち受けるソケットに確立した接続（状態03）を数える。
  接続相手のプロセスは`ss -xpn`のpeer inodeで引き、`ss`がなければ不明と示す。
- Windows: AF_UNIXの接続はOSの標準の照会に現れない。稼働中のCodexの実行体のうち、
  デーモンに接続しないと分かる起動形だけを除いた残りを接続とみなす。数えすぎは延期の側に倒れる。

リモート操作が有効なデーモンへは遠隔のクライアントがデーモンの外向きの接続を経由して入り、手元から数えられない。
pyfltr: allow-comment(判断の理由)
"""

import dataclasses
import json
import os
import pathlib
import re
import shutil
import sys
import typing

import psutil

from pytools._internal import codex_daemon_turns, codex_processes, common

_MANAGED_DAEMON_FLAG = "--managed-daemon"
_REMOTE_CONTROL_FLAG = "--remote-control"
_NON_CLIENT_SUBCOMMANDS = frozenset({"exec", "e", "mcp-server", "exec-server", "completion", "login", "logout"})
_CLIENT_EXECUTABLES = frozenset({"codex", "node", "nodejs"})
_PROC_NET_UNIX = pathlib.Path("/proc/net/unix")
_UNIX_LISTEN = "01"
_UNIX_CONNECTED = "03"

Verdict = typing.Literal["no-clients", "executor-only", "clients", "working", "undetermined", "not-running"]


@dataclasses.dataclass(frozen=True)
class Client:
    pid: int | None
    label: str | None
    executor: bool = False


@dataclasses.dataclass(frozen=True)
class Judgement:
    verdict: Verdict
    daemon_pid: int | None = None
    clients: tuple[Client, ...] = ()
    method: str = ""
    reason: str = ""
    executor_thread: str | None = None
    threads: tuple[str, ...] = ()


def daemon_started_at() -> float | None:
    daemon = _managed_daemon()
    return None if daemon is None else daemon.create_time()


def judge() -> Judgement:
    daemon = _managed_daemon()
    if daemon is None:
        return Judgement("not-running", method="プロセスの走査")
    try:
        arguments = daemon.cmdline()
    except psutil.Error as error:
        return Judgement("undetermined", daemon.pid, reason=f"デーモンの起動引数を取得できない: {error}")
    try:
        remote_control = _REMOTE_CONTROL_FLAG in arguments or _remote_control_enabled()
    except (OSError, ValueError) as error:
        return Judgement("undetermined", daemon.pid, reason=f"デーモンの設定を読めない: {error}")
    if remote_control:
        return Judgement(
            "undetermined",
            daemon.pid,
            reason="リモート操作が有効なため、遠隔のクライアントを手元から数えられない",
        )
    executor = _executor_in_daemon(daemon.pid)
    thread = os.environ.get("CODEX_THREAD_ID") if executor else None
    try:
        if sys.platform.startswith("linux"):
            clients, method = _linux_clients(daemon.pid), "/proc/net/unixの確立済み接続"
        else:
            clients, method = _process_clients(), "Codexの実行体の起動形（接続とみなす）"
    except (OSError, ValueError, psutil.Error) as error:
        return Judgement("undetermined", daemon.pid, reason=f"接続を観測できない: {error}")
    if executor:
        clients = _mark_executor(clients)
    others = [client for client in clients if not client.executor]
    if others:
        verdict: Verdict = "clients"
    elif executor:
        verdict = "executor-only"
    else:
        # 問い合わせも1つの接続になるため、接続を数え終えてから行う。 pyfltr: allow-comment(判断の理由)
        try:
            threads = codex_daemon_turns.unsettled_threads()
        except codex_daemon_turns.QueryError as error:
            return Judgement("undetermined", daemon.pid, clients, method, reason=f"実行中のターンを確かめられない: {error}")
        if threads:
            return Judgement("working", daemon.pid, clients, method, threads=threads)
        verdict = "no-clients"
    return Judgement(verdict, daemon.pid, clients, method, executor_thread=thread)


def _managed_daemon() -> psutil.Process | None:
    for process in codex_processes.codex_processes():
        if process.role != "managed-daemon":
            continue
        try:
            candidate = psutil.Process(process.pid)
            if _MANAGED_DAEMON_FLAG in candidate.cmdline():
                return candidate
        except psutil.NoSuchProcess:
            continue
    return None


def _remote_control_enabled() -> bool:
    path = pathlib.Path(os.environ.get("CODEX_HOME") or pathlib.Path.home() / ".codex") / "app-server-daemon" / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    return _contains_enabled_remote_control(settings)


def _contains_enabled_remote_control(value: typing.Any) -> bool:
    if isinstance(value, dict):
        return any(
            ("remote_control" in str(key).lower() and item not in (False, None)) or _contains_enabled_remote_control(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_enabled_remote_control(item) for item in value)
    return False


def _executor_in_daemon(daemon_pid: int) -> bool:
    try:
        return any(parent.pid == daemon_pid for parent in psutil.Process().parents())
    except psutil.Error:
        return False


def _mark_executor(clients: tuple[Client, ...]) -> tuple[Client, ...]:
    if not clients:
        return (Client(None, None, executor=True),)
    first, *rest = clients
    return (dataclasses.replace(first, executor=True), *rest)


def _linux_clients(daemon_pid: int) -> tuple[Client, ...]:
    inodes = _socket_inodes(daemon_pid)
    rows = [
        line.split(maxsplit=7) for line in _PROC_NET_UNIX.read_text(encoding="utf-8", errors="surrogateescape").splitlines()[1:]
    ]
    listening = {row[7] for row in rows if len(row) >= 8 and row[5] == _UNIX_LISTEN and row[6] in inodes}
    if not listening:
        raise ValueError(f"デーモンの待ち受けソケットが見つからない: pid={daemon_pid}")
    accepted = [
        row[6] for row in rows if len(row) >= 8 and row[5] == _UNIX_CONNECTED and row[6] in inodes and row[7] in listening
    ]
    peers = _unix_peers()
    clients = []
    for inode in accepted:
        pid = peers.get(inode)
        clients.append(Client(pid, _label(pid) if pid is not None else None))
    return tuple(clients)


def _socket_inodes(pid: int) -> set[str]:
    inodes = set()
    for descriptor in pathlib.Path(f"/proc/{pid}/fd").iterdir():
        try:
            target = os.readlink(descriptor)
        except FileNotFoundError:
            continue
        if match := re.fullmatch(r"socket:\[(\d+)\]", target):
            inodes.add(match.group(1))
    return inodes


def _unix_peers() -> dict[str, int]:
    ss = shutil.which("ss")
    result = common.run_subprocess([ss, "-xpn"], timeout=30, tag="ss") if ss is not None else None
    if result is None or result.returncode != 0:
        return {}
    owners: dict[str, int] = {}
    pairs: list[tuple[str, str]] = []
    for line in result.stdout.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 8 or fields[0] != "u_str":
            continue
        local, peer = fields[5], fields[7]
        pairs.append((local, peer))
        if match := re.search(r"pid=(\d+)", line):
            owners[local] = int(match.group(1))
    return {local: owners[peer] for local, peer in pairs if peer in owners}


def _process_clients() -> tuple[Client, ...]:
    clients = []
    for process in codex_processes.codex_processes():
        # `codex-medium`などのラッパーは実体の`codex`を子として起動し、デスクトップアプリの
        # `codex-windows-sandbox-service`は接続しないため、実体の実行名だけを数える。 pyfltr: allow-comment(外部制約)
        if process.role != "session" or process.label.split(" ", 1)[0].lower() not in _CLIENT_EXECUTABLES:
            continue
        try:
            arguments = psutil.Process(process.pid).cmdline()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            arguments = []
        if arguments and not _may_connect(arguments):
            continue
        clients.append(Client(process.pid, process.label))
    return tuple(clients)


def _may_connect(arguments: list[str]) -> bool:
    rest = arguments[1:]
    if rest and "@openai/codex" in rest[0].replace("\\", "/").lower():
        rest = rest[1:]
    if "--no-daemon" in rest:
        return False
    # dotfilesの起動管理のTUIは中継（ws://127.0.0.1）へ接続し、中継が起動する`app-server proxy`が
    # デーモンへ接続するため、unix以外への`--remote`を数えるとプロキシと二重になる。 pyfltr: allow-comment(判断の理由)
    for index, value in enumerate(rest):
        target = rest[index + 1] if value == "--remote" and index + 1 < len(rest) else value.removeprefix("--remote=")
        if (value == "--remote" or value.startswith("--remote=")) and not target.startswith("unix:"):
            return False
    subcommand = next((value for value in rest if not value.startswith("-")), None)
    if subcommand == "app-server":
        return "proxy" in rest
    return subcommand not in _NON_CLIENT_SUBCOMMANDS


def _label(pid: int) -> str:
    try:
        process = psutil.Process(pid)
        arguments = process.cmdline()
        name = process.name()
    except psutil.Error:
        return f"pid {pid}"
    shown = " ".join(argument for argument in arguments[1:3] if not os.path.isabs(argument))
    return f"{name} {shown}".strip()


def describe(judgement: Judgement) -> list[str]:
    lines = []
    if judgement.daemon_pid is not None:
        lines.append(f"対象デーモン: pid {judgement.daemon_pid}（判定の手段: {judgement.method or '—'}）")
    for client in judgement.clients:
        who = f"pid {client.pid} {client.label}" if client.pid is not None else "接続相手を特定できない"
        if client.executor:
            thread = f"thread {judgement.executor_thread}" if judgement.executor_thread else "スレッドは不明"
            lines.append(f"接続（実行元）: このデーモン上のCodexの会話（{thread}）。接続の1件を実行元とみなす: {who}")
        else:
            lines.append(f"接続: {who}")
    lines.extend(f"作業中の会話: {thread}" for thread in judgement.threads)
    if judgement.verdict == "not-running":
        lines.append("判定: 管理デーモンは稼働していない。再起動は不要（次に起動するCodexが更新後のプラグインを読む）。")
    elif judgement.verdict == "no-clients":
        lines.append("判定: 接続中のクライアントも実行中のターンも無い。再起動できる。")
    elif judgement.verdict == "executor-only":
        lines.append(
            "判定: 接続は実行元の会話だけ。この会話から再起動すると実行元の接続を切断するため再起動しない。"
            "次の操作: Codex以外の実行元（Claude Codeの担当やsshの操作）から再実行するか、この会話の終了後に再判定する。"
        )
    elif judgement.verdict == "clients":
        lines.append("判定: 実行元以外の接続がある。再起動を延期する。次の操作: 上の接続元の会話が終了した後に再判定する。")
    elif judgement.verdict == "working":
        lines.append(
            "判定: 接続は無いが、作業が続いているか状態を確かめられない会話がある。再起動を延期する。"
            "次の操作: 上の会話の作業が終わった後に再判定する。"
        )
    else:
        lines.append(
            f"判定: 再起動してよいと確定できない（{judgement.reason}）。再起動を延期する。"
            "次の操作: 理由を解消した後に再判定する。"
        )
    return lines
