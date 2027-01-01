"""終了要求の前に1回だけ列挙した一覧で回収を完了と判断してはならない。
列挙の後に起動した子孫は一覧に含まれず、親の終了後は起点から辿れなくなるためである。
対象の特定は起点PIDからの子孫関係だけを根拠とする。
プロセス名の部分一致とパターン一致で対象集合を広げない。 pyfltr: allow-comment(判断の理由)
"""

import contextlib
import contextvars
import dataclasses
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Iterable
from typing import Any, Self
lazy import asyncio
lazy import logging

lazy import psutil

lazy from agent_toolkit._common import process_scan, windows_job

RECLAIM_TIMEOUT_SECONDS = 5.0
"""既存のCodex App Serverの終了待機と同じ値を用い、委譲先セッションの終了が延びる上限をそろえる。
pyfltr: allow-comment(判断の理由)
"""

KERNEL_WAIT_SECONDS = 1.0

_POLL_INTERVAL_SECONDS = 0.05

_FREEZE_MAX_ROUNDS = 10


@dataclasses.dataclass
class TreeStopResult:
    targets: list[psutil.Process]
    residual: list[psutil.Process]
    unresolved: list[str]
    _descriptions: dict[int, str] = dataclasses.field(default_factory=dict)

    def describe_residual(self, process: psutil.Process) -> str:
        return self._descriptions.get(process.pid) or describe(process)

    def descriptions(self, *, exclude_pid: int | None = None) -> list[str]:
        residual = [self.describe_residual(process) for process in self.residual if process.pid != exclude_pid]
        return residual + self.unresolved_descriptions()

    def unresolved_descriptions(self) -> list[str]:
        return [f"生成の停止を確認できない: {reason}" for reason in self.unresolved]


