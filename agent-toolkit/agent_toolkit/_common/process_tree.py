"""起動した外部コマンドを子孫プロセスごと回収する。

ラッパー、シェル、エージェントCLIは、自身の実行中に補助プロセスを起動する。
終了処理が直接の子だけを終了させると、これらの子孫は親を失ったまま生存し続ける。
外部コマンドの終了処理は`stop_tree`へ集約し、生成の停止、終了対象の確定、終了要求、回収の確認を1回の呼び出しで行う。

終了要求の前に1回だけ列挙した一覧で回収を完了と判断してはならない。
列挙の後に起動した子孫は一覧に含まれず、親の終了後は起点から辿れなくなるためである。
WindowsのCodex App Serverでは、この漏れた孫が一時領域を保持して削除がWinError 32で失敗した。
`stop_tree`は起点と子孫を一時停止しながら列挙を繰り返して生成を止め、増えなくなった集合を終了させる。
一時停止できない対象、列挙の失敗、反復上限への到達は`TreeStopResult.unresolved`で全対象の回収成功と区別する。

完全な回収を保証しない範囲は次のとおりである。
一時停止できない対象が起動した子孫と、POSIXの終了猶予中に子を起動した親がポーリング間隔より早く終了した場合の子
（親を失った子はinitへ付け替わり、起点から辿れない）である。
起点自身を一時停止しない呼び出し（`include_root=False`）では、凍結後に起点が新たに起動した子がさらに起動した子孫も含む。

対象の特定は起点PIDからの子孫関係だけを根拠とする。
プロセス名の部分一致とパターン一致で対象集合を広げない。

回収できない子孫は、任意機能の失敗・通常の時間上限・警告だけへ変換しない。
所有する資源の停止を確認できない間に後続の更新や再接続へ進むと、残った子孫と新しい処理が同じ資源を奪い合う。
`run_with_timeout`と`process_scope`は回収不能を`ReclaimError`で送出し、所有対象を保持して同じ対象の回収を再試行できるようにする。
"""

import contextlib
import contextvars
import dataclasses
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Iterable
from typing import Any, Self
lazy import asyncio

lazy import psutil

lazy from agent_toolkit._common import process_scan, windows_job

_LOG = logging.getLogger(__name__)

RECLAIM_TIMEOUT_SECONDS = 5.0
"""終了要求と強制終了のそれぞれで子孫の終了を待つ時間（秒）。

委譲先が起動する子孫はMCPサーバーなどの短命な補助プロセスであり、
終了要求の到達から資源の解放までに要する時間は秒未満である。
既存のCodex App Serverの終了待機と同じ値を用い、委譲先セッションの終了が延びる上限をそろえる。
"""

_POLL_INTERVAL_SECONDS = 0.05
"""子孫の終了を確認する間隔（秒）。"""

_FREEZE_MAX_ROUNDS = 10
"""`stop_tree`が一時停止と列挙を繰り返す上限回数。

一時停止した対象は子を起動できないため、各回で増えるのは前回の列挙と一時停止の間に起動した子孫だけである。
一時停止できない対象が子を起動し続ける場合も、この回数で列挙を打ち切り、未確定として報告する。
"""


@dataclasses.dataclass
class TreeStopResult:
    targets: list[psutil.Process]
    """終了させた所有対象（起点を含む場合は起点を含む）。"""
    residual: list[psutil.Process]
    """資源を保持したまま残った対象。`reclaim_processes`へそのまま渡して再試行できる。"""
    unresolved: list[str]
    """生成の停止を確認できなかった理由。"""
    _descriptions: dict[int, str] = dataclasses.field(default_factory=dict)

    def describe_residual(self, process: psutil.Process) -> str:
        return self._descriptions.get(process.pid) or describe(process)

    def descriptions(self, *, exclude_pid: int | None = None) -> list[str]:
        residual = [self.describe_residual(process) for process in self.residual if process.pid != exclude_pid]
        return residual + self.unresolved_descriptions()

    def unresolved_descriptions(self) -> list[str]:
        return [f"生成の停止を確認できない: {reason}" for reason in self.unresolved]


