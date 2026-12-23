"""古い版が起動した管理サービスを終わらせ、終了済みの世代の情報と使い終わった隔離領域を片付ける。  pyfltr: allow-comment

この版は管理サービスを使わない。受付先には毎回SIGTERMを送り、持っている担当が終わってから自分で終わらせる（`_end_acceptor`）。
受付先でない世代は次のとおり止める。

update-dotfilesの後処理から呼ぶ。まず各世代に終了を求め、終了しない世代は外から読める情報だけで使用中かを判定し、
使用中でなければSIGTERM、続いてSIGKILLで止める。世代の応答（保持する会話や資源）や、外から読めないメモリ内だけの状態は
残す理由にしない（2026-12-21のユーザーの指示。旧版や応じない世代が何日も残り、手で止めるまで資源を使い続けた）。
残すのは、現行の受付、子プロセスか外部からの接続を持つ世代、登録簿に実行中か自動再開を待つ担当（`terminal`が偽）を持つ世代、
ファイルに公開していない結果を持つ世代と、これらを確かめられない世代である。
SIGTERMとSIGKILLのそれぞれの直前に、同じPIDと起動時刻であること、受付先でないこと、上の残す条件に当たらないことを
世代索引の排他の内側で確かめ、退役の印を付けてから照合した同じプロセスへ送るため、
停止までの間に受付の予約・公開・復元が対象を受付先へ戻すことはない。
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import json
import os
import pathlib
import secrets
import shutil
import time
from typing import NotRequired, ReadOnly, cast

lazy import psutil

from agent_toolkit._agents_server import retained_results, service_owner_lookup, service_rpc, service_transport, service_types
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import (
    agents_generation_index,
    file_lock,
    registry_index,
    session_layout,
    session_registry,
)

_REQUEST_TIMEOUT = 5.0
_EXIT_WAIT_SECONDS = 20.0
_SIGNAL_WAIT_SECONDS = 10.0
_CONNECTION_SETTLE_SECONDS = 1.0
_SERVICE_SCRIPT = ("_agents_server", "service.py")
_ISOLATED_QUIET_SECONDS = 600.0
"""隔離領域を削除する前に、領域内のファイルが変わっていない時間。  pyfltr: allow-comment

起動する側は予約（世代索引の書き込み）の後に起動ロックを取るため、その間に領域を消すと予約を失う。
索引が直近に書かれた領域は消さない。
"""
_START_REQUEST_KEEP_SECONDS = 86400.0
_MOVE_WHILE_LOCKED = os.name != "nt"
"""ロックを持ったまま隔離領域を移す。Windowsは開いたファイルを含むディレクトリを移せない。  pyfltr: allow-comment"""
_REPORTED_CONNECTIONS = os.name == "nt"
"""外部からの接続を、世代の終了要求への応答（「MCP接続」）で確かめる。  pyfltr: allow-comment

