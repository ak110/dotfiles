from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Iterator, Mapping
from typing import Any

from agent_toolkit._agents_server import service_forward_delivery, service_rpc, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import (
    delegated_session,
    file_lock,
    plugin_environment,
    process_loop_migration,
    runtime_environment,
    service_distribution,
    windows_job,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import read_diagnostic_tail
from agent_toolkit._common.next_action import report, with_next_action
from agent_toolkit._common.service_code_identity import code_digest
lazy from agent_toolkit._agents_server import service_migration


def _add_service_diagnostic(error: Exception, directory: pathlib.Path, generation: str) -> None:
    """起動・ready・接続の失敗に、同じ世代の診断末尾を一度だけ添える。"""
    path = directory / f"{generation}.stderr.log"
    label = f"管理サービスの診断: {path}"
    if any(note.startswith(label) for note in getattr(error, "__notes__", ())):
        return
    try:
        with path.open("rb") as stream:
            excerpt = read_diagnostic_tail(stream, limit=65536)
        limit = "（末尾65536バイト以内。先頭を省略）" if excerpt.omitted else ""
        if excerpt.text:
            detail = excerpt.text
        elif excerpt.source_bytes:
            detail = "転載できる本文がありません。ログ全体は上記のパスで確認してください。"
        else:
            detail = "診断本文は空です。"
        error.add_note(f"{label}{limit}\n{detail}")
    except OSError as failure:
        error.add_note(f"{label}（取得失敗: {failure}）")


DEFER_PUBLISH_ENV = "AGENT_TOOLKIT_DEFER_SERVICE_PUBLISH"


INHERITED_JOB_WARNING = with_next_action(
    "起動元のWindows Jobは離脱を許可していません。起動元のJobの制限を継承して管理サービスを起動しました。"
    "そのJob終了後のサービス生存は保証しません。",
    next_action=(
        "Claude/Codexを起動した端末・IDE・サービスのJob離脱可否を、その起動元の管理者へ確認してください。"
        "確認できない場合は、起動元とこの診断を添えてagent-toolkitの管理者へ問い合わせてください。"
    ),
)


_STALL_SECONDS = 10.0
_PROBE_SECONDS = 10.0


_IDENTITY_INDEX = pathlib.PurePath("code-identity", "index.json")
_IDENTITY_INDEX_VERSION = 1
_IDENTITY_INDEX_ENTRIES = 32
_RECENT_NS = 2_000_000_000
"""これより新しい更新時刻のモジュールがある間は、世代を索引へ保存しない（ナノ秒）。"""


def plugin_version(root: pathlib.Path) -> str:
    return json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]


def code_identity(root: pathlib.Path, directory: pathlib.Path) -> tuple[str, str]:
    version = plugin_version(root)
    modules = sorted(_modules(str(root / "agent_toolkit")))
    fingerprint = hashlib.sha256(json.dumps([str(root), version, modules]).encode("utf-8")).hexdigest()
    index = directory / _IDENTITY_INDEX
    saved = _saved_identities(index)
    if (generation := saved.get(fingerprint)) is not None:
        return generation, version

    generation = _code_digest(root, version, sorted(pathlib.Path(path) for path, _identity in modules))
    recent = time.time_ns() - _RECENT_NS
    if all(identity[1] < recent for _path, identity in modules):
        saved.pop(fingerprint, None)
        saved[fingerprint] = generation
        entries = dict(list(saved.items())[-_IDENTITY_INDEX_ENTRIES:])

        with contextlib.suppress(OSError):
            atomic_write(index, json.dumps({"version": _IDENTITY_INDEX_VERSION, "entries": entries}))
    return generation, version


def _modules(directory: str) -> Iterator[tuple[str, list[int]]]:
    with os.scandir(directory) as listed:
        entries = list(listed)
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            yield from _modules(entry.path)
        elif os.path.normcase(entry.name).endswith(".py") and not entry.name.endswith("_test.py"):
            metadata = entry.stat()
            yield entry.path, [metadata.st_ino, metadata.st_mtime_ns, metadata.st_size]


def _code_digest(root: pathlib.Path, version: str, paths: list[pathlib.Path]) -> str:
    return code_digest(version, ((path.relative_to(root), path.read_bytes()) for path in paths))


def _saved_identities(path: pathlib.Path) -> dict[str, str]:
    try:
        payload = json.loads(path.read_bytes())
    except OSError, ValueError:
        return {}
    if (
        not isinstance(payload, dict)
        or payload.get("version") != _IDENTITY_INDEX_VERSION
        or not isinstance(payload.get("entries"), dict)
    ):
        return {}
    return {key: value for key, value in payload["entries"].items() if isinstance(value, str)}