class ReclaimError(RuntimeError):
    """起動した子プロセスの停止を確認できない。

    任意機能の失敗を吸収する既存の`except`節（`OSError`、`subprocess.SubprocessError`）に捕まらないよう、
    `RuntimeError`の派生にする。受け取った呼出元は後続の更新・再接続を始めず、`retry`で同じ対象を回収し直す。

    `unresolved`は生成の停止を確認できなかった理由であり、`retry`で解消しない。
    一時停止や列挙をすり抜けた子孫は親の終了後に起点から辿れないため、所有対象の再停止だけでは回収を確かめられない。
    `child`は回収を確認できなかった所有する直接の子で、zombie表示のまま回収を待つ場合も`retry`が回収を待ち直す。
    """

    def __init__(
        self,
        residual: list[str],
        processes: list[psutil.Process],
        *,
        context: str,
        unresolved: Iterable[str] = (),
        child: subprocess.Popen[Any] | None = None,
    ) -> None:
        super().__init__(residual_message(residual, context=context))
        self.residual = residual
        self.processes = processes
        self.context = context
        self.unresolved = list(unresolved)
        self.child = child

    def absorb(self, other: ReclaimError) -> None:
        self.residual.extend(entry for entry in other.residual if entry not in self.residual)
        self.processes.extend(item for item in other.processes if item not in self.processes)
        self.unresolved.extend(reason for reason in other.unresolved if reason not in self.unresolved)
        if self.child is None:
            self.child = other.child

    def retry(self, *, timeout: float = RECLAIM_TIMEOUT_SECONDS) -> list[str]:
        result = stop_tree(None, known=self.processes, timeout=timeout)
        self.unresolved.extend(reason for reason in result.unresolved if reason not in self.unresolved)
        # 生成停止を確認できない間は、残存一覧にない子孫も次の再試行で辿れるよう所有対象全体を保持する。
        self.processes = list(result.targets if self.unresolved else result.residual)
        residual = [result.describe_residual(process) for process in result.residual if process.pid != self._child_pid()]
        # zombie表示の直接の子は`stop_tree`の生存判定から外れるため、回収の完了を直接の待機で確かめる。
        if self.child is not None:
            if _reap_owned_child(self.child):
                self.child = None
            else:
                residual.append(f"{self.child.pid}: 回収未確認")
        self.residual = residual + [f"生成の停止を確認できない: {reason}" for reason in self.unresolved]
        return self.residual

    def _child_pid(self) -> int | None:
        return None if self.child is None else self.child.pid


def stop_tree_by_pid(pid: int, **kwargs: Any) -> TreeStopResult | None:
    """`pid`のプロセスを起点に`stop_tree`を呼ぶ。起点が既に消滅していればNoneを返す。

    起点が消滅していると、POSIXでは子孫の親がinitへ付け替わり起点から辿れないため、回収の対象を特定できない。
    """
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return None
    return stop_tree(root, **kwargs)


FORCE_STOP: contextvars.ContextVar[bool] = contextvars.ContextVar("FORCE_STOP", default=False)


def stop_tree(
    root: psutil.Process | None,
    *,
    include_root: bool = True,
    known: Iterable[psutil.Process] = (),
    pins: ProcessIdentityPins | None = None,
    timeout: float = RECLAIM_TIMEOUT_SECONDS,
) -> TreeStopResult:
    """`root`の子孫（`include_root`なら`root`自身も）の生成を止め、終了させて回収する。

    `root`を省略（None）すると`known`だけを起点に回収する。
    前回の停止で未確定が残った対象を、起点の終了後に再試行する場合に使う。

    Windowsでは一時停止した全対象を強制終了する（一時停止中でも終了できる）。
    POSIXでは全対象へSIGTERMを送ってから再開し、正常終了の機会を保つ。
    猶予中に増えた子孫にもSIGTERMを送り、期限で再び一時停止してからSIGKILLを送る。
    `known`は呼び出し元が既に所有する対象であり、同じ扱いで終了させる。
    `pins`を渡すと、呼び出し元が事前観測から保持している親世代を使う。
    渡した`pins`は呼び出し元が回収終了後に閉じる。
    途中で例外が起きても、一時停止した対象を残さないよう所有対象を強制終了してから例外を伝播させる。
    同期的に待機するため、イベントループ上から呼ぶ場合は別スレッドへ退避させる。
    """
    with _OwnedTree(root, include_root=include_root, known=known, pins=pins) as tree:
        return _stop_owned_tree(tree, timeout)


def _stop_owned_tree(tree: _OwnedTree, timeout: float) -> TreeStopResult:
    finished = False
    try:
        tree.freeze()
        descriptions = {process.pid: describe(process) for process in tree.targets()}
        if sys.platform == "win32" or FORCE_STOP.get():
            tree.kill_all()
        else:
            tree.terminate_gracefully(timeout)
            tree.suspended.clear()
            tree.freeze()
            tree.kill_all()
        residual = wait_until_released(tree.targets(), timeout=timeout)

        if late := tree.scan():
            tree.kill_all()
            residual = wait_until_released(tree.targets(), timeout=timeout)
            tree.unresolve_late(late)
        tree.resolve_suspend_failures()
        finished = True
    finally:
        if not finished:
            for process in tree.targets():
                with contextlib.suppress(psutil.Error, OSError):
                    process.kill()
    return TreeStopResult(tree.targets(), residual, tree.unresolved, descriptions)