class ReclaimError(RuntimeError):
    """任意機能の失敗を吸収する既存の`except`節（`OSError`、`subprocess.SubprocessError`）に捕まらないよう、
    `RuntimeError`の派生にする。 pyfltr: allow-comment(判断の理由)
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
        self.processes = list(result.targets if self.unresolved else result.residual)
        residual = [result.describe_residual(process) for process in result.residual if process.pid != self._child_pid()]
        # ゾンビ表示の直接の子は`stop_tree`の生存判定から外れるため、回収の完了を直接の待機で確かめる。
        # pyfltr: allow-comment(判断の理由)
        if self.child is not None:
            if _reap_owned_child(self.child):
                self.child = None
            else:
                residual.append(f"{self.child.pid}: 回収未確認")
        self.residual = residual + [f"生成の停止を確認できない: {reason}" for reason in self.unresolved]
        return self.residual

    def only_waits_in_kernel(self) -> bool:
        """残るものが全て、強制終了を受けて消えるのを待つだけなら真。
        多スレッドの対象では、代表のスレッドがゾンビになった後もほかのスレッドがカーネル内の待ちで残る。
        pyfltr: allow-comment(外部制約)
        """
        return (
            bool(self.processes)
            and not self.unresolved
            and all(not _holds_resources(process) or _killed_in_kernel(process) for process in self.processes)
        )

    def _child_pid(self) -> int | None:
        return None if self.child is None else self.child.pid


def stop_tree_by_pid(pid: int, **kwargs: Any) -> TreeStopResult | None:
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
    allow_kernel_wait: bool = False,
    graced: psutil.Process | None = None,
) -> TreeStopResult:
    """`allow_kernel_wait`は、強制終了を受けてカーネル内の待ちで残るものを`residual`から除く。
    消えたことを続けて確かめる呼び出し元は使わない。
    `graced`は終了の猶予を先に与えた対象で、これだけがカーネル内の待ちで残れば、終了要求の猶予を打ち切る。
    pyfltr: allow-comment(判断の理由)
    """
    with _OwnedTree(root, include_root=include_root, known=known, pins=pins) as tree:
        return _stop_owned_tree(tree, timeout, allow_kernel_wait, graced)


def _stop_owned_tree(
    tree: _OwnedTree, timeout: float, allow_kernel_wait: bool, graced: psutil.Process | None
) -> TreeStopResult:
    finished = False
    wait = _wait_until_killed if allow_kernel_wait else wait_until_released
    try:
        tree.freeze()
        descriptions = {process.pid: describe(process) for process in tree.targets()}
        if sys.platform == "win32" or FORCE_STOP.get():
            tree.kill_all()
        else:
            tree.terminate_gracefully(timeout, graced)
            tree.suspended.clear()
            tree.freeze()
            tree.kill_all()
        residual = wait(tree.targets(), timeout=timeout)

        if late := tree.scan():
            tree.kill_all()
            residual = wait(tree.targets(), timeout=timeout)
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
        self._childless: set[tuple[int, str | float] | None] = set()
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
            return self._pins.retain(process)
        except (psutil.Error, OSError) as error:
            self._unresolve(f"pid {process.pid} の親世代を保持できない: {type(error).__name__}: {error}")
            return False

    def _unretained(self, process: psutil.Process, childless: bool) -> None:
        if childless:
            # 終わったプロセスは子を増やさない。列挙し続けると、同じPIDを再利用した無関係なプロセスの子を数える。
            # pyfltr: allow-comment(外部制約)
            self._childless.add(process_scan.key(process))
            return
        self._unresolve(f"pid {process.pid} の親世代を終了前に保持できなかった")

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
        """Windowsでは親の終了後も子の親PIDが残り、終了処理の後の列挙で終了した対象の子まで所有へ加えて終了させている。
        POSIXでは親を失った子がinitへ付け替わり辿れないため、一時停止できなかった対象は終了した場合も未確定とする。
        pyfltr: allow-comment(外部制約)
        """
        for process, reason in self._suspend_failures.values():
            if sys.platform != "win32" or _holds_resources(process):
                self._unresolve(reason)

    def unresolve_late(self, late: list[psutil.Process]) -> None:
        self._unresolve(f"終了処理の後に子孫が見つかった: {[process.pid for process in late]}")

    def _unresolve(self, reason: str) -> None:
        if reason not in self.unresolved:
            self.unresolved.append(reason)

    def scan(self) -> list[psutil.Process]:
        try:
            parents = [process for key, process in (self._anchors | self._owned).items() if key not in self._childless]
            found = process_scan.scan_descendants(parents, retain=self._retain, unretained=self._unretained)
        except (psutil.Error, OSError) as error:
            self._unresolve(f"子孫を列挙できない: {type(error).__name__}: {error}")
            return []
        return self.add(found)

    def terminate_gracefully(self, timeout: float, graced: psutil.Process | None) -> None:
        targets = self.targets()
        for process in targets:
            with contextlib.suppress(psutil.Error, OSError):
                process.terminate()
        for process in targets:
            with contextlib.suppress(psutil.Error, OSError):
                process.resume()
        moved = time.monotonic()
        deadline = moved + timeout
        while (holding := [process for process in self.targets() if _holds_resources(process)]) and time.monotonic() < deadline:
            if holding != [graced] or not _waits_in_kernel(holding[0]):
                moved = time.monotonic()
            elif time.monotonic() - moved >= KERNEL_WAIT_SECONDS:
                return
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
    known = list(known)
    returncode = process.poll()
    # Windowsのpsutilは終了直後のプロセスを実行中と報告し得るため、起点には問わない。 pyfltr: allow-comment(外部制約)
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
    _reap_owned_child(process)
    residual = result.descriptions(exclude_pid=process.pid)
    owned = [target for target in result.residual if target.pid != process.pid]
    if result.unresolved:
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
    # Popen.__exit__の無期限waitを避け、停止できない子も上限付きで診断する。 pyfltr: allow-comment(判断の理由)
    process = subprocess.Popen(*popenargs, **kwargs)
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


class CommandTimeoutError(subprocess.TimeoutExpired, OSError):
    """`TimeoutError`は継がない。待つ側の`except TimeoutError`が、自分の待ち時間の期限切れと取り違えるためである。
    pyfltr: allow-comment(判断の理由)
    """


_CANCELLED: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar("process_tree_cancelled", default=None)


@contextlib.contextmanager
def cancel_scope(cancelled: threading.Event) -> Generator[None]:
    with _CANCELLED.set(cancelled):
        yield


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
    """起点から子孫を辿る回収は、起点が先に終わると親から離れた孫（出力を保持し続けるGitのssh等）を見失う。
    PIDの一覧を走査して所属を判定する回収も、走査中に入れ替わった子と、リーダースレッドだけが終了した孫を見失う。
    起点を待つ（回収する）までPGIDは再利用されないので、強制終了は起点の回収より前に送る。
    pyfltr: allow-comment(判断の理由)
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
        self._job.assign_suspended(int(owned._handle), process.pid)

    def stop(self, process: subprocess.Popen[Any], *, context: str) -> ReclaimError | None:
        if self._job is not None:
            try:
                self._job.terminate(timeout=RECLAIM_TIMEOUT_SECONDS)
            except (TimeoutError, OSError) as error:
                reason = f"Windows Jobの所属の終了を確認できない: {type(error).__name__}: {error}"
                return ReclaimError([reason], [], context=context, unresolved=[reason])
            return None
        return None if self._pgid is None else stop_process_group(process, context=context, force=FORCE_STOP.get())