def _launch_service(
    command: list[str], attempts: list[dict[str, Any]], *, stderr: Any, cwd: pathlib.Path, env: dict[str, str]
) -> subprocess.Popen[Any]:
    """起動元からの分離を強い指定から順に試し、起動元に拒否された指定だけを次の指定へ替えて管理サービスを起動する。

    離脱を許さないJobは、離脱を指定した起動をアクセス拒否で拒む。実行ファイルへの権限不足も同じ拒否になるため、
    指定を替えた起動が成功した場合だけ、Jobによる拒否として診断へ残す。
    """
    refused = False
    for index, flags in enumerate(attempts):
        try:
            process = subprocess.Popen(  # pylint: disable=consider-using-with
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr, cwd=cwd, env=env, **flags
            )
        except OSError as error:
            if isinstance(error, PermissionError) and index + 1 < len(attempts):
                refused = True
                continue
            error.add_note(f"管理サービス起動: executable={command[0]} cwd={cwd} flags={flags}")
            raise
        if refused:
            print(INHERITED_JOB_WARNING, file=sys.stderr)
            stderr.write((INHERITED_JOB_WARNING + "\n").encode("utf-8"))
            stderr.flush()
        return process
    raise ValueError("管理サービスの起動指定がありません")


def ensure_service(
    caller: runtime_environment.CallerContext,
    root: pathlib.Path,
    *,
    python: pathlib.Path | None = None,
    unavailable_process: str | None = None,
) -> dict[str, Any]:
    """起動を世代ごとに合流し、MCPの通常導入経路だけでreadyへ到達させる。

    呼出元の環境が`DEFER_PUBLISH_ENV`を指定していれば、readyの世代を受付先として公開せずに返す。
    """
    publish = caller.environment.get(DEFER_PUBLISH_ENV) != "1"
    caller = service_transport.plugin_caller(caller, root)
    for_update = (
        not publish
        and caller.environment.get(service_distribution.UPDATE_ENV) == "1"
        and not caller.environment.get(service_distribution.SCOPE_ENV)
    )
    directory = service_transport.namespace(caller)
    source = root
    requested, version = code_identity(source, directory)
    registry = GenerationRegistry(directory)
    # pyfltr: allow-comment 接続口の閉鎖で起動をやり直す時は、取得済みのrootから退役したコードを再予約しない。
    if for_update:
        target = registry.reserve(requested, source, version, for_update=True)
    else:
        target = (registry.current() if unavailable_process is not None else None) or registry.reserve(
            requested, source, version
        )
    generation = target["generation"]
    if for_update and generation != requested:
        raise ValueError(f"指定版とは別の世代が受付中のため起動確認できません: requested={requested} current={generation}")
    with (directory / "startup.lock").open("a+", encoding="utf-8") as handle:
        file_lock.acquire_lock(handle)
        try:
            deadline = time.monotonic() + _PROBE_SECONDS
            while True:
                current = registry.current()
                if current is not None and current["epoch"] >= target["epoch"]:
                    if for_update and current["generation"] != requested:
                        raise ValueError(
                            f"起動確認中に受付が切り替わりました: requested={requested} current={current['generation']}"
                        )
                    target = current
                    generation = current["generation"]
                root = pathlib.Path(target["root"])
                ready = directory / f"{generation}.json"
                try:
                    record = json.loads(ready.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    exited = None
                    break
                exited = record["process"]
                if not service_transport.process_alive(exited):
                    break
                if exited != unavailable_process:
                    return _publish_or_keep_current(registry, record) if publish else record
                if time.monotonic() >= deadline:
                    raise TimeoutError("接続を受け付けない管理サービスの終了を確認できません")
                time.sleep(0.05)
            if generation == requested:
                root = source
            python = plugin_environment.prepared_python(root, caller.environment) or python or pathlib.Path(sys.executable)
            env = {
                key: value
                for key, value in caller.environment.items()
                if key
                in {
                    "PATH",
                    "PATHEXT",
                    "HOME",
                    "USERPROFILE",
                    "LOCALAPPDATA",
                    "APPDATA",
                    "SYSTEMROOT",
                    "WINDIR",
                    "TEMP",
                    "TMP",
                    "TMPDIR",
                    "XDG_STATE_HOME",
                    "XDG_CONFIG_HOME",
                    "XDG_CACHE_HOME",
                    "XDG_DATA_HOME",
                    plugin_environment.RUNTIME_DATA_ENV,
                    "CLAUDE_PLUGIN_DATA",
                    "PLUGIN_DATA",
                }
            }
            if publish:
                env[service_transport.AUTO_PUBLISH_ENV] = "1"
            command = [
                str(python or sys.executable),
                str(root / "scripts" / "launch.py"),
                "--project",
                str(root),
                "--agents-service",
                "agent_toolkit/_agents_server/service.py",
                str(directory),
                generation,
            ]
            attempts: list[dict[str, Any]] = [{"start_new_session": True}]
            with contextlib.ExitStack() as startup:
                job = None
                if os.name == "nt":
                    # 成功後のserviceは転送側から独立する。準備失敗時だけ全所属を回収する。
                    job = startup.enter_context(windows_job.WindowsJob(kill_on_close=False))
                    detached = windows_job.HIDDEN_DETACHED_CREATIONFLAGS | windows_job.CREATE_SUSPENDED

                    attempts = [
                        {"creationflags": detached | windows_job.CREATE_BREAKAWAY_FROM_JOB},
                        {"creationflags": detached},
                    ]
                stderr = startup.enter_context((directory / f"{generation}.stderr.log").open("wb"))

                process = _launch_service(command, attempts, stderr=stderr, cwd=root, env=env)
                try:
                    if job is not None:
                        native_process: Any = process
                        # Windows版Popenが生成時に保持する元handleを使う。POSIX側の型推論には存在しない。
                        job.assign_suspended(
                            int(native_process._handle),  # pylint: disable=no-member,protected-access
                            process.pid,
                        )
                    deadline = time.monotonic() + 30.0
                    while True:
                        record = json.loads(ready.read_text(encoding="utf-8")) if ready.exists() else None
                        # サービスは受付を始めてから自身の記録を置く。その間に前回の記録で接続すると、
                        # 新しいサービスへ前回の起動単位を期待して認証が失敗する。
                        if record is not None and record["process"] != exited:
                            try:
                                # Windowsのvenv launcherのPIDと実行本体のPIDは別になる。
                                # readyは自己申告だけで受理せず、OSのpeer identityで確かめる。
                                with service_transport.connect(record["endpoint"], record["process"]) as peer:
                                    service_transport.send(peer, {"kind": "rpc", "operation": "ping", "arguments": {}})
                                    if not peer.poll(1):
                                        raise TimeoutError("管理サービスのpingが未完了")
                                    response = service_transport.receive(peer)
                                if response != {"result": {"generation": generation}}:
                                    raise ValueError("管理サービスの世代が不正")
                            except FileNotFoundError, ConnectionRefusedError, TimeoutError:
                                # 受付を始めた直後のサービスは最初の応答が遅れることがある。readyの期限まで確かめ直す。
                                pass
                            else:
                                break
                        if process.poll() is not None:
                            raise RuntimeError(f"管理サービスの起動に失敗: exit={process.returncode}")
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"管理サービスのreadyを確認できません。診断: {stderr.name}")
                        time.sleep(0.05)
                except BaseException:
                    if job is not None:
                        try:
                            job.terminate()
                        finally:
                            # Job所属の前に失敗した停止中のrootも、保持している元handleで回収する。
                            if process.poll() is None:
                                process.kill()
                            process.wait(timeout=5)
                    else:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGTERM)
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            with contextlib.suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
                    raise
                threading.Thread(target=process.wait, name="agents-service-reaper", daemon=True).start()
                return _publish_or_keep_current(registry, record) if publish else record
        except Exception as error:
            _add_service_diagnostic(error, directory, generation)
            raise
        finally:
            file_lock.release_lock(handle)