class ProcessIdentityPins:
    """最初の所有観測から回収まで、Windowsのプロセス世代を保持する。"""

    def __init__(self) -> None:
        self._handles = contextlib.ExitStack()
        self._retained: dict[tuple[int, str | float], bool] = {}
        self._lock = threading.RLock()
        self._closed = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exception: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._handles.close()

    def retain(self, process: psutil.Process) -> bool:
        with self._lock:
            if self._closed:
                return False
            if sys.platform != "win32":
                # Windows以外ではhandleを保持しない。停止するときは別途、対象の世代を確認する。  # pyfltr: allow-comment
                return process.is_running()
            if (key := process_scan.key(process)) is None:
                return False
            if key not in self._retained:
                self._retained[key] = self._handles.enter_context(process_scan.retain_windows_process(process))
            return self._retained[key]


class _OwnedTree:
    def __init__(
        self,
        root: psutil.Process | None,
        *,
        include_root: bool,
        known: Iterable[psutil.Process],
        pins: ProcessIdentityPins | None,
    ) -> None:
        self._anchors: dict[tuple[int, str | float], psutil.Process] = {}
        self._owned: dict[tuple[int, str | float], psutil.Process] = {}
        self.suspended: set[tuple[int, str | float]] = set()
        self.unresolved: list[str] = []

        self._suspend_failures: dict[tuple[int, str | float], tuple[psutil.Process, str]] = {}
        self._pins = ProcessIdentityPins() if pins is None else pins
        self._owns_pins = pins is None
        root_key = None if root is None else process_scan.key(root)
        if root is not None and root_key is not None:
            if include_root and root.pid != os.getpid():
                self._owned[root_key] = root
            else:
                self._anchors[root_key] = root
        self.add(known)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exception: object) -> None:
        if self._owns_pins:
            self._pins.close()

    def _retain(self, process: psutil.Process) -> bool:
        try:
            retained = self._pins.retain(process)
            if not retained and sys.platform == "win32":
                self._unresolve(f"pid {process.pid} の親世代を終了前に保持できなかった")
            return retained
        except (psutil.Error, OSError) as error:
            self._unresolve(f"pid {process.pid} の親世代を保持できない: {type(error).__name__}: {error}")
            return False

    def targets(self) -> list[psutil.Process]:
        return list(self._owned.values())

    def add(self, processes: Iterable[psutil.Process]) -> list[psutil.Process]:
        added = []
        for process in processes:
            key = process_scan.key(process)
            if key is None or key in self._owned or key in self._anchors or process.pid == os.getpid():
                continue
            self._owned[key] = process
            added.append(process)
        return added

    def freeze(self) -> None:
        for _ in range(_FREEZE_MAX_ROUNDS):
            for key, process in list(self._owned.items()):
                if key in self.suspended:
                    continue
                self.suspended.add(key)
                try:
                    process.suspend()
                except psutil.NoSuchProcess:
                    pass
                except (psutil.Error, OSError) as error:
                    reason = f"pid {process.pid} を一時停止できない: {type(error).__name__}: {error}"
                    self._suspend_failures[key] = (process, reason)
            if not self.scan():
                return
        self._unresolve(f"{_FREEZE_MAX_ROUNDS}回の一時停止と列挙の後も子孫が増え続けた")

    def resolve_suspend_failures(self) -> None:
        """一時停止できなかった対象を、子孫を追跡できなかった可能性に応じて未確定として報告する。

        Windowsでは親の終了後も子の親PIDが残り、終了処理の後の列挙で終了した対象の子まで所有へ加えて終了させている。
        このため、終了処理の後も資源を保持している対象だけを未確定とする（終了中の対象への一時停止はAccessDeniedになる）。
        POSIXでは親を失った子がinitへ付け替わり辿れないため、一時停止できなかった対象は終了した場合も未確定とする。
        """
        for process, reason in self._suspend_failures.values():
            if sys.platform != "win32" or _holds_resources(process):
                self._unresolve(reason)

    def unresolve_late(self, late: list[psutil.Process]) -> None:
        self._unresolve(f"終了処理の後に子孫が見つかった: {[process.pid for process in late]}")

    def _unresolve(self, reason: str) -> None:
        # POSIXでは終了猶予の前後で2回凍結するため、同じ理由を重複して報告しない。
        if reason not in self.unresolved:
            self.unresolved.append(reason)

    def scan(self) -> list[psutil.Process]:
        """所有対象と起点の子孫のうち未所有の対象を所有に加えて返す。列挙の失敗は未確定として記録する。"""
        try:
            found = process_scan.scan_descendants([*self._anchors.values(), *self._owned.values()], retain=self._retain)
        except (psutil.Error, OSError) as error:
            self._unresolve(f"子孫を列挙できない: {type(error).__name__}: {error}")
            return []
        return self.add(found)

    def terminate_gracefully(self, timeout: float) -> None:
        targets = self.targets()
        for process in targets:
            with contextlib.suppress(psutil.Error, OSError):
                process.terminate()
        for process in targets:
            with contextlib.suppress(psutil.Error, OSError):
                process.resume()
        deadline = time.monotonic() + timeout
        while any(_holds_resources(process) for process in self.targets()) and time.monotonic() < deadline:
            time.sleep(_POLL_INTERVAL_SECONDS)
            for process in self.scan():
                with contextlib.suppress(psutil.Error, OSError):
                    process.terminate()

    def kill_all(self) -> None:
        killed: set[int] = set()
        for _ in range(_FREEZE_MAX_ROUNDS):
            for process in self.targets():
                if id(process) in killed:
                    continue
                killed.add(id(process))
                with contextlib.suppress(psutil.Error, OSError):
                    process.kill()
            if not self.scan():
                return