Windowsは名前付きパイプの接続を外から数えられない。
"""
_REMOVING = ".removing-"


@dataclasses.dataclass
class PruneReport:
    stopped: list[str] = dataclasses.field(default_factory=list)
    forced: list[str] = dataclasses.field(default_factory=list)
    """`stopped`のうち、終了要求に応じずシグナルで止めた世代。  pyfltr: allow-comment"""
    kept: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    forgotten: int = 0
    removed: bool = False
    """使い終わった隔離領域を削除した。  pyfltr: allow-comment"""
    index_stamp: object = None
    """この片付けが最後に書いた世代索引の識別（i-node・更新時刻・大きさ）。  pyfltr: allow-comment

    削除の前の静止の判定で、自分の書き込みを除く。
    """

    def summary(self) -> str | None:
        if not (self.stopped or self.kept or self.forgotten):
            return None
        parts = [f"終了{len(self.stopped)}件" + (f"（うち強制終了{len(self.forced)}件）" if self.forced else "")]
        if self.kept:
            parts.append(f"残置{len(self.kept)}件（" + "、".join(f"{label}: {reason}" for label, reason in self.kept) + "）")
        if self.forgotten:
            parts.append(f"終了済みの世代の発見・負荷情報{self.forgotten}件を削除")
        return "古い版の管理サービス: " + "、".join(parts)


class _PruneTarget(service_types.GenerationTarget):
    version: NotRequired[ReadOnly[str | None]]


def _label(target: _PruneTarget) -> str:
    return f"{target.get('version') or target['generation'][:8]}（pid {str(target['process']).split(':', 1)[0]}）"


def _service_processes() -> list[tuple[int, list[str]]]:
    """起動形が管理サービス本体（とそのランチャー）のプロセスを、すべての管理領域の分まとめて返す。  pyfltr: allow-comment"""
    found = []
    for process in psutil.process_iter(["pid", "cmdline"]):
        argv = process.info.get("cmdline") or []
        if len(argv) >= 3 and pathlib.PurePath(argv[-3]).parts[-2:] == _SERVICE_SCRIPT:
            found.append((process.info["pid"], argv))
    return found


def _unrecorded_processes(directory: pathlib.Path, candidates: list[tuple[int, list[str]]] | None = None) -> list[_PruneTarget]:
    """世代の記録や受付記録から外れても、同じ管理領域で動くサービス本体を起動形から見つける。  pyfltr: allow-comment"""
    found = []
    resolved = directory.resolve()
    for pid, argv in _service_processes() if candidates is None else candidates:
        generation = argv[-1]
        try:
            if pathlib.Path(argv[-2]).resolve() != resolved:
                continue
            target: _PruneTarget = {
                "generation": generation,
                "endpoint": service_transport.endpoint(directory, generation),
                "process": service_transport.process_identity(pid),
            }
            # pyfltr: allow-comment 起動層（ランチャー）も同じ引数を持つため、接続口の認証に応じた本体だけを残す。
            service_rpc.request_sync(target, "ping", {}, timeout=_REQUEST_TIMEOUT)
        except OSError, EOFError, ValueError, RuntimeError:
            continue
        found.append(target)
    return found


def _targets(
    directory: pathlib.Path, registry: GenerationRegistry, candidates: list[tuple[int, list[str]]] | None = None
) -> list[_PruneTarget]:
    current = registry.current()
    entries = registry.generations()
    current_epoch = current["epoch"] if current is not None else None
    targets: dict[str, _PruneTarget] = {}
    for entry in entries.values():
        process = entry.get("process")
        if (
            not process
            or (current is not None and process == current["process"])
            or (current_epoch is not None and entry["epoch"] > current_epoch)
            or not service_transport.process_alive(process)
            or "endpoint" not in entry
        ):
            continue
        targets[process] = cast("_PruneTarget", entry)
    for found in _unrecorded_processes(directory, candidates):
        entry = entries.get(found["generation"])
        if found["process"] in targets or (current is not None and found["process"] == current["process"]):
            continue
        # pyfltr: allow-comment 記録された世代の正当なプロセスや、公開前の新しい候補は対象にしない。
        if entry is not None and (
            entry.get("process") in {None, found["process"]} or (current_epoch is not None and entry["epoch"] > current_epoch)
        ):
            continue
        targets[found["process"]] = {**found, "version": (entry or {}).get("version")}
    return list(targets.values())


def _request_shutdown(target: _PruneTarget) -> list[str] | str:
    try:
        result = service_rpc.request_sync(target, "request_retire", {}, timeout=_REQUEST_TIMEOUT)
    except RuntimeError as error:
        if "未対応" not in str(error):
            return f"終了要求が失敗した: {error}"
        return "旧版のため終了を求められない"
    except (OSError, EOFError, TimeoutError) as error:
        return f"接続できない: {type(error).__name__}: {error}"
    if not result.get("accepted"):
        return "、".join(result.get("held") or ["終了要求を拒否した"])
    return list(result.get("held") or [])


def _pid(process: str) -> int:
    return int(process.split(":", 1)[0])


def _instance_pid(instance: str) -> int | None:
    """管理サービスの起動単位（`<時刻>-<pid>-<乱数>`）からPIDを返す。  pyfltr: allow-comment

    形は`logging_config.start_server_instance`が決める。
    """
    parts = instance.split("-")
    return int(parts[1]) if len(parts) == 3 and parts[1].isdecimal() else None


class _Records:
    """登録簿と結果の公開の印から、世代が持つ担当と結果を外から判定する。  pyfltr: allow-comment"""

    def __init__(self, state_root: pathlib.Path) -> None:
        self.state_root = state_root
        self.entries = registry_index.entries(state_root)
        self.roots = session_layout.list_root_session_ids(state_root, strict=True)

    def hold(self, instances: set[str], pid: int) -> str | None:
        """世代を残す理由を返す。  pyfltr: allow-comment

        PIDが同じ起動単位も同じ世代とみなす（PIDの再利用では残す側に倒れる）。
        読めない記録は、どの世代の担当かを確かめられないため残す理由にする。
        """

        def ours(instance: str | None) -> bool:
            return instance is not None and (instance in instances or _instance_pid(instance) == pid)

        for session_id, entry in self.entries.items():
            if not entry.readable and not entry.server_instances:
                return f"登録簿の記録を読めない（{session_id}）"
            if not any(ours(instance) for instance in entry.server_instances):
                continue
            path = session_registry.registry_directory(self.state_root) / f"{session_id}.json"
            try:
                payload = json.loads(path.read_bytes())
            except FileNotFoundError:
                continue
            if not isinstance(payload, dict):
                return f"登録簿の記録を読めない（{session_id}）"
            if not ours(session_registry.recorded_server_instance(payload)):
                continue
            # pyfltr: allow-comment 解放済みの記録は`terminal`を外側に持たないため、`terminal`より先に見分ける。
            if session_registry.resolve_payload(session_id, payload).phase in session_registry.RELEASED_PHASES:
                continue
            if payload.get("terminal") is not True:
                return f"実行中か自動再開を待つ担当（{session_id}）"
            state = self._result_state(session_id, payload.get("turn_seq"))
            if state == "unreadable":
                return f"ファイルの結果を読めない（{session_id}）"
            if state == "unpublished":
                return f"ファイルに公開していない結果（{session_id}）"
        return None

    def _result_state(self, session_id: str, turn_seq: object) -> str:
        """結果をファイルへ公開して読めるか、回収済み（または受け渡して破棄した）かを返す。  pyfltr: allow-comment"""
        if not isinstance(turn_seq, int) or isinstance(turn_seq, bool):
            return "unpublished"
        states = {
            retained_results.turn_result_state(
                session_layout.results_directory(root, self.state_root) / f"{session_id}.json", turn_seq
            )
            for root in self.roots
        }
        if "unreadable" in states:
            return "unreadable"
        return "published" if states & {"published", "consumed"} else "unpublished"


def _connections(process: psutil.Process) -> int:
    """接続口で受け付けた接続の数を返す（Linux）。受付口は同じアドレスの1本目として数えない。  pyfltr: allow-comment"""
    counts = collections.Counter(connection.laddr for connection in process.net_connections(kind="unix") if connection.laddr)
    return sum(count - 1 for count in counts.values())


def _process_hold(process: psutil.Process, reported_connections: bool | None, *, connections: bool) -> str | None:
    """プロセスの所有者・子プロセス・接続から、止めてはいけない理由を返す。  pyfltr: allow-comment"""
    if process.pid == os.getpid():
        return "片付けを実行しているプロセス自身"
    try:
        if process.username() != psutil.Process().username():
            return "別のOSユーザーのプロセス"
        if children := process.children(recursive=True):
            return f"子プロセス{len(children)}件"
        if not connections:
            return None
        if _REPORTED_CONNECTIONS:
            if reported_connections is None:
                return "接続の有無を確かめられない"
            return "MCP接続あり" if reported_connections else None
        # pyfltr: allow-comment 片付けの要求で開いた接続は、相手が閉じるまで少し残るため、短い間だけ読み直す。
        deadline = time.monotonic() + _CONNECTION_SETTLE_SECONDS
        while (count := _connections(process)) and time.monotonic() < deadline:
            time.sleep(0.2)
    except psutil.NoSuchProcess:
        return None
    except psutil.Error as error:
        return f"プロセスを確かめられない: {type(error).__name__}"
    return f"外部からの接続{count}件" if count else None


def _instances(directory: pathlib.Path, target: _PruneTarget, entry: service_types.GenerationEntry | None) -> set[str]:
    instances = set()
    if entry is not None and entry.get("process") == target["process"] and entry.get("server_instance"):
        instances.add(entry["server_instance"])
    with contextlib.suppress(OSError, ValueError):
        receipt = json.loads((directory / f"{target['generation']}.json").read_bytes())
        if isinstance(receipt, dict) and receipt.get("process") == target["process"] and receipt.get("server_instance"):
            instances.add(receipt["server_instance"])
    return instances


def _hold_reason(
    directory: pathlib.Path,
    target: _PruneTarget,
    process: psutil.Process,
    entry: service_types.GenerationEntry | None,
    reported_connections: bool | None,
    *,
    connections: bool = True,
) -> str | None:
    """プロセスと登録簿から、世代を止めてはいけない理由を返す。シグナルごとに直前で呼ぶ。  pyfltr: allow-comment

    `connections`が偽なら、担当を持たない接続だけの利用は理由にしない。
    """
    if (reason := _process_hold(process, reported_connections, connections=connections)) is not None:
        return reason
    try:
        return _Records(directory.parent.parent).hold(_instances(directory, target, entry), process.pid)
    except (OSError, ValueError) as error:
        return f"登録簿を読めない: {type(error).__name__}"


def _reported_connections(target: _PruneTarget) -> bool | None:
    """世代へ終了要求を送り直し、応答のMCP接続の有無を返す。応答が無ければNoneを返す。  pyfltr: allow-comment"""
    held = _request_shutdown(target)
    return any(item.startswith("MCP接続") for item in held) if isinstance(held, list) else None


def _signal(
    directory: pathlib.Path,
    target: _PruneTarget,
    *,
    victim: psutil.Process | None,
    report: PruneReport,
) -> psutil.Process | str | None:
    """受付の予約・公開と排他して対象と使用の有無を確かめ直し、シグナルを送る。  pyfltr: allow-comment

    送ったプロセスか、残す理由か、終了済みならNoneを返す。
    `victim`を渡すとSIGKILL、渡さなければSIGTERMを送る。SIGKILLは、SIGTERMで照合した同じプロセスの対象へ送り、
    psutilが送る直前に起動時刻を照らすため、間にPIDが再利用されても別のプロセスへ届かない。
    両方のシグナルの直前に、子プロセス・接続・登録簿の判定をやり直す。
    """
    process = target["process"]
    kill = victim is not None
    # pyfltr: allow-comment Windowsの接続は世代の応答でしか分からず、応答は世代索引のロックを要するため、ロックの前に尋ねる。
    reported = _reported_connections(target) if _REPORTED_CONNECTIONS else None
    with agents_generation_index.locked_index(directory, write=False) as data:
        try:
            if service_transport.process_identity(_pid(process)) != process:
                return None
            if victim is None:
                victim = psutil.Process(_pid(process))
                # pyfltr: allow-comment 対象を作るまでの再利用を除くため作った後にも照合する。
                # pyfltr: allow-comment 照合から送信までの再利用は、psutilが対象の起動時刻で見分ける。
                if service_transport.process_identity(_pid(process)) != process:
                    return None
            if not victim.is_running():
                return None
        except psutil.NoSuchProcess, FileNotFoundError, ProcessLookupError:
            return None
        except (OSError, psutil.Error) as error:
            return f"プロセスを確かめられない: {type(error).__name__}"
        current = data["generations"].get(data["current"]) if data.get("current") else None
        if current is not None and current.get("process") == process:
            return "受付先へ戻った"
        entry = data["generations"].get(target["generation"])
        if (hold := _hold_reason(directory, target, victim, entry, reported)) is not None:
            return hold
        if entry is not None and entry.get("process") == process and not entry.get("retired"):
            # pyfltr: allow-comment 終了までの間に受付の復元（restore）が選ばないよう、退役の印を付ける。
            entry["retired"] = True
            agents_generation_index.save_locked_index(directory, data)
            report.index_stamp = _stamp((directory / "generations.json").stat())
        try:
            if kill:
                victim.kill()
            else:
                victim.terminate()
        except psutil.NoSuchProcess:
            return None
        except psutil.Error as error:
            return f"シグナルを送れない: {type(error).__name__}"
    return victim


def _end_acceptor(directory: pathlib.Path, registry: GenerationRegistry, report: PruneReport, wait_seconds: float) -> None:
    """受付先を、持っている担当と結果を失わずに終わらせる。  pyfltr: allow-comment

    開いたままの古いセッションの接続だけでは残さない。接続の先は、次の操作で起動し直す。
    WindowsのSIGTERMはプロセスを直ちに止めるため、担当が終わった後の更新まで送らない。
    """
    current = registry.current()
    if current is None or not service_transport.process_alive(current["process"]):
        return
    target = cast("_PruneTarget", current)
    try:
        process = psutil.Process(_pid(target["process"]))
        if process.pid == os.getpid() or service_transport.process_identity(process.pid) != target["process"]:
            return
        reason = _hold_reason(
            directory, target, process, cast("service_types.GenerationEntry", current), None, connections=False
        )
        if os.name != "nt" or reason is None:
            process.terminate()
    except psutil.NoSuchProcess, FileNotFoundError, ProcessLookupError:
        return
    except (OSError, psutil.Error) as error:
        report.kept.append((_label(target), f"プロセスを確かめられない: {type(error).__name__}"))
        return
    if reason is None and not _wait_exit([target], wait_seconds):
        report.stopped.append(_label(target))
        return
    report.kept.append((_label(target), f"{reason or '処理中の要求'}。終わった後に自分で終わるか、次の更新で終わらせる"))


def _alive(target: _PruneTarget) -> bool:
    return service_transport.process_alive(target["process"])


def _wait_exit(targets: list[_PruneTarget], seconds: float) -> list[_PruneTarget]:
    deadline = time.monotonic() + seconds
    while targets and time.monotonic() < deadline:
        targets = [target for target in targets if _alive(target)]
        if targets:
            time.sleep(0.2)
    return targets


def prune(
    directory: pathlib.Path,
    *,
    wait_seconds: float = _EXIT_WAIT_SECONDS,
    signal_wait_seconds: float = _SIGNAL_WAIT_SECONDS,
    candidates: list[tuple[int, list[str]]] | None = None,
) -> PruneReport:
    report = PruneReport()
    if not (directory / "generations.json").is_file():
        return report
    registry = GenerationRegistry(directory)
    entries = registry.generations()
    waiting = []
    undecided: list[tuple[_PruneTarget, bool | None]] = []
    for target in _targets(directory, registry, candidates):
        held = _request_shutdown(target)
        if isinstance(held, list) and not held:
            waiting.append(target)
        else:
            reported = any(item.startswith("MCP接続") for item in held) if isinstance(held, list) else None
            undecided.append((target, reported))
    remaining = _wait_exit(waiting, wait_seconds)
    report.stopped.extend(_label(target) for target in waiting if target not in remaining)
    undecided.extend((target, False) for target in remaining)
    signalled: dict[str, psutil.Process] = {}
    for target, reported in undecided:
        # pyfltr: allow-comment 初回の判定は残す理由を早く示すためのもので、送る直前に`_signal`が判定をやり直す。
        try:
            reason = _hold_reason(
                directory, target, psutil.Process(_pid(target["process"])), entries.get(target["generation"]), reported
            )
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as error:
            reason = f"プロセスを確かめられない: {type(error).__name__}"
        if reason is None:
            outcome = _signal(directory, target, victim=None, report=report)
            if isinstance(outcome, str):
                reason = outcome
            elif outcome is not None:
                signalled[target["process"]] = outcome
        if reason is not None:
            report.kept.append((_label(target), reason))
    sent = [target for target, _reported in undecided if target["process"] in signalled]
    killed = []
    for target in _wait_exit(sent, signal_wait_seconds):
        outcome = _signal(directory, target, victim=signalled[target["process"]], report=report)
        if isinstance(outcome, str):
            report.kept.append((_label(target), f"SIGTERMの後に{outcome}"))
        elif outcome is not None:
            killed.append(target)
    survivors = _wait_exit(killed, signal_wait_seconds)
    report.kept.extend((_label(target), "SIGKILLの後も終了しない") for target in survivors)
    kept = {label for label, _reason in report.kept}
    forced = [_label(target) for target in sent if _label(target) not in kept and not _alive(target)]
    report.stopped.extend(forced)
    report.forced.extend(forced)
    _end_acceptor(directory, registry, report, wait_seconds)
    report.forgotten = registry.forget_exited()
    return report


def namespaces(base: pathlib.Path) -> list[pathlib.Path]:
    """通常の管理領域と、同じ親にある隔離領域（`service_distribution.scoped_namespace`の名前）を返す。  pyfltr: allow-comment

    process-loopの管理サービスは、公開前の配布物から起動すると隔離領域で動く。
    """
    isolated = sorted(path for path in base.parent.glob(f"{base.name}-isolated-*") if (path / "generations.json").is_file())
    return [base, *isolated]


def _marker_locked(path: pathlib.Path) -> bool:
    """生存の印（`service_alive`）のロックを、生きたプロセスが持っているかを返す。  pyfltr: allow-comment"""
    try:
        with path.open("rb") as handle:
            try:
                file_lock.acquire_lock(handle, blocking=False)
            except OSError:
                return True
            file_lock.release_lock(handle)
    except FileNotFoundError:
        pass
    return False


def _recorded_processes(directory: pathlib.Path) -> set[str]:
    """領域の世代索引・受付記録・所有の記録に書かれたプロセスを返す。読めない記録は送出する。  pyfltr: allow-comment

    世代索引のロックを持つ呼出元からも呼ぶため、索引はロックを取らずに読む（置き換えは原子的に行われる）。
    """
    processes: set[str] = set()
    with contextlib.suppress(FileNotFoundError):
        index = json.loads((directory / "generations.json").read_bytes())
        processes.update(str(entry["process"]) for entry in index["generations"].values() if entry.get("process"))
    for path in (*directory.glob("*.json"), *(directory / "owners").glob("*")):
        if path.name == "generations.json" or not path.is_file() or path.name.endswith(".load.json"):
            continue
        if path.parent.name == "owners" and path.name == "reserve.lock":
            continue
        with contextlib.suppress(FileNotFoundError):
            record = json.loads(path.read_bytes())
            if isinstance(record, dict) and isinstance(record.get("process"), str):
                processes.add(record["process"])
    return processes


def _unused_reason(directory: pathlib.Path, candidates: list[tuple[int, list[str]]], own_stamp: object) -> str | None:
    """隔離領域を消してはいけない理由を返す。  pyfltr: allow-comment"""
    resolved = directory.resolve()
    for pid, argv in candidates:
        with contextlib.suppress(OSError, ValueError):
            if pathlib.Path(argv[-2]).resolve() == resolved:
                return f"管理サービスが稼働中（pid {pid}）"
    alive = directory / "alive"
    if alive.is_dir() and any(_marker_locked(path) for path in alive.iterdir()):
        return "生存の印を持つ管理サービスがある"
    if any(service_owner_lookup.process_ended(process) is False for process in _recorded_processes(directory)):
        return "記録されたプロセスが稼働中"
    index = directory / "generations.json"
    with contextlib.suppress(FileNotFoundError):
        info = index.stat()
        if _stamp(info) != own_stamp and time.time() - info.st_mtime < _ISOLATED_QUIET_SECONDS:
            return "世代索引が最近書かれた（起動の途中でありえる）"
    requests = directory / "start-requests"
    if requests.is_dir() and any(
        path.name != "reserve.lock" and time.time() - path.stat().st_mtime < _START_REQUEST_KEEP_SECONDS
        for path in requests.iterdir()
    ):
        return "照会されうる起動要求の記録がある"
    return None


def _stamp(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_ino, info.st_mtime_ns, info.st_size


def remove_unused(directory: pathlib.Path, candidates: list[tuple[int, list[str]]], *, own_stamp: object = None) -> str | None:
    """使い終わった隔離領域をディレクトリごと消す。消せばNone、残せばその理由を返す。  pyfltr: allow-comment

    起動・公開・世代索引のロックを取って確かめ直し、ロックを持ったまま領域を別名へ移してから消す。
    移した後に取ったロックは、`file_lock.still_at`で領域の削除を見分けた起動側が、作り直した領域で取り直す。
    Windowsは開いたファイルを含むディレクトリを移せないため、ロックを閉じてから移し、移せなければ残す。
    閉じてから移すまでに書かれた予約は領域とともに消えるが、起動側は起動ロックを取った領域の索引に予約が無いことを見分け、
    予約からやり直す（`service_forward._ensure_service_once`）。
    """
    if (reason := _unused_reason(directory, candidates, own_stamp)) is not None:
        return reason
    with contextlib.ExitStack() as locks:
        handles = []
        for name in ("startup.lock", "publish.lock", "generations.lock"):
            try:
                handle = locks.enter_context((directory / name).open("a+", encoding="utf-8"))
                file_lock.acquire_lock(handle, blocking=False)
            except OSError:
                return f"{name}を取れない（起動か公開の途中）"
            locks.callback(file_lock.release_lock, handle)
            handles.append(handle)
        # pyfltr: allow-comment ロックの前に起動を終えた管理サービスは、受付記録か生存の印を持つ。
        if (reason := _unused_reason(directory, [], own_stamp)) is not None:
            return reason
        tombstone = directory.with_name(f".{directory.name}{_REMOVING}{secrets.token_hex(4)}")
        if _MOVE_WHILE_LOCKED:
            directory.rename(tombstone)
    if not _MOVE_WHILE_LOCKED:
        try:
            directory.rename(tombstone)
        except OSError as error:
            return f"領域を移せない: {type(error).__name__}"
    shutil.rmtree(tombstone, ignore_errors=True)
    return None


def isolated_areas(base: pathlib.Path) -> list[pathlib.Path]:
    return sorted(path for path in base.parent.glob(f"{base.name}-isolated-*") if path.is_dir())


def prune_all(
    base: pathlib.Path, *, wait_seconds: float = _EXIT_WAIT_SECONDS
) -> list[tuple[pathlib.Path, PruneReport | OSError | ValueError]]:
    """すべての管理領域を片付け、領域ごとの報告か失敗を返す。1つの領域の失敗で他の領域を止めない。  pyfltr: allow-comment

    片付けの後、使い終わった隔離領域を削除する（`remove_unused`）。前回に消しきれなかった削除中の領域も消す。
    """
    candidates = _service_processes()
    results: list[tuple[pathlib.Path, PruneReport | OSError | ValueError]] = []
    for directory in namespaces(base):
        try:
            results.append((directory, prune(directory, wait_seconds=wait_seconds, candidates=candidates)))
        except (OSError, ValueError) as error:
            results.append((directory, error))
    failed = {directory for directory, result in results if not isinstance(result, PruneReport)}
    reports = {directory: result for directory, result in results if isinstance(result, PruneReport)}
    for directory in isolated_areas(base):
        if directory in failed:
            continue
        report = reports.get(directory)
        try:
            reason = remove_unused(directory, candidates, own_stamp=report.index_stamp if report is not None else None)
        except OSError, ValueError:
            continue
        if reason is not None:
            continue
        if report is None:
            report = PruneReport()
            results.append((directory, report))
        report.removed = True
    for leftover in base.parent.glob(f".{base.name}-isolated-*{_REMOVING}*"):
        shutil.rmtree(leftover, ignore_errors=True)
    return results