def stop_process_group(process: subprocess.Popen[Any], *, context: str, force: bool = False) -> ReclaimError | None:
    pgid = process.pid
    if not force:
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
    """ゾンビを回収しないinit（コンテナーの`tail -f /dev/null`など）の下でも空と判定できるよう、終了済みのゾンビは除く。
    pyfltr: allow-comment(判断の理由)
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
    """Linuxではリーダースレッドだけが終了し他のスレッドが動くプロセスもゾンビと表示されるため、スレッド数で区別する。
    pyfltr: allow-comment(外部制約)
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
    """所有の単位を止め終えた後は、起点から子孫を辿り直さない（Windowsでは終了した親の世代を保持できず未確定と誤る）。
    pyfltr: allow-comment(判断の理由)
    """
    group_failure = None if group is None else group.stop(process, context="run_with_timeout")
    if group is not None and group_failure is None and sys.platform == "win32" and _known_ended(known):
        # Windowsのpsutilは終了直後のプロセスを実行中と報告し、終了した親の世代も保持できない。
        # pyfltr: allow-comment(外部制約)
        return None if _reap_owned_child(process) else stop_owned_process(process, context="run_with_timeout")
    output_open = group is None or group_failure is not None
    failure = stop_owned_process(process, context="run_with_timeout", known=known, pins=pins, output_open=output_open)
    if failure is None:
        return group_failure
    if group_failure is not None:
        failure.absorb(group_failure)
    return failure