def stop_process_tree(process: subprocess.Popen[Any]) -> list[str]:
    failure = stop_owned_process(process, context="stop_process_tree")
    return [] if failure is None else failure.residual


def stop_owned_process(
    process: subprocess.Popen[Any],
    *,
    context: str,
    known: Iterable[psutil.Process] = (),
    pins: ProcessIdentityPins | None = None,
    output_open: bool = False,
) -> ReclaimError | None:
    """既知の所有対象を回収し、未確認なら再試行用の`ReclaimError`を返す（送出しない）。

    生成側が保持した起点とsnapshotは空の子孫集合も含めて検収する。
    一度も観測されず、既知の親から既に離れた子孫の回収は保証しない。
    `output_open`は、起点の出力の終端を観測する前に待機を打ち切ったこと（時間切れ・中断）を示す。
    出力を引き継いだ子孫が残り得るため、既知の所有がすべて終了していても起点から子孫を辿って回収する。
    """
    known = list(known)
    returncode = process.poll()
    # 生成側が保持した全世代の終了を確認できれば、既知の所有は回収済みである。
    # 通常の短いコマンドごとに、終了済みの親から全OSを再走査する必要はない。
    # 起点の終了はwait済みのPopenで確定している。Windowsのpsutilは終了直後のプロセスを実行中と報告し得るため、起点には問わない。
    if returncode is not None and known and not output_open:
        try:
            if all(target.pid == process.pid or not target.is_running() for target in known):
                _reap_owned_child(process)
                return None
        except psutil.Error, OSError:
            pass

    result = stop_tree_by_pid(process.pid, known=known, pins=pins) if returncode is None else None
    if result is None:
        result = stop_tree(None, known=known, pins=pins)
        if not known:
            result.unresolved.append(f"起点pid {process.pid}の終了前に子孫の所有を確認できなかった")
    # 所有する子はzombie表示でも回収済みとは限らないため、`stop_tree`の判定とは別に直接の待機で回収を確かめる。
    _reap_owned_child(process)
    residual = result.descriptions(exclude_pid=process.pid)
    owned = [target for target in result.residual if target.pid != process.pid]
    if result.unresolved:
        # 生成停止を確認できない場合は、残存一覧にない子孫も再試行で辿れるよう所有対象全体を保持する。
        owned = [target for target in result.targets if target.pid != process.pid]
    if process.poll() is None:
        residual.append(f"{process.pid}: 回収未確認")
        with contextlib.suppress(psutil.Error):
            owned.append(psutil.Process(process.pid))
    if not residual:
        return None
    return ReclaimError(
        residual,
        owned,
        context=context,
        unresolved=result.unresolved,
        child=process if process.poll() is None else None,
    )


def _reap_owned_child(process: subprocess.Popen[Any]) -> bool:
    # 待機の失敗（時間切れ・OSError）は回収を確認できない結果として返し、通常の例外へ置き換えない。
    try:
        process.wait(timeout=RECLAIM_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired, OSError:
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=RECLAIM_TIMEOUT_SECONDS)
    return process.poll() is not None


