from __future__ import annotations

import contextlib
import hashlib
import json
import math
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
from typing import Any, TypedDict

from agent_toolkit._agents_server import (
    codex_spawn_diagnostics,
    service_forward_link,
    service_rpc,
    service_transport,
    service_types,
    service_wire,
)
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import (
    delegated_session,
    file_lock,
    loop_cgroup,
    mcp_environment,
    plugin_environment,
    plugin_manifest,
    plugin_root_leases,
    runtime_environment,
    service_alive,
    service_distribution,
    storage_locations,
    windows_job,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import read_diagnostic_tail
from agent_toolkit._common.next_action import report, with_next_action
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.service_code_identity import code_digest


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
# pyfltr: allow-comment 実launcherを子として起動する試験で、負荷で延びた起動がreadyの期限で失敗しないようにする内部値。
# pyfltr: allow-comment 外すのは期限だけで、サービスの終了の検出は残し、ハングはpytestの打ち切りで止める。
READY_UNBOUNDED_ENV = "AGENT_TOOLKIT_SERVICE_READY_UNBOUNDED"


INHERITED_JOB_WARNING = with_next_action(
    "起動元のWindows Jobは離脱を許可していません。起動元のJobの制限を継承して管理サービスを起動しました。"
    "そのJob終了後のサービス生存は保証しません。",
    next_action=(
        "Claude/Codexを起動した端末・IDE・サービスのJob離脱可否を、その起動元の管理者へ確認してください。"
        "確認できない場合は、起動元とこの診断を添えてagent-toolkitの管理者へ問い合わせてください。"
    ),
)


_IDENTITY_INDEX = pathlib.PurePath("code-identity", "index.json")
"""管理領域の直下の`*.json`は世代の記録だけに使うため、世代の識別の索引は下位のディレクトリへ置く。  pyfltr: allow-comment"""
_IDENTITY_INDEX_VERSION = 1
_IDENTITY_INDEX_ENTRIES = 32
_RECENT_NS = 2_000_000_000
"""これより新しい更新時刻のモジュールがある間は、世代を索引へ保存しない（ナノ秒）。"""


def plugin_version(root: pathlib.Path) -> str:
    return plugin_manifest.required_text(root, "version")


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


class _LaunchOptions(TypedDict, total=False):
    creationflags: int
    start_new_session: bool


def _scope_command(command: list[str], marker: pathlib.Path, stderr: Any) -> list[str]:
    if not loop_cgroup.in_service(os.getpid()):
        return command
    scope = loop_cgroup.SCOPE
    try:
        subprocess.run(
            [*scope, "true"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr, timeout=10, check=True
        )
    except (OSError, subprocess.SubprocessError) as error:
        message = "agents_serverをprocess-loopのサービスから分離できないため、起動を見送りました"
        stderr.write((message + "\n").encode())
        stderr.flush()
        atomic_write(marker, message)
        raise RuntimeError(message) from error
    marker.unlink(missing_ok=True)
    return [*scope, *command]


def _launch_service(
    command: list[str], attempts: list[_LaunchOptions], *, stderr: Any, cwd: pathlib.Path, env: dict[str, str]
) -> subprocess.Popen[Any]:
    """起動元からの分離を強い指定から順に試し、起動元に拒否された指定だけを次の指定へ替えて管理サービスを起動する。

    離脱を許さないJobは、離脱を指定した起動をアクセス拒否で拒む。実行ファイルへの権限不足も同じ拒否になるため、
    指定を替えた起動が成功した場合だけ、Jobによる拒否として診断へ残す。
    """
    plugin_root_leases.reserve_start(cwd.parent)
    refused = False
    for index, flags in enumerate(attempts):
        try:
            process = subprocess.Popen(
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


def _record_service_launch(stderr: Any, process: subprocess.Popen[Any], *, reason: str) -> None:
    launcher = os.getpid()

    def identity(pid: int) -> str:
        try:
            return service_transport.process_identity(pid)
        except OSError:
            return f"{pid}:unknown"

    netns = "unavailable"
    if sys.platform == "linux":
        with contextlib.suppress(OSError):
            netns = os.readlink(f"/proc/{process.pid}/ns/net")
    with contextlib.suppress(OSError):
        stderr.write(
            f"service_launch at={time.time():.3f} reason={reason} "
            f"launcher={identity(launcher)} child={identity(process.pid)} netns={netns}\n".encode()
        )
        stderr.flush()


def update_can_use_shared_acceptance(registry: GenerationRegistry) -> bool:
    """Linuxの起動確認は、認証した通常受付と通信できる場合だけ通常領域を使う。 pyfltr: allow-comment"""
    if sys.platform != "linux":
        return True
    current = registry.current()
    if current is None or not service_transport.process_visible(current["process"]):
        return False
    try:
        reply = service_rpc.request_sync(current, "ping", {}, timeout=service_forward_link.PROBE_SECONDS)
    except OSError, EOFError, RuntimeError, ValueError:
        return False
    accepted = registry.current()
    return reply == {"generation": current["generation"]} and accepted is not None and accepted["process"] == current["process"]


class _ReadyDenials:
    """readyを読めなかった回数と最後の拒否を、期限切れの診断に残す。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.count = 0
        self.last: PermissionError | None = None

    def note(self, error: PermissionError) -> None:
        self.count += 1
        self.last = error

    def describe(self) -> str:
        if self.last is None:
            return ""
        error = self.last
        winerror = getattr(error, "winerror", None)
        return (
            f"。readyの読み取りが{self.count}回拒否されました（path={error.filename} errno={error.errno} winerror={winerror}）"
        )


def _isolated_distribution_owner(caller: runtime_environment.CallerContext, root: pathlib.Path) -> pathlib.Path | None:
    """隔離保存先の配布物別領域で、呼出元と異なる配布元が領域の所有者である場合にそのパスを返す。  pyfltr: allow-comment"""
    if not caller.environment.get(storage_locations.STORAGE_ROOT_ENV):
        return None
    scope = caller.environment.get(service_distribution.SCOPE_ENV)
    if not scope or not scope.startswith(service_distribution.DISTRIBUTION_SCOPE_PREFIX):
        return None
    raw = scope.removeprefix(service_distribution.DISTRIBUTION_SCOPE_PREFIX)
    if not raw:
        return None
    owner = pathlib.Path(raw)
    if os.path.normcase(str(service_distribution.source_root(root))) == os.path.normcase(str(owner.resolve())):
        return None
    return owner


class _NamespaceRemoved(Exception):
    """予約か受付の読み取りの後に管理領域が削除された（service_pruneの使い終わった隔離領域の削除）。  pyfltr: allow-comment

    起動ロックが元の場所に無いか、起動ロックを取った領域の世代索引に使う世代の予約が無い時に送出する。
    予約が無いのは、領域の削除のほか、読み取った受付が退役して同じ配布元の新しい世代に整理された時（`retire`）にも起きる。
    どちらも予約か受付の読み取りからやり直す。
    """


_NAMESPACE_RETRIES = 3
"""起動の試行の回数の上限。初回を含む。  pyfltr: allow-comment"""


def ensure_service(
    caller: runtime_environment.CallerContext,
    root: pathlib.Path,
    *,
    python: pathlib.Path | None = None,
    unavailable_process: str | None = None,
) -> service_types.GenerationTarget:
    """起動を世代ごとに合流し、MCPの通常導入経路だけでreadyへ到達させる。

    呼出元の環境が`DEFER_PUBLISH_ENV`を指定していれば、readyの世代を受付先として公開せずに返す。
    予約か受付の読み取りの後に管理領域が削除されたら、作り直した領域で予約からやり直す。  pyfltr: allow-comment
    """
    for _attempt in range(_NAMESPACE_RETRIES):
        try:
            return _ensure_service_once(caller, root, python=python, unavailable_process=unavailable_process)
        except _NamespaceRemoved:
            continue
    raise RuntimeError("管理サービスの起動中に管理領域が繰り返し削除されました。もう一度接続してください")


def _ensure_service_once(
    caller: runtime_environment.CallerContext,
    root: pathlib.Path,
    *,
    python: pathlib.Path | None,
    unavailable_process: str | None,
) -> service_types.GenerationTarget:
    publish = caller.environment.get(DEFER_PUBLISH_ENV) != "1"
    caller = service_transport.plugin_caller(caller, root)
    for_update = (
        not publish
        and caller.environment.get(service_distribution.UPDATE_ENV) == "1"
        and not caller.environment.get(service_distribution.SCOPE_ENV)
    )
    directory = service_transport.namespace(caller)
    registry = GenerationRegistry(directory)
    isolated_owner = None if for_update else _isolated_distribution_owner(caller, root)
    owner_available = isolated_owner is not None and (isolated_owner / "agent_toolkit").is_dir()
    if isolated_owner is not None:
        current = registry.current()
        if owner_available:
            source = isolated_owner.resolve()
            requested, version = code_identity(source, directory)
        elif current is not None:
            source = pathlib.Path(current["root"])
            requested, version = current["generation"], current["version"]
        else:
            raise FileNotFoundError(
                with_next_action(
                    f"隔離した保存先の配布物領域（{isolated_owner}）に受付中の管理サービスが無く、"
                    f"領域の配布元も存在しません（接続元の配布物 {root} では代替しません）。",
                    "領域の配布元のパスを復元してから再接続するか、共有する検証なら"
                    "`AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE`へ任意の名前を指定して接続し直す",
                )
            )
    else:
        source = service_distribution.native_root(root)
        requested, version = code_identity(source, directory)
        # pyfltr: allow-comment 生成元の作業ツリーは、公開した配布物より先へ進んでいることがある。
        # pyfltr: allow-comment 受付があれば、公開を経ていないコードで引き取らずに合流する。
        if source != root and requested != code_identity(root, directory)[0] and (current := registry.current()) is not None:
            source = pathlib.Path(current["root"])
            requested, version = current["generation"], current["version"]
    normal_deferred = (
        not publish
        and unavailable_process is None
        and service_distribution.targets_normal_namespace(caller.environment.get(service_distribution.SCOPE_ENV))
    )
    if normal_deferred and not update_can_use_shared_acceptance(registry):
        raise RuntimeError("通常受付と通信できる名前空間を確認できないため、管理サービスの起動・公開を通常側に委ねます")
    # pyfltr: allow-comment 接続口の閉鎖で起動をやり直すときは、取得済みのrootから退役したコードを再予約しない。
    if for_update:
        target = registry.reserve(requested, source, version, for_update=True)
    elif isolated_owner is not None:
        target = registry.current() or registry.reserve(requested, source, version)
    else:
        target = (registry.current() if unavailable_process is not None else None) or registry.reserve(
            requested, source, version
        )
    generation = target["generation"]
    if for_update and generation != requested:
        raise ValueError(f"指定版とは別の世代が受付中のため起動確認できません: requested={requested} current={generation}")
    startup_lock = directory / "startup.lock"
    try:
        opened = startup_lock.open("a+", encoding="utf-8")
    except FileNotFoundError as error:
        raise _NamespaceRemoved from error
    with opened as handle:
        file_lock.acquire_lock(handle)
        try:
            if not file_lock.still_at(handle, startup_lock):
                raise _NamespaceRemoved
            # pyfltr: allow-comment 予約か受付の読み取りの後に領域が消されて作り直されると、
            # pyfltr: allow-comment 起動ロックは新しい領域で取れても予約が無い。
            # pyfltr: allow-comment 起動ロックを持つ間は領域を消されないため、ここで予約を確かめれば公開まで予約が残る。
            if generation not in registry.generations():
                raise _NamespaceRemoved
            deadline = time.monotonic() + service_forward_link.PROBE_SECONDS
            denials = _ReadyDenials()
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
                try:
                    record = registry.read_ready(generation)
                except PermissionError as error:
                    # 読めない記録を前回の終了や記録の不在とみなさず、期限まで読み直す。  pyfltr: allow-comment
                    denials.note(error)
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            with_next_action(
                                f"稼働中の管理サービスの記録を確かめられません{denials.describe()}",
                                "記録を開いたままのプロセス（ウイルス対策の走査など）と記録のアクセス権を確かめてから実行し直す",
                            )
                        ) from error
                    time.sleep(0.05)
                    continue
                if record is None:
                    exited = None
                    break
                exited = record["process"]
                # pyfltr: allow-comment 可視性を二度調べると、その間に終了した同じ名前空間のプロセスを別名前空間と誤認する。
                visible = service_transport.process_visible(exited)
                if not visible and not service_alive.held(exited):
                    break
                if not visible or service_transport.other_network_namespace(exited):
                    raise service_distribution.AcceptanceOutsideNamespace(
                        with_next_action(
                            f"同じ世代の管理サービスが別のPID・ネットワーク名前空間で稼働中のため、"
                            f"この名前空間から接続できません: generation={generation} process={exited}。"
                            "受付記録は変えていません",
                            "サンドボックスの外など、管理サービスと同じ名前空間から実行し直す。"
                            "その管理サービスの終了後は、この名前空間からも起動できる",
                        )
                    )
                if exited != unavailable_process:
                    return _publish_or_keep_current(registry, record) if publish else record
                if time.monotonic() >= deadline:
                    raise TimeoutError("接続を受け付けない管理サービスの終了を確認できません")
                time.sleep(0.05)
            if isolated_owner is not None and not owner_available:
                raise FileNotFoundError(
                    with_next_action(
                        f"隔離した保存先の配布物領域（{isolated_owner}）の管理サービスは稼働しておらず、"
                        f"領域の配布元も存在しません（接続元の配布物 {root} では代替しません）。",
                        "領域の配布元のパスを復元してから再接続するか、共有する検証なら"
                        "`AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE`へ任意の名前を指定して接続し直す",
                    )
                )
            if generation == requested:
                root = source
            python = plugin_environment.prepared_python(root, caller.environment) or python or pathlib.Path(sys.executable)
            env = mcp_environment.shared_service_environment(
                caller.environment,
                retained=(
                    codex_spawn_diagnostics.ENV,
                    plugin_environment.RUNTIME_DATA_ENV,
                    storage_locations.ALLOW_ISOLATED_ALLOCATION_REVIEW_ENV,
                    "CLAUDE_PLUGIN_DATA",
                    "PLUGIN_DATA",
                ),
            )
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
            attempts: list[_LaunchOptions] = [{"start_new_session": True}]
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
                stderr = startup.enter_context((directory / f"{generation}.stderr.log").open("ab"))

                # pyfltr: allow-comment 転送側はplatformdirsを持たないため、起動の予約の状態ディレクトリを呼出元の環境で求める。
                with runtime_environment.bind(caller):
                    command = _scope_command(command, directory / loop_cgroup.SCOPE_FAILURE, stderr)
                    process = _launch_service(command, attempts, stderr=stderr, cwd=root, env=env)
                try:
                    operation = (
                        "update_warmup"
                        if for_update
                        else "reconnect"
                        if unavailable_process is not None
                        else "startup"
                        if publish
                        else "deferred_startup"
                    )
                    condition = "missing_ready" if exited is None else "exited"
                    _record_service_launch(stderr, process, reason=f"{operation}:{condition}")
                    if job is not None:
                        native_process: Any = process
                        # Windows版Popenが生成時に保持する元handleを使う。POSIX側の型推論には存在しない。
                        job.assign_suspended(
                            int(native_process._handle),
                            process.pid,
                        )
                    deadline = math.inf if caller.environment.get(READY_UNBOUNDED_ENV) == "1" else time.monotonic() + 30.0
                    denials = _ReadyDenials()
                    while True:
                        try:
                            record = registry.read_ready(generation)
                        except PermissionError as error:
                            # 読めない間は起動の失敗とせず、readyの期限まで読み直す。  pyfltr: allow-comment
                            denials.note(error)
                            record = None
                        # サービスは受付を始めてから自身の記録を置く。その間に前回の記録で接続すると、
                        # 新しいサービスへ前回の起動単位を期待して認証が失敗する。
                        if record is not None and record["process"] != exited:
                            try:
                                # Windowsのvenv launcherのPIDと実行本体のPIDは別になる。
                                # readyは自己申告だけで受理せず、OSのpeer identityで確かめる。
                                with service_transport.connect(record["endpoint"], record["process"]) as peer:
                                    service_transport.send(peer, service_wire.rpc_request("ping", {}))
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
                        # 同じ世代の受付口を持つ常駐が受付を取り戻すまで、その常駐の記録を待つ。  # pyfltr: allow-comment
                        held = process.poll() == service_transport.ACCEPTANCE_HELD_EXIT
                        if process.poll() is not None and not held:
                            raise RuntimeError(f"管理サービスの起動に失敗: exit={process.returncode}")
                        if time.monotonic() >= deadline:
                            if held:
                                raise TimeoutError(
                                    with_next_action(
                                        f"同じ世代の受付口を持つ常駐が受付を取り戻しませんでした: generation={generation}"
                                        f"{denials.describe()}。診断: {stderr.name}",
                                        "常駐の`service_acceptance`のログを確かめ、常駐を終了してから再接続する",
                                    )
                                )
                            raise TimeoutError(f"管理サービスのreadyを確認できません{denials.describe()}。診断: {stderr.name}")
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


def _publish_or_keep_current(
    registry: GenerationRegistry, record: service_types.GenerationTarget
) -> service_types.PublishedGeneration:
    """候補を公開し、旧世代の引き継ぎ準備が成立しなければ応答する現行の受付先へ接続を続ける。  pyfltr: allow-comment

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
            service_rpc.request_sync(current, "ping", {}, timeout=service_forward_link.PROBE_SECONDS)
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
) -> service_types.PublishedGeneration:
    """公開を保留して起動した候補の世代が生存していれば受付先として公開し、公開後の受付先を返す。

    候補の起動と接続確認に使った子プロセスの終了後に呼び出す。候補が終了していれば公開せず、受付先を変更しない。
    公開の要求の途中か直後に候補が終了していれば、生存する世代へ受付を戻してから失敗を送出する。
    """
    if approved is not None and (
        caller.environment.get(service_distribution.UPDATE_ENV) != "1"
        or caller.environment.get(service_distribution.SCOPE_ENV)
        or service_distribution.identity(root) != approved
    ):
        raise ValueError(Check.AUTHORITY.explain("起動確認した通常の配布物と公開対象が一致しないため公開しません"))
    directory = service_transport.namespace(service_transport.plugin_caller(caller, root))
    generation, version = code_identity(root, directory)
    registry = GenerationRegistry(directory)
    if approved is None:
        generation = registry.reserve(generation, root, version)["generation"]
    elif not update_can_use_shared_acceptance(registry):
        raise RuntimeError("通常受付と通信できる名前空間を確認できないため、起動確認した候補を公開しません")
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
    bridge = service_forward_link.Forwarder(caller)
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
                bridge.discovery = service_forward_link.StartupDiscovery(caller, root, python or pathlib.Path(sys.executable))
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
                except (FileNotFoundError, ConnectionRefusedError, service_forward_link.HandshakeInterrupted) as error:
                    if retried_before_attach or bridge.input_closed:
                        raise
                    retried_before_attach = True
                    target = ensure_service(
                        caller,
                        pathlib.Path(target.get("root", root)),
                        python=python,
                        unavailable_process=None
                        if isinstance(error, service_forward_link.HandshakeInterrupted)
                        else target["process"],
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
        except Exception as error:  # noqa: BLE001  # 転送プロセスの境界。診断へ記録して終了する
            # pyfltr: allow-comment どの型の失敗でも、ホストへ未送信の応答を返し、転送側の終了診断に残してから終える。
            with contextlib.suppress(OSError):
                bridge.fail_startup()
            if target is not None:
                _add_service_diagnostic(error, registry.directory, target["generation"])
            bridge.diagnostics.record("process_exited", error, returncode=1)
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