def run_with_timeout(
    *popenargs: Any,
    input: Any = None,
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
                stdout = stderr = None
            encoding = kwargs.get("encoding") or "utf-8"
            raise CommandTimeoutError(
                error.cmd,
                error.timeout,
                output=stdout.encode(encoding, "replace") if isinstance(stdout, str) else stdout,
                stderr=stderr.encode(encoding, "replace") if isinstance(stderr, str) else stderr,
            ) from None
    returncode = process.returncode
    assert returncode is not None
    if check and returncode:
        raise subprocess.CalledProcessError(returncode, process.args, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(process.args, returncode, stdout, stderr)


def collect_descendants(
    pid: int | None, *, pins: ProcessIdentityPins | None = None, include_root: bool = False
) -> list[psutil.Process]:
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
    """起動コマンドは終了要求より前に取得する。
    終了後のプロセスからはその起動コマンドを取得できないためである。 pyfltr: allow-comment(判断の理由)
    """
    if not descendants:
        return []
    descriptions = {process.pid: describe(process) for process in descendants}
    return [descriptions[process.pid] for process in reclaim_processes(descendants, timeout=timeout)]


def reclaim_processes(
    targets: list[psutil.Process], *, timeout: float = RECLAIM_TIMEOUT_SECONDS, allow_kernel_wait: bool = False
) -> list[psutil.Process]:
    if not targets:
        return []
    for process in targets:
        with contextlib.suppress(psutil.Error, OSError):
            process.terminate()
    alive = wait_until_released(targets, timeout=timeout)
    for process in alive:
        with contextlib.suppress(psutil.Error, OSError):
            process.kill()
    return (_wait_until_killed if allow_kernel_wait else wait_until_released)(alive, timeout=timeout)


def reclaim_unreaped(targets: list[psutil.Process], *, timeout: float = RECLAIM_TIMEOUT_SECONDS) -> list[psutil.Process]:
    """スレッドグループのリーダーだけが終了した多スレッドの子はゾンビと表示されたまま他のスレッドが動くため、
    `reclaim_processes`の資源保持判定（ゾンビ除外）を使わない。 pyfltr: allow-comment(判断の理由)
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


def _wait_until_killed(targets: list[psutil.Process], *, timeout: float) -> list[psutil.Process]:
    """強制終了を受けたプロセスは、カーネル内の待ちが終わるまで残っても、自分のコードをもう実行しない。
    pyfltr: allow-comment(外部制約)
    """
    remaining = wait_until_released(targets, timeout=min(timeout, KERNEL_WAIT_SECONDS))
    deadline = time.monotonic() + timeout - KERNEL_WAIT_SECONDS
    while remaining := [process for process in remaining if _holds_resources(process) and not _killed_in_kernel(process)]:
        if time.monotonic() >= deadline:
            break
        time.sleep(_POLL_INTERVAL_SECONDS)
    return remaining


def _waits_in_kernel(process: psutil.Process) -> bool:
    try:
        return process.status() == psutil.STATUS_DISK_SLEEP
    except psutil.Error, OSError:
        return False


def _killed_in_kernel(process: psutil.Process) -> bool:
    if not _waits_in_kernel(process):
        return False
    try:
        process.kill()
    except psutil.Error, OSError:
        return False
    logging.getLogger(__name__).info("process_killed_in_kernel_wait process=%s", describe(process))
    return True


def _holds_resources(process: psutil.Process) -> bool:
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
    if residual:
        logging.getLogger(__name__).warning("%s", residual_message(residual, context=context, retryable=retryable))


def residual_message(residual: list[str], *, context: str, retryable: bool = True) -> str:
    if retryable:
        unresolved = (
            "「生成の停止を確認できない」がある場合は、一覧に無い子孫が残っている可能性があるため、"
            "同じ停止操作を再実行して回収を再試行し、残れば同じ手順で確かめる"
        )
    else:
        unresolved = (
            "所有は解放済みで停止操作を再実行しても回収されないため、"
            "`ps -o pid,ppid,lstart,comm -e`などで一覧のPIDの後に起動した不要なプロセスを探して同じ手順で終了させる"
        )
    return (
        f"起動した子孫プロセスを回収できませんでした: context={context} residual={residual}。"
        "次の操作: 一覧のPIDと実行ファイル名で対象を確かめ、不要なら終了させる"
        "（POSIXは`kill -KILL <PID>`、Windowsは`taskkill /PID <PID> /T /F`）。"
        f"{unresolved}"
    )


async def close_pipes(process: asyncio.subprocess.Process) -> None:
    """`wait`は子の終了で戻り、パイプの切断を待たない。
    孫が標準出力を引き継いで持つ間に呼び出し側の`asyncio.run`がイベントループを閉じると、閉じていない
    トランスポートが残る。 pyfltr: allow-comment(外部制約)
    """
    transport = getattr(process, "_transport", None)
    if transport is None:
        return
    transport.close()
    await asyncio.sleep(0)