@contextlib.contextmanager
def process_scope(
    *popenargs: Any,
    close_streams: bool = True,
    known: list[psutil.Process] | None = None,
    pins: ProcessIdentityPins | None = None,
    **kwargs: Any,
) -> Generator[subprocess.Popen[Any]]:
    # Popen.__exit__の無期限waitを避け、停止できない子も上限付きで診断する。
    process = subprocess.Popen(*popenargs, **kwargs)  # pylint: disable=consider-using-with
    owns_pins = pins is None
    pins = ProcessIdentityPins() if pins is None else pins
    known = [] if known is None else known
    known.extend(_retained_root(process.pid, pins))
    try:
        yield process
    finally:
        in_flight = sys.exception()
        try:
            if process.poll() is None or known or in_flight is not None:
                failure = None
                try:
                    failure = stop_owned_process(process, context="process_scope", known=known, pins=pins)
                finally:
                    # 停止処理自体が失敗しても子を残さない。最終待機の時間切れ・終了要求の失敗はここで送出せず、
                    # 停止を確認できない子は停止処理の結果（回収不能）として伝え、通常の時間上限へ置き換えない。
                    if process.poll() is None:
                        with contextlib.suppress(OSError):
                            process.kill()
                        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                            process.wait(timeout=RECLAIM_TIMEOUT_SECONDS)
                if failure is not None and isinstance(in_flight, ReclaimError):
                    in_flight.absorb(failure)
                elif failure is not None:
                    raise failure
        finally:
            with contextlib.ExitStack() as cleanup:
                if owns_pins:
                    cleanup.callback(pins.close)
                if close_streams:
                    for stream in (process.stdin, process.stdout, process.stderr):
                        if stream is not None:
                            cleanup.callback(stream.close)


def _retained_root(pid: int, pins: ProcessIdentityPins) -> list[psutil.Process]:
    try:
        root = psutil.Process(pid)
        return [root] if pins.retain(root) else []
    except psutil.Error, OSError:
        return []


class ProcessCancelled(Exception):
    pass


_CANCELLED: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar("process_tree_cancelled", default=None)


@contextlib.contextmanager
def cancel_scope(cancelled: threading.Event) -> Generator[None]:
    """範囲内の`run_with_timeout`の子（Gitラッパーの子を含む）を、合図で子孫ごと止めて回収する。  pyfltr: allow-comment

    `cancelled`を明示しない呼び出しはこの合図を使い、合図があれば子を止めて`ProcessCancelled`を送出する。
    子の所有は`_OwnedGroup`が持つので、起点が先に終わって親から離れた孫も止める。
    孫の終了を確かめられなければ`ProcessCancelled`ではなく`ReclaimError`を送出する。
    """
    token = _CANCELLED.set(cancelled)
    try:
        yield
    finally:
        _CANCELLED.reset(token)


def cancellation_requested() -> bool:
    cancelled = _CANCELLED.get()
    return cancelled is not None and cancelled.is_set()


def _communicate_until_cancelled(
    process: subprocess.Popen[Any], data: Any, timeout: float | None, cancelled: threading.Event
) -> tuple[Any, Any]:
    deadline = None if timeout is None else time.monotonic() + timeout
    while not cancelled.is_set():
        remaining = 0.2 if deadline is None else min(0.2, deadline - time.monotonic())
        try:
            return process.communicate(data, timeout=max(0, remaining))
        except subprocess.TimeoutExpired as error:
            if remaining <= 0:
                assert timeout is not None
                error.timeout = timeout
                raise
            data = None
    raise ProcessCancelled


class _OwnedGroup:
    """取消できる子の所有を、起点の終了後もカーネルが束ねる単位で持つ。  pyfltr: allow-comment

    起点から子孫を辿る回収は、起点が先に終わると親から離れた孫（出力を保持し続けるGitのssh等）を見失う。
    PIDの一覧を走査して所属を判定する回収も、走査中に入れ替わった子と、リーダースレッドだけが終了した孫を見失う。
    POSIXでは子を新しいプロセスグループ（セッション）の先頭として起動し、`killpg`でグループ全体へ一括して送る。
    起点を待つ（回収する）までPGIDは再利用されないので、強制終了は起点の回収より前に送る。
    強制終了を受けた所属は子を起動できず、所属がすべて終了したこと（ESRCHか、終了済みのzombieだけが残る）で確かめる。
    Windowsでは停止状態の子をJobへ所属させてから再開し、Jobの終了と所属数0で確かめる。
    `setsid`・`setpgid`でグループを離れた子孫と、Jobからの離脱を許した子孫は対象外とする。
    正常に終わった子の子孫は止めない（所有の範囲を時間切れと取消の後始末に限る）。
    """

    def __init__(self, kwargs: dict[str, Any]) -> None:
        self._job: windows_job.WindowsJob | None = None
        self._pgid: int | None = None
        if sys.platform == "win32":
            self._job = windows_job.WindowsJob(kill_on_close=False)
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | windows_job.CREATE_SUSPENDED
        else:
            kwargs["start_new_session"] = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exception: object) -> None:
        if self._job is not None:
            self._job.close()

    def adopt(self, process: subprocess.Popen[Any]) -> None:
        if self._job is None:
            self._pgid = process.pid
            return
        owned: Any = process
        self._job.assign_suspended(int(owned._handle), process.pid)  # pylint: disable=protected-access

    def stop(self, process: subprocess.Popen[Any], *, context: str) -> ReclaimError | None:
        """所属を止め、空になったと確かめられなければ`ReclaimError`を返す（送出しない）。  pyfltr: allow-comment"""
        if self._job is not None:
            try:
                self._job.terminate(timeout=RECLAIM_TIMEOUT_SECONDS)
            except (TimeoutError, OSError) as error:
                reason = f"Windows Jobの所属の終了を確認できない: {type(error).__name__}: {error}"
                return ReclaimError([reason], [], context=context, unresolved=[reason])
            return None
        if self._pgid is None:
            return None
        pgid = self._pgid
        if not FORCE_STOP.get():
            _signal_group(pgid, signal.SIGTERM)
            deadline = time.monotonic() + RECLAIM_TIMEOUT_SECONDS
            while _live_members(pgid) and time.monotonic() < deadline:
                time.sleep(_POLL_INTERVAL_SECONDS)
        _signal_group(pgid, signal.SIGKILL)
        _reap_owned_child(process)
        deadline = time.monotonic() + RECLAIM_TIMEOUT_SECONDS
        while members := _live_members(pgid):
            if time.monotonic() >= deadline:
                reason = f"プロセスグループ{pgid}が強制終了の後も空にならない"
                return ReclaimError([describe(member) for member in members], members, context=context, unresolved=[reason])
            time.sleep(_POLL_INTERVAL_SECONDS)
        return None