def _publish_or_keep_current(registry: GenerationRegistry, record: dict[str, Any]) -> dict[str, Any]:
    """候補を公開し、旧世代の引継ぎ準備が成立しなければ応答する現行の受付先へ接続を続ける。  pyfltr: allow-comment

    公開を見送った候補は受付先にならず、旧世代が書き込みの所有を保つため、現行の受付先へつないでも二重の書き込みは起きない。
    現行の受付先も応答しなければ、見送りの理由と次の操作を呼出元へ返す。
    """
    try:
        return service_rpc.request_sync(record, "publish", {})
    except service_rpc.HandoverDeferred as deferred:
        current = registry.current()
        if current is None or current["generation"] == record["generation"]:
            raise
        try:
            service_rpc.request_sync(current, "ping", {}, timeout=_PROBE_SECONDS)
        except Exception as error:
            deferred.add_note(f"現行の受付先も応答しません: generation={current['generation']} {type(error).__name__}: {error}")
            raise deferred from error
        print(f"{deferred} 現行の受付先（generation={current['generation']}）へ接続を続けます。", file=sys.stderr)
        return current


def publish_service(
    caller: runtime_environment.CallerContext,
    root: pathlib.Path,
    *,
    timeout: float,
    approved: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """公開を保留して起動した候補の世代が生存していれば受付先として公開し、公開後の受付先を返す。

    候補の起動と接続確認に使った子プロセスの終了後に呼び出す。候補が終了していれば公開せず、受付先を変更しない。
    公開の要求の途中か直後に候補が終了していれば、生存する世代へ受付を戻してから失敗を送出する。
    """
    if approved is not None and (
        caller.environment.get(service_distribution.UPDATE_ENV) != "1"
        or caller.environment.get(service_distribution.SCOPE_ENV)
        or service_distribution.identity(root) != approved
    ):
        raise ValueError("起動確認した通常の配布物と公開対象が一致しないため公開しません")
    directory = service_transport.namespace(service_transport.plugin_caller(caller, root))
    generation, version = code_identity(root, directory)
    registry = GenerationRegistry(directory)
    if approved is None:
        generation = registry.reserve(generation, root, version)["generation"]
    try:
        try:
            record = service_rpc.discovery(directory, generation)
        except FileNotFoundError as error:
            raise RuntimeError(f"候補の世代が起動していないため公開しません: generation={generation}") from error
        if not service_transport.process_alive(record["process"]):
            raise RuntimeError(
                f"候補の世代が起動確認の終了後に生存していないため公開しません: "
                f"generation={generation} process={record['process']}"
            )
        try:
            accepted = service_rpc.request_sync(record, "publish", {}, timeout=timeout)
        except Exception:
            registry.restore()
            raise
        if not service_transport.process_alive(accepted["process"]):
            restored = registry.restore()
            raise RuntimeError(
                f"公開した受付先の世代が終了しました: generation={accepted['generation']} process={accepted['process']} "
                f"現在の受付先={None if restored is None else restored['generation']}"
            )
        if approved is not None:
            current = registry.current()
            if (
                accepted["generation"] != generation
                or accepted["process"] != record["process"]
                or current is None
                or current["generation"] != generation
                or current["process"] != record["process"]
                or current["version"] != version
                or service_distribution.identity(pathlib.Path(current["root"]))[1] != approved[1]
            ):
                raise ValueError(
                    f"指定版の受付を確認できません: requested={generation} accepted={accepted['generation']} "
                    f"current={None if current is None else current['generation']}"
                )
            service_distribution.publish(directory, approved)
        return accepted
    except Exception as error:
        _add_service_diagnostic(error, directory, generation)
        raise


def _probe(target: dict) -> str | None:
    return service_forward_delivery.probe(target, _PROBE_SECONDS)


class _StartupDiscovery:
    def __init__(self, caller: runtime_environment.CallerContext, root: pathlib.Path, python: pathlib.Path) -> None:
        self._caller = caller
        self._root = root
        self._python = python
        self._process: subprocess.Popen[bytes] | None = None
        self._io = threading.Lock()

    def start(self) -> bool:
        if self._process is None:
            try:
                self._process = subprocess.Popen(  # pylint: disable=consider-using-with
                    [str(self._python), "-m", "agent_toolkit._agents_server.mcp_discovery"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    cwd=self._root,
                    env=plugin_environment.direct_environment(self._root, self._caller.environment),
                )
            except OSError:
                return False
        return True

    def exchange(self, message: dict) -> dict | None:
        with self._io:
            process = self._process
            assert process is not None and process.stdin is not None and process.stdout is not None
            try:
                process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
                process.stdin.flush()
                if "id" not in message:
                    return {}
                response = json.loads(process.stdout.readline())
            except OSError, ValueError:
                return None
            return response if isinstance(response, dict) and response.get("id") == message["id"] else None

    def stop_discovery(self) -> None:
        process = self._process
        if process is not None:
            # pyfltr: allow-comment readyの到着時はローカル応答を待たず、進行中の読取を解いて要求を管理サービスへ渡す。
            process.kill()
            with self._io, contextlib.suppress(BrokenPipeError), process:
                pass


class _HandshakeInterrupted(ConnectionError):
    pass


class _Forwarder:
    def __init__(self, caller: runtime_environment.CallerContext) -> None:
        self.caller = caller
        self.migration = process_loop_migration.from_caller(caller)
        self._migration_inflight: set[str | int] = set()
        self.condition = threading.Condition()
        self.peer: Any = None
        self.pending: dict[str | int, str] = {}
        self.initialize: dict | None = None
        self._pending_initialization: dict[str | int, dict] = {}
        self.initialized = False
        self.input_closed = False
        self.closed = False
        self.failure: Exception | None = None
        self.progress = 0
        self.target: dict | None = None
        self.sent_at: dict[str | int, float] = {}
        self.delivery_deadlines: dict[str | int, service_forward_delivery.DeliveryDeadline] = {}
        self._peer_health = service_forward_delivery.PeerHealth()
        self.abandoned: set[str | int] = set()
        self.startup_messages: list[tuple[dict, bool]] | None = None
        self.discovery: _StartupDiscovery | None = None
        self._discovery_initialized = False
        self._discovery_listed = False
        self.local_replies: set[str | int] = set()
        self._flushing = False
        self._send_lock = threading.Lock()
        self._output_lock = threading.Lock()
        self._stdin = os.dup(0)
        self.reader = threading.Thread(target=self._read_input, daemon=True)
        self.watchdog = threading.Thread(target=self._watch, daemon=True)

    def output(self, message: dict) -> None:
        with self._output_lock:
            self._write_output(message)

    @staticmethod
    def _write_output(message: dict) -> None:
        frame = memoryview(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
        # pyfltr: allow-comment パイプ待ちのデーモンスレッドに、終了処理が必要とするstdoutのバッファロックを持たせない。
        while frame:
            written = os.write(1, frame)
            if not written:
                raise OSError("MCP応答をstdoutに書き込めません")
            frame = frame[written:]

    def _watch(self) -> None:
        """接続先世代が停止・凍結した間の要求を、無期限に待たせず配送未確定として返す。

        2026-11-17、接続先の旧世代が停止した間のshow・killがMCP応答を返さず、呼出側が待ち続けた。
        """
        while True:
            with self.condition:
                self.condition.wait(_STALL_SECONDS / 2)
                if self.closed or self.input_closed:
                    return
                now = time.monotonic()
                stale = [
                    key
                    for key, sent in self.sent_at.items()
                    if now - sent >= _STALL_SECONDS
                    and ((deadline := self.delivery_deadlines.get(key)) is None or now >= deadline.probe_at)
                ]
                target, peer, health = self.target, self.peer, self._peer_health
            if not stale or target is None:
                continue
            started_at = time.monotonic()
            error = _probe(target)
            if peer is not None:
                health.observe(started_at, error is None)
            if error is None:
                continue
            with self.condition:
                if self.peer is not peer or self._peer_health is not health:
                    continue
                expired = [(key, item) for key, item in self.delivery_deadlines.items() if item.at <= time.monotonic()]
                abandoned = [
                    (key, self.pending.pop(key)) for key in stale if key in self.pending and key not in self.delivery_deadlines
                ]
                for identifier, _method in abandoned:
                    self.sent_at.pop(identifier, None)
                    self._pending_initialization.pop(identifier, None)
                    self.abandoned.add(identifier)
            for identifier, deadline in expired:
                self._expire_delivery(identifier, deadline)
            for identifier, method in abandoned:
                self.output(service_forward_delivery.stalled_response(identifier, method, target, error, _STALL_SECONDS))

    def _expire_delivery(self, identifier: str | int, deadline: service_forward_delivery.DeliveryDeadline) -> None:
        with self.condition:
            if (
                self.closed
                or self.input_closed
                or self.peer is None
                or self.delivery_deadlines.get(identifier) is not deadline
                or not deadline.requires_fallback()
            ):
                return
            self.delivery_deadlines.pop(identifier)
            self.pending.pop(identifier, None)
            self.sent_at.pop(identifier, None)
            self.abandoned.add(identifier)
        self.output(service_forward_delivery.uncertain_reply(identifier))

    def _clear_delivery_deadlines(self) -> None:
        for deadline in self.delivery_deadlines.values():
            deadline.cancel()
        self.delivery_deadlines.clear()

    def take_unresolved(self) -> tuple[tuple[str | int, str], ...]:
        with self.condition:
            unresolved = tuple(self.pending.items())
            self.pending.clear()
            self.sent_at.clear()
            self._clear_delivery_deadlines()
            self.abandoned.clear()
            self.local_replies.clear()
            return unresolved

    def _read_input(self) -> None:
        buffered = b""
        try:
            while chunk := os.read(self._stdin, 65536):
                buffered += chunk
                while b"\n" in buffered:
                    line, buffered = buffered.split(b"\n", 1)
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        raise ValueError("MCPメッセージはJSON objectで指定する")
                    self._dispatch(message)
                    if self.closed:
                        return
            if buffered.strip():
                raise ValueError("MCPの最終メッセージが改行で終了していません")
        except Exception as error:
            self.failure = error
        finally:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or (not self.startup_messages and not self._flushing))
                self.input_closed = True
                peer = self.peer
                self.peer = None
                self.condition.notify_all()
            if peer is not None:
                service_transport.disconnect(peer)

    def _dispatch(self, message: dict) -> None:
        method = message.get("method")
        send_now = False
        with self.condition:
            if self.closed:
                return
            discovery = None
            unsupported = (
                self.startup_messages is not None and method == "server/discover" and type(message.get("id")) in (str, int)
            )
            if unsupported:
                pass
            elif self.startup_messages is not None:
                # pyfltr: allow-comment ローカル交換中に準備が終わっても、転送または失敗応答の対象から漏らさない。
                self.startup_messages.append((message, False))
                discovery = self.discovery
                local = (method in ("initialize", "tools/list") and type(message.get("id")) in (str, int)) or (
                    method == "notifications/initialized" and "id" not in message and self._discovery_initialized
                )
                if not (local and discovery is not None and discovery.start()):
                    return
            else:
                self.condition.wait_for(lambda: self.closed or not self._flushing)
                if self.closed or self._start_legacy_request(message):
                    return
                send_now = True
        if send_now:
            self._send(message)
            return
        if unsupported:
            # pyfltr: allow-comment 準備中のローカル応答は旧時代のinitializeだけなので、discoverも旧時代の接続として拒否する。
            self.output({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Method not found"}})
            return
        assert discovery is not None
        response = discovery.exchange(message)
        if not response:
            return
        # pyfltr: allow-comment 確定したローカル応答を通知や失敗応答より先に出力する。
        with self._output_lock:
            with self.condition:
                if self.closed or self.startup_messages is None:
                    return
                if method == "initialize" and "result" in response:
                    self._discovery_initialized = True
                    self.startup_messages[-1] = (message, True)
                else:
                    self.startup_messages.pop()
                    if method == "tools/list":
                        self._discovery_listed = True
            self._write_output(response)

    def _start_legacy_request(self, message: dict) -> bool:
        identifier = message.get("id")
        params = message.get("params")
        if (
            self.closed
            or self.migration is None
            or message.get("method") != "tools/call"
            or not isinstance(identifier, (str, int))
            or isinstance(identifier, bool)
            or not isinstance(params, dict)
            or not isinstance(arguments := params.get("arguments"), dict)
        ):
            return False
        meta = params.get("_meta")
        if meta is not None and not isinstance(meta, dict):
            return False
        conversation = meta.get("threadId") if meta is not None else None
        if not self.migration.routes(params.get("name"), arguments.get("session_id"), conversation, self.caller.environment):
            return False
        if identifier not in self._migration_inflight:
            self._migration_inflight.add(identifier)
            legacy = self.migration.legacy_caller(self.caller)
            threading.Thread(target=self._reply_from_legacy, args=(identifier, legacy, message), daemon=True).start()
        return True

    def _reply_from_legacy(self, identifier: str | int, caller: runtime_environment.CallerContext, message: dict) -> None:
        try:
            response = service_migration.reply(caller, message)
            with self.condition:
                if self.closed or self.input_closed:
                    return
            self.output(response)
        finally:
            with self.condition:
                self._migration_inflight.discard(identifier)

    def _send(self, message: dict, *, already_replied: bool = False) -> None:
        # pyfltr: allow-comment 送信が止まっても受信側は期限と応答を確定できる。書込みの直列化は状態ロックから分ける。
        with self.condition:
            peer = self._prepare_send(message, already_replied)
        if peer is None:
            return
        with self._send_lock:
            with self.condition:
                if self.closed or self.peer is not peer:
                    return
            try:
                service_transport.send(peer, message)
            except OSError:
                with self.condition:
                    if self.peer is peer:
                        self.peer = None

    def _prepare_send(self, message: dict, already_replied: bool) -> Any:
        self.condition.wait_for(lambda: self.peer is not None or self.closed)
        if self.closed:
            return None
        method = message.get("method")
        if method == "initialize" and "id" in message:
            self._pending_initialization[message["id"]] = message
        elif method == "notifications/initialized":
            self.initialized = True
        if isinstance(method, str) and "id" in message:
            if already_replied:
                self.local_replies.add(message["id"])
            else:
                self.pending[message["id"]] = method
                self.sent_at[message["id"]] = time.monotonic()
                if self.target is not None and (timeout := service_forward_delivery.wait_seconds(message)) is not None:
                    identifier = message["id"]
                    deadline = service_forward_delivery.DeliveryDeadline(
                        identifier, timeout, self.target, _PROBE_SECONDS, self._peer_health, self._expire_delivery
                    )
                    self.delivery_deadlines[identifier] = deadline
                    deadline.start()
        return self.peer

    def _flush_startup(self, messages: list[tuple[dict, bool]]) -> None:
        try:
            for message, already_replied in messages:
                with self.condition:
                    if not already_replied and self._start_legacy_request(message):
                        continue
                self._send(message, already_replied=already_replied)
        finally:
            with self.condition:
                self._flushing = False
                self.condition.notify_all()

    def fail_startup(self) -> None:
        with self.condition:
            startup = self.startup_messages
            self.startup_messages = None
        if startup is None:
            return
        with self._output_lock:
            for message, already_replied in startup:
                if not already_replied and "id" in message and isinstance(method := message.get("method"), str):
                    self._write_output(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "error": {
                                "code": -32000,
                                "message": f"管理サービスの準備に失敗したため、{method} は未送信です。実行していません。",
                            },
                        }
                    )

    def attach(self, peer: Any) -> bool:
        try:
            service_transport.send(
                peer,
                {
                    "environment": dict(self.caller.environment),
                    "cwd": str(self.caller.cwd),
                    "connection_id": self.caller.connection_id,
                    "parent_settings": self.caller.parent_settings,
                    "forwarder_protocol": 1,
                },
            )
            ready = peer.poll(30) and service_transport.receive(peer) == {"ready": True, "protocol": 1}
        except (EOFError, ConnectionError) as error:
            raise _HandshakeInterrupted("管理サービスの接続準備中に切断されました") from error
        if not ready:
            raise RuntimeError("管理サービスの接続準備が不正です")
        with self.condition:
            startup = self.startup_messages
            self.startup_messages = None
            listed_locally = startup is not None and self._discovery_listed
            if startup is not None:
                self._flushing = bool(startup)
            if self.discovery is not None:
                self.discovery.stop_discovery()
                self.discovery = None
        reinitialized = self.initialize is not None
        if self.initialize is not None:
            message = {**self.initialize, "id": "reconnect-" + uuid.uuid4().hex}
            service_transport.send(peer, message)
            if not peer.poll(30):
                raise TimeoutError("接続切替先のMCP初期化が未完了です")
            response = service_transport.receive(peer)
            if response.get("id") != message["id"] or "error" in response:
                raise RuntimeError("接続切替先のMCP初期化に失敗しました")
            if self.initialized:
                service_transport.send(peer, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        with self.condition:
            if self.input_closed:
                return False
            self.peer = peer
            if startup:
                # pyfltr: allow-comment 送信が完了する前でも応答を読み取れるよう、保留分は受信ループと並行して送る。
                threading.Thread(target=self._flush_startup, args=(startup,), daemon=True).start()
            self.condition.notify_all()
        if reinitialized or listed_locally:
            self._notify_tools_changed()
        return True

    def _notify_tools_changed(self) -> None:
        self.output({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    def receive(self, peer: Any) -> None:
        while True:
            message = service_transport.receive(peer)
            if message.get("kind") == "redirect":
                with self.condition:
                    self.peer = None
                with self._send_lock:
                    service_transport.send(peer, {"kind": "redirect_ack"})
                continue
            if "method" not in message and "id" in message:
                with self.condition:
                    self.pending.pop(message["id"], None)
                    self.sent_at.pop(message["id"], None)
                    self.progress += 1
                    initialize = self._pending_initialization.pop(message["id"], None)
                    if message["id"] in self.abandoned:
                        self.abandoned.discard(message["id"])
                        continue
                    if initialize is not None and "result" in message and "error" not in message:
                        self.initialize = initialize
                    if message["id"] in self.local_replies:
                        self.local_replies.discard(message["id"])
                        continue
                    if (deadline := self.delivery_deadlines.pop(message["id"], None)) is not None:
                        deadline.cancel()
                        if time.monotonic() >= deadline.at and deadline.requires_fallback():
                            message = service_forward_delivery.uncertain_reply(message["id"])
            self.output(message)

    def detach(self, peer: Any) -> None:
        service_transport.disconnect(peer)
        with self.condition:
            self.peer = None
            self._peer_health = service_forward_delivery.PeerHealth()
            self._pending_initialization.clear()

    def close(self) -> None:
        with self.condition:
            if self.closed:
                return
            self.closed = True
            self._clear_delivery_deadlines()
            if self.discovery is not None:
                self.discovery.stop_discovery()
                self.discovery = None
            peer = self.peer
            self.peer = None
            self.condition.notify_all()
        if peer is not None:
            service_transport.disconnect(peer)
        os.close(self._stdin)
        if self.input_closed:
            self.reader.join(timeout=5)


def forward(
    *,
    root: pathlib.Path | None = None,
    python: pathlib.Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> int:
    root = root or pathlib.Path(__file__).resolve().parents[2]
    # 管理サービスでバージョンの差を判定するため、接続元CLIの配布物で継承値を上書きする。  # pyfltr: allow-comment
    caller = runtime_environment.CallerContext(
        {
            **(os.environ if environment is None else environment),
            delegated_session.CALLER_PLUGIN_ROOT_ENV: str(root),
        },
        pathlib.Path.cwd(),
        connection_id="mcp-" + uuid.uuid4().hex,
        parent_settings=_parent_settings(),
    )
    caller = service_transport.plugin_caller(caller, root)
    bridge = _Forwarder(caller)
    registry = GenerationRegistry(service_transport.namespace(caller))
    previous_reconnect = None
    previous_progress = -1
    retried_before_attach = False
    received_signal = 0
    target = None

    def stop_forwarder(signum: int, _frame: Any) -> None:
        nonlocal received_signal
        received_signal = signum
        raise KeyboardInterrupt

    signals = (signal.SIGINT,) if os.name == "nt" else (signal.SIGINT, signal.SIGTERM)
    previous_handlers = {signum: signal.signal(signum, stop_forwarder) for signum in signals}
    try:
        try:
            # pyfltr: allow-comment 更新確認では従来どおり、管理サービス自身の初期化・ツール一覧を確かめる。
            warmup = caller.environment.get(DEFER_PUBLISH_ENV) == "1"
            if not warmup:
                bridge.startup_messages = []
                bridge.discovery = _StartupDiscovery(caller, root, python or pathlib.Path(sys.executable))
                bridge.reader.start()
            target = ensure_service(caller, root, python=python)
            if warmup:
                bridge.reader.start()
            bridge.watchdog.start()
            while True:
                with bridge.condition:
                    bridge.target = target
                try:
                    with service_transport.connect(target["endpoint"], target["process"]) as peer:
                        try:
                            if not bridge.attach(peer):
                                return 0 if bridge.failure is None else 1
                            retried_before_attach = False
                            with contextlib.suppress(EOFError, OSError):
                                bridge.receive(peer)
                        finally:
                            bridge.detach(peer)
                except (FileNotFoundError, ConnectionRefusedError, _HandshakeInterrupted) as error:
                    if retried_before_attach or bridge.input_closed:
                        raise
                    retried_before_attach = True
                    target = ensure_service(
                        caller,
                        pathlib.Path(target.get("root", root)),
                        python=python,
                        unavailable_process=None if isinstance(error, _HandshakeInterrupted) else target["process"],
                    )
                    continue
                except (EOFError, ConnectionError) as error:
                    current = registry.current()
                    if current is None or current["process"] == target["process"]:
                        error.add_note(
                            f"接続準備失敗時の世代: target={target['generation']} process={target['process']} "
                            f"current={None if current is None else current['generation']}"
                        )
                        raise
                if bridge.input_closed:
                    if bridge.failure is not None:
                        raise bridge.failure
                    return 0
                unresolved = bridge.take_unresolved()

                if unresolved:
                    for identifier, method in unresolved:
                        bridge.output(
                            {
                                "jsonrpc": "2.0",
                                "id": identifier,
                                "error": {
                                    "code": -32000,
                                    "message": (
                                        f"{method}の成否を確定できません。再送せず、showと既存記録で状態を確認してください。"
                                    ),
                                },
                            }
                        )
                current = registry.current()
                if current is None or (
                    previous_reconnect == target["process"] == current["process"] and previous_progress == bridge.progress
                ):
                    raise RuntimeError("管理サービスの接続が応答の無いまま繰り返し終了しました")
                previous_reconnect = target["process"]
                previous_progress = bridge.progress
                # pyfltr: allow-comment 公開先へ直接つなぐ。配布ルートから再計算すると退役済みの旧コードを再予約する。
                target = current
        except Exception as error:
            with contextlib.suppress(OSError):
                bridge.fail_startup()
            if not isinstance(error, (EOFError, OSError, ValueError, RuntimeError)):
                raise
            if target is not None:
                _add_service_diagnostic(error, registry.directory, target["generation"])
            traceback.print_exc()
            report(
                str(error),
                next_action="状態と起動診断を確認し、未確定の操作は再送せず既存登録簿・物理記録で確認してください。",
            )
            return 1
    except KeyboardInterrupt:
        return 128 + (received_signal or signal.SIGINT)
    finally:
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)
        bridge.close()


def _parent_settings() -> str | None:
    try:
        arguments = pathlib.Path(f"/proc/{os.getppid()}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    settings = None
    for index, argument in enumerate(arguments):
        if argument.startswith(b"--settings="):
            settings = os.fsdecode(argument.removeprefix(b"--settings=")) or None
        elif argument == b"--settings":
            settings = os.fsdecode(arguments[index + 1]) if index + 1 < len(arguments) else None
    return settings