def _signal_group(pgid: int, signum: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signum)


def _live_members(pgid: int) -> list[psutil.Process]:
    """グループに残る、終了していない所属を返す。  pyfltr: allow-comment

    強制終了を送った後のグループは子を起動できず所属は減るだけなので、この列挙は所属を見落とさない。
    強制終了の前の列挙は、終了要求の猶予の判定にだけ使う。
    親として回収を待つ所属（subreaperの場合）はここで回収する。
    zombieを回収しないinit（コンテナーの`tail -f /dev/null`など）の下でも空と判定できるよう、終了済みのzombieは除く。
    """
    with contextlib.suppress(ChildProcessError):
        while os.waitpid(-pgid, os.WNOHANG)[0]:
            pass
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return []
    except PermissionError:
        pass
    members = []
    for pid in psutil.pids():
        try:
            if pid == os.getpid() or os.getpgid(pid) != pgid:
                continue
            member = psutil.Process(pid)
        except psutil.Error, OSError:
            continue
        if not _exited(member):
            members.append(member)
    return members


def _exited(process: psutil.Process) -> bool:
    """終了したか（回収を待つだけのzombieを含む）。  pyfltr: allow-comment

    Linuxではリーダースレッドだけが終了し他のスレッドが動くプロセスもzombieと表示されるため、スレッド数で区別する。
    """
    try:
        if process.status() != psutil.STATUS_ZOMBIE:
            return False
        return not sys.platform.startswith("linux") or process.num_threads() <= 1
    except psutil.NoSuchProcess:
        return True
    except psutil.Error, OSError:
        return False


def _known_ended(known: list[psutil.Process]) -> bool:
    for target in known:
        try:
            target.wait(timeout=RECLAIM_TIMEOUT_SECONDS)
        except psutil.NoSuchProcess:
            continue
        except psutil.TimeoutExpired, psutil.Error, OSError:
            return False
    return True


def _stop_abandoned(
    process: subprocess.Popen[Any], *, known: list[psutil.Process], pins: ProcessIdentityPins, group: _OwnedGroup | None
) -> ReclaimError | None:
    """出力の終端を観測せずに待機を打ち切った子を、所有の単位（あれば）と起点の子孫ごと止める。  pyfltr: allow-comment

    所有の単位は起点を回収する前に止める（POSIXのPGIDは起点の回収までは再利用されない）。
    所有の単位を止め終えた後は、起点から子孫を辿り直さない（Windowsでは終了した親の世代を保持できず未確定と誤る）。
    取消でも孫の終了を確かめられなければ`ReclaimError`を返し、呼び出し元は通常の取消の完了と区別して送出する。
    """
    group_failure = None if group is None else group.stop(process, context="run_with_timeout")
    if group is not None and group_failure is None and sys.platform == "win32" and _known_ended(known):
        # Windowsのpsutilは終了直後のプロセスを実行中と報告し、終了した親の世代も保持できない。  pyfltr: allow-comment
        # Jobの所属数0を確かめた後は、観測済みの子孫の終了をプロセスのhandleの待機で確かめる。  pyfltr: allow-comment
        return None if _reap_owned_child(process) else stop_owned_process(process, context="run_with_timeout")
    # グループを止め終えたら、出力を保持する子孫は残らない。起点と観測済みの子孫だけを回収する。  pyfltr: allow-comment
    output_open = group is None or group_failure is not None
    failure = stop_owned_process(process, context="run_with_timeout", known=known, pins=pins, output_open=output_open)
    if failure is None:
        return group_failure
    if group_failure is not None:
        failure.absorb(group_failure)
    return failure


def run_with_timeout(
    *popenargs: Any,
    input: Any = None,  # pylint: disable=redefined-builtin  # subprocess.runの公開引数とそろえる
    capture_output: bool = False,
    timeout: float | None = None,
    check: bool = False,
    cancelled: threading.Event | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    if cancelled is None:
        cancelled = _CANCELLED.get()
    if cancelled is not None and cancelled.is_set():
        raise ProcessCancelled
    if input is not None:
        if kwargs.get("stdin") is not None:
            raise ValueError("stdinとinputは同時に指定できない")
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
            raise ValueError("capture_outputとstdout・stderrは同時に指定できない")
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    known: list[psutil.Process] = []
    with contextlib.ExitStack() as stack:
        pins = stack.enter_context(ProcessIdentityPins())
        group = None if cancelled is None else stack.enter_context(_OwnedGroup(kwargs))
        process = stack.enter_context(process_scope(*popenargs, known=known, pins=pins, **kwargs))
        if group is not None:
            group.adopt(process)
        try:
            stdout, stderr = (
                process.communicate(input, timeout=timeout)
                if cancelled is None
                else _communicate_until_cancelled(process, input, timeout, cancelled)
            )
        except ProcessCancelled as cancel:
            if (failure := _stop_abandoned(process, known=known, pins=pins, group=group)) is not None:
                raise failure from cancel
            raise
        except subprocess.TimeoutExpired as error:
            if (failure := _stop_abandoned(process, known=known, pins=pins, group=group)) is not None:
                raise failure from error
            try:
                stdout, stderr = process.communicate(timeout=RECLAIM_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                # 一度も観測できずに切り離された子孫が出力を保持し続ける場合も、時間上限を守って戻る。  pyfltr: allow-comment
                stdout = stderr = None
            encoding = kwargs.get("encoding") or "utf-8"
            error.output = stdout.encode(encoding) if isinstance(stdout, str) else stdout
            error.stderr = stderr.encode(encoding) if isinstance(stderr, str) else stderr
            raise
    returncode = process.returncode
    assert returncode is not None
    if check and returncode:
        raise subprocess.CalledProcessError(returncode, process.args, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(process.args, returncode, stdout, stderr)


def collect_descendants(
    pid: int | None, *, pins: ProcessIdentityPins | None = None, include_root: bool = False
) -> list[psutil.Process]:
    """`pid`を起点とする子孫プロセスを列挙する。

    起点プロセスが存在しない場合と、権限などで列挙できない場合は空リストを返す。
    回収は委譲の付随処理であり、列挙できないことを委譲の失敗として扱わない。
    `pins`を指定した場合は、親世代を保持できた子孫だけを返し、最終回収まで保持を続ける。
    生成側が`include_root=True`を指定すると、起点の所有と空の子孫snapshotも終了後へ保持できる。
    """
    if pid is None:
        return []
    try:
        root = psutil.Process(pid)
        if pins is not None and not pins.retain(root):
            return []
        children = process_scan.descendants_of(root)
        retained = children if pins is None else [process for process in children if pins.retain(process)]
        return [root, *retained] if include_root else retained
    except psutil.Error, OSError:
        return []


def reclaim_descendants(descendants: list[psutil.Process], *, timeout: float = RECLAIM_TIMEOUT_SECONDS) -> list[str]:
    """列挙済みの子孫プロセスを終了させ、回収できなかった対象の記述を返す。

    記述はPIDと起動コマンドで構成する。起動コマンドは終了要求より前に取得する。
    終了後のプロセスからはその起動コマンドを取得できないためである。
    同期的に待機するため、イベントループ上から呼ぶ場合は別スレッドへ退避させる。
    """
    if not descendants:
        return []
    descriptions = {process.pid: describe(process) for process in descendants}
    return [descriptions[process.pid] for process in reclaim_processes(descendants, timeout=timeout)]


def reclaim_processes(targets: list[psutil.Process], *, timeout: float = RECLAIM_TIMEOUT_SECONDS) -> list[psutil.Process]:
    """列挙済みのプロセスへ終了要求と強制終了を順に送り、資源を保持したまま残った対象を返す。

    対象は呼び出し元が自ら起動したプロセスの子孫として列挙済みのものに限る。
    `psutil.Process`は列挙時の起動時刻を保持し、PIDが別のプロセスへ再利用された場合はシグナルを送らない。
    このため、残った対象をそのまま再度渡して回収を再試行できる。
    同期的に待機するため、イベントループ上から呼ぶ場合は別スレッドへ退避させる。
    """
    if not targets:
        return []
    for process in targets:
        with contextlib.suppress(psutil.Error, OSError):
            process.terminate()
    alive = wait_until_released(targets, timeout=timeout)
    for process in alive:
        with contextlib.suppress(psutil.Error, OSError):
            process.kill()
    return wait_until_released(alive, timeout=timeout)


def reclaim_unreaped(targets: list[psutil.Process], *, timeout: float = RECLAIM_TIMEOUT_SECONDS) -> list[psutil.Process]:
    """回収を確認できなかった直接の子へ強制終了を送り、同じPID世代が消えるまで上限付きで待って、残る対象を返す。

    スレッドグループのリーダーだけが終了した多スレッドの子はzombieと表示されたまま他のスレッドが動くため、
    `reclaim_processes`の資源保持判定（zombie除外）を使わない。親でない側からは回収（待機）できないため、
    PID世代の消滅で回収を確かめる。`psutil.Process`は起動時刻を保持し、PIDの再利用先へシグナルを送らない。
    """
    for process in targets:
        with contextlib.suppress(psutil.Error, OSError):
            process.kill()
    remaining = list(targets)
    deadline = time.monotonic() + timeout
    while remaining:
        remaining = [process for process in remaining if process.is_running()]
        if not remaining or time.monotonic() >= deadline:
            break
        time.sleep(_POLL_INTERVAL_SECONDS)
    return remaining


def wait_until_released(targets: list[psutil.Process], *, timeout: float) -> list[psutil.Process]:
    remaining = list(targets)
    deadline = time.monotonic() + timeout
    while remaining:
        remaining = [process for process in remaining if _holds_resources(process)]
        if not remaining or time.monotonic() >= deadline:
            break
        time.sleep(_POLL_INTERVAL_SECONDS)
    return remaining


def _holds_resources(process: psutil.Process) -> bool:
    """対象が資源を保持しているかを返す。

    終了済みで親による回収を待つだけの状態（zombie）は解放済みとして扱う。
    この状態はポート、ファイルロックおよびメモリーを保持せず、本モジュールが回収する対象に当たらない。
    起点プロセスの終了により親を失った子孫は、initが回収するまでの間だけこの状態になる。
    """
    try:
        return process.is_running() and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.Error, OSError:
        return False


def describe(process: psutil.Process) -> str:
    try:
        name = process.name()
    except psutil.Error, OSError:
        return str(process.pid)
    return f"{process.pid}: {name}"


def log_residual(residual: list[str], *, context: str, retryable: bool = True) -> None:
    """回収できなかった子孫プロセスを診断へ残す。

    回収の失敗は委譲の失敗として扱わないため、呼び出し元の終了処理は継続する。
    `retryable`は、同じ停止操作の再実行で回収を再試行できるかを示す。
    """
    if residual:
        _LOG.warning("%s", residual_message(residual, context=context, retryable=retryable))


def residual_message(residual: list[str], *, context: str, retryable: bool = True) -> str:
    if retryable:
        unresolved = (
            "「生成の停止を確認できない」がある場合は、一覧に無い子孫が残っている可能性があるため、"
            "同じ停止操作を再実行して回収を再試行し、残れば同じ手順で確かめる"
        )
    else:
        # 再試行を終えて解放済みのため、停止操作の再実行では回収されない。
        unresolved = (
            "所有は解放済みで停止操作を再実行しても回収されないため、"
            "`ps -o pid,ppid,lstart,comm -e`などで一覧のPIDの後に起動した不要なプロセスを探して同じ手順で終了させる"
        )
    return (
        f"委譲先の子孫プロセスを回収できませんでした: context={context} residual={residual}。"
        "次の操作: 一覧のPIDと実行ファイル名で対象を確かめ、不要なら終了させる"
        "（POSIXは`kill -KILL <PID>`、Windowsは`taskkill /PID <PID> /T /F`）。"
        f"{unresolved}"
    )


async def close_pipes(process: asyncio.subprocess.Process) -> None:
    """終了した子の標準入出力のパイプを閉じ、閉じ終えるまで待つ。  pyfltr: allow-comment

    `wait`は子の終了で戻り、パイプの切断を待たない。
    孫が標準出力を引き継いで持つ間に呼び出し側の`asyncio.run`がイベントループを閉じると、閉じていないtransportが残る。
    WindowsではそのtransportのGC時に`ValueError: I/O operation on closed pipe`が出る。
    """
    transport = getattr(process, "_transport", None)
    if transport is None:
        return
    transport.close()
    # pyfltr: allow-comment パイプの切断の通知はclose()の後の反復で届く。
    await asyncio.sleep(0)
