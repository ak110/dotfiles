"""`atk serve`の実行時の処理（同期処理の並列数の制限、停止要求中の応答、定期同期、起動と停止の手続き）。"""

import asyncio
import contextlib
import datetime
import json
import logging
import threading
import time
import typing

import quart

from agent_toolkit._atk import git_sync as _git_sync
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import read_thread, remote_reads, sessions_models
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.serve import timings as _timings
from agent_toolkit._atk.serve import wi_operations as _wi_operations
from agent_toolkit._atk.ssh import ssh_transport
from agent_toolkit._atk.wi import archive_writer, background_sync
from agent_toolkit._common.async_operations import finish_task

logger = logging.getLogger(__name__)

_BACKGROUND_SYNC_INTERVAL_SECONDS = 60.0
"""定期バックグラウンド更新の間隔。

`atk wi process-loop`が10分間隔で更新する先例に対し、
Web UIはエンドユーザーが画面を閲覧する前提のため短く取る。
"""

_SYNC_RETRY_INTERVAL_SECONDS = 5.0


SSE_HEARTBEAT_SEC = 15.0
"""3画面のSSEがheartbeatを送る間隔。

中継するリバースプロキシの無通信タイムアウト（Apacheは指定が無ければ300秒）より十分短く保つ。
heartbeatはスクリプトから観測できる名前付きイベントで送り、ブラウザーが無通信を判定する根拠とする。
"""


SSE_STALL_SEC = SSE_HEARTBEAT_SEC * 3
"""ブラウザーがSSEを再接続するまでの無通信時間。heartbeat 3回分の欠落を接続の停止とみなす。"""


def _log_worker_failure(operation: str, error: BaseException) -> None:
    if isinstance(error, _git_sync.RepoLockTimeoutError):
        logger.warning("%sに失敗しました: %s", operation, error.reason)
    else:
        logger.error("%sに失敗しました: %s", operation, error, exc_info=error)


def _invoke_worker[R](function: typing.Callable[[], R]) -> R:
    try:
        return function()
    except SystemExit as error:
        raise _wi_operations.WebApiInputError(
            "処理に失敗しました。失敗理由はサーバーの標準エラー出力で確認する。"
            "user serviceで起動した場合とWindowsでは`atk serve logs`を実行する"
        ) from error


class BoundedWorkers:
    """要求がキャンセルされた後も、同期処理が完了するまで同時実行枠を保持する。"""

    def __init__(self, limit: int, *, read_only: bool = False) -> None:
        self._read_only = read_only
        self._semaphore = asyncio.Semaphore(limit)
        self._detached: set[asyncio.Task[typing.Any]] = set()

    def _finish_detached(self, task: asyncio.Task[typing.Any]) -> None:
        self._detached.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            _log_worker_failure(task.get_name(), error)

    async def run[**P, R](self, function: typing.Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
        """同期関数を、同時実行数を制限したスレッドで実行する。"""

        def invoke() -> R:
            return _invoke_worker(lambda: function(*args, **kwargs))

        async def run_worker() -> R:
            if self._read_only:
                return await read_thread.run(invoke)
            return await asyncio.to_thread(invoke)

        task = asyncio.create_task(self._run_in_slot(run_worker, time.perf_counter()))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            operation = getattr(function, "__qualname__", type(function).__qualname__)
            task.set_name(f"要求の中断後の{operation}")
            self._detached.add(task)
            task.add_done_callback(self._finish_detached)
            raise

    async def run_periodic(
        self, function: typing.Callable[[typing.Callable[[], bool]], bool | None], stop: threading.Event
    ) -> bool | None:
        """未着手なら取り消し、開始済みなら同期関数の完了まで待つ。  pyfltr: allow-comment"""

        async def run_worker() -> bool | None:
            lock = threading.Lock()
            started = abandoned = False

            def begin() -> bool:
                nonlocal started
                with lock:
                    if abandoned or stop.is_set():
                        return False
                    started = True
                    return True

            ref_stop = threading.Event()
            with background_sync.REF_STOP.set(ref_stop):
                task = asyncio.create_task(asyncio.to_thread(_invoke_worker, lambda: function(begin)))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                with lock:
                    abandoned = True
                    if not started:
                        task.cancel()
                # 短いref更新は完了を待ち、フックが戻らなければGit自身にロックを解放させる。  # pyfltr: allow-comment
                timer = asyncio.get_running_loop().call_later(1.0, ref_stop.set)
                try:
                    await finish_task(task)
                except Exception as error:  # noqa: BLE001  # 停止時の失敗は記録し、元の中断を伝える
                    _log_worker_failure("停止時の定期Git同期", error)
                finally:
                    timer.cancel()
                raise

        return await self._run_in_slot(run_worker, time.perf_counter())

    async def _run_in_slot[R](self, run_worker: typing.Callable[[], typing.Awaitable[R]], queued_at: float) -> R:
        timing = _timings.CURRENT.get()
        async with self._semaphore:
            started = time.perf_counter()
            if timing is not None:
                timing.queue_ms += (started - queued_at) * 1000
            try:
                return await run_worker()
            finally:
                if timing is not None:
                    timing.work_ms += (time.perf_counter() - started) * 1000


SHUTDOWN_RESPONSE_BODY = json.dumps(
    {
        "error": "atk serveが停止処理中のため、結果を確認できません。追加や保存などの操作は、終わっている場合があります。"
        "atk serveの再起動後に最新の内容を確かめ、反映されていない時だけやり直してください。",
        "code": "shutdown",
    },
    ensure_ascii=False,
).encode("utf-8")


def _fixed_http1_body_length(scope: dict[str, typing.Any], response: dict[str, typing.Any]) -> int | None:
    status = response["status"]
    method = scope.get("method")
    if (
        scope.get("http_version") not in {"1.0", "1.1"}
        or method == "HEAD"
        or status < 200
        or status in {204, 304}
        or (method == "CONNECT" and status < 300)
    ):
        return None
    headers = {name.lower(): value for name, value in response.get("headers", ())}
    if b"transfer-encoding" in headers:
        return None
    length = headers.get(b"content-length", b"").split(b",", 1)[0].strip()
    return int(length) if length.isdigit() else None


async def _send_shutdown(send: typing.Any) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 503,
            "headers": [(b"content-type", b"application/json; charset=utf-8")],
        }
    )
    await send({"type": "http.response.body", "body": SHUTDOWN_RESPONSE_BODY, "more_body": False})


def respond_before_encryption(inner: typing.Any, shutdown: asyncio.Event) -> typing.Any:
    """停止時のキャンセルを、復号した要求の応答として返す。受信途中の停止は外側で扱う。  pyfltr: allow-comment"""

    async def respond(scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        if scope.get("type") != "http":
            await inner(scope, receive, send)
            return
        started = False

        async def track(message: dict[str, typing.Any]) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await inner(scope, receive, track)
        except asyncio.CancelledError:
            if started or not shutdown.is_set():
                raise
            await _send_shutdown(send)

    return respond


class ShutdownAwareAsgi:
    """停止要求が先なら処理中のHTTPリクエストを打ち切り、応答を完了する。  pyfltr: allow-comment

    hypercornは停止時に`server.wait_closed()`で全接続の終了を待ってから`graceful_timeout`を適用するため、
    処理に時間のかかるリクエスト（一覧・検索の走査やリモート取得）が接続を保持すると停止がその完了まで待つ。
    アプリのASGI呼び出しの1箇所で打ち切り、今後加えるハンドラーも書き足さずに対象とする。
    応答を開始していないリクエストには503を返す。`BoundedWorkers.run`は`asyncio.shield`で同期処理の完了を保つため、
    WIの変更処理はリクエストを打ち切っても途中で止まらない。
    """

    def __init__(self, inner: typing.Any, shutdown: asyncio.Event) -> None:
        self._inner = inner
        self._shutdown = shutdown

    async def __call__(self, scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        if scope.get("type") != "http":
            await self._inner(scope, receive, send)
            return
        completed = False
        remaining: int | None = None
        starting: asyncio.Future[None] | None = None

        async def tracked_send(message: dict[str, typing.Any]) -> None:
            nonlocal completed, remaining, starting
            message_type = message.get("type")
            if message_type == "http.response.start":
                remaining = _fixed_http1_body_length(scope, message)
                # 途中で打ち切ると、Hypercornは応答の開始前の状態に残り、本文の終端を例外にする。  # pyfltr: allow-comment
                starting = asyncio.ensure_future(send(message))
                await asyncio.shield(starting)
                return
            if message_type == "http.response.body" and not message.get("more_body", False):
                completed = True
            await send(message)
            if remaining is not None and message_type == "http.response.body":
                remaining -= len(message.get("body", b""))

        request_task = asyncio.ensure_future(self._inner(scope, receive, tracked_send))
        stop_task = asyncio.ensure_future(self._shutdown.wait())
        try:
            await asyncio.wait({request_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            request_task.cancel()
            raise
        finally:
            stop_task.cancel()
        if request_task.done():
            request_task.result()
            return
        request_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await request_task
        if completed:
            return
        if starting is None:
            await _send_shutdown(send)
            return
        await starting
        if remaining is not None and remaining > 0:
            # pyfltr: allow-comment 正常終端を送るとh11が本文長不足を検出する。Hypercornに接続を閉じさせる。
            return
        await send({"type": "http.response.body", "body": b"", "more_body": False})


class ServeRuntime:
    """Webハンドラ間で共有する操作・ワーカー・同期タスクを保持する。

    `workers`はWIの変更とGit同期、`read_workers`は一覧・詳細・候補の参照に使う。
    変更と同期は`repo_lock`を最大30秒待つため、同じ枠を共有すると参照が更新の完了を待つ。
    参照はローカルの保存済み内容だけを読み、古い表示を許容する要件のため枠を分ける。
    """

    def __init__(
        self,
        operations: _wi_operations.Operations,
        workers: BoundedWorkers,
        state: serve_state.ServeState,
        *,
        read_workers: BoundedWorkers | None = None,
        timing_log: _timings.TimingLog | None = None,
    ) -> None:
        self.operations = operations
        self.workers = workers
        self.read_workers = read_workers if read_workers is not None else workers
        self.state = state
        self.timing_log = timing_log if timing_log is not None else _timings.TimingLog(None)
        self.warmup_task: asyncio.Task[None] | None = None
        self.sync_task: asyncio.Task[bool] | None = None
        self.background_task: asyncio.Task[None] | None = None
        self.remote_stop_task: asyncio.Task[None] | None = None
        self.sync_requested = asyncio.Event()
        self._archive_day: datetime.date | None = None

    def _periodic_sync(self, begin: typing.Callable[[], bool]) -> bool | None:
        result = self.operations.background_sync(begin)
        today = datetime.datetime.now(datetime.UTC)
        if result and not self.state.stop_requested.is_set() and today.date() != self._archive_day:
            try:
                if archive_writer.run(self.operations.private_notes, today):
                    self._archive_day = today.date()
            except Exception as error:  # noqa: BLE001  # 退避の失敗は同期の成否と分ける
                _log_worker_failure("完了WIの退避", error)
        return result

    async def warm_index(self) -> None:
        """一覧の索引を先に読み込む。失敗しても最初の一覧要求が同じ走査をやり直すため、警告だけを残す。"""
        started = time.perf_counter()
        try:
            await self.read_workers.run(self.operations.warm_index, self.state.stop_requested)
        except Exception as error:
            logger.warning(
                "WI一覧の索引の先行読込に失敗しました。最初の一覧表示で走査をやり直します: %s",
                error,
                exc_info=True,
            )
            return
        _timings.record_event(self.timing_log, "index-warmup", total_ms=round((time.perf_counter() - started) * 1000, 1))

        started = time.perf_counter()
        try:
            await read_thread.run(self.operations.preload_entry_texts, self.state.stop_requested)
        except Exception as error:
            logger.warning(
                "WIの本文の先読みに失敗しました。最初の検索で本文を読み込みます: %s",
                error,
                exc_info=True,
            )
            return
        _timings.record_event(self.timing_log, "index-text-preload", total_ms=round((time.perf_counter() - started) * 1000, 1))

    async def synchronize(self) -> bool:
        """同時に届いた同期要求へ同じ実行結果を返す。"""
        if self.sync_task is None or self.sync_task.done():
            self.sync_task = asyncio.create_task(self.workers.run(self.operations.sync))
            self.sync_task.add_done_callback(self._sync_finished)
        return await asyncio.shield(self.sync_task)

    def _sync_finished(self, task: asyncio.Task[bool]) -> None:
        """全要求が切断しても、共有した同期の結果を1回だけ通知する。"""
        if self.sync_task is task:
            self.sync_task = None
        if task.cancelled():
            return
        if (error := task.exception()) is not None:
            _log_worker_failure("WIのGit同期", error)
            self.state.publish("sync-error")
            self.sync_requested.set()
        else:
            self.state.publish("sync-ok")

    async def background_sync_loop(self) -> None:
        """一定間隔でリポジトリを更新し、失敗時は次周期で再試行する。"""
        interval = _BACKGROUND_SYNC_INTERVAL_SECONDS
        retry_interval = _SYNC_RETRY_INTERVAL_SECONDS
        failures = 0
        stop = self.state.stop_requested
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.sync_requested.wait(), timeout=interval)
            if stop.is_set():
                return
            self.sync_requested.clear()
            started = time.perf_counter()
            timing = _timings.RequestTiming("background-sync", started)
            token = _timings.CURRENT.set(timing)
            lock_token = _git_sync.LOCK_OBSERVER.set(timing)
            try:
                with _git_sync.LOCK_OPERATION.set("serve-periodic-sync"), background_sync.PERIODIC_STOP.set(stop):
                    pulled = await self.workers.run_periodic(self._periodic_sync, stop)
                _timings.record_event(
                    self.timing_log,
                    "background-sync",
                    outcome="skipped" if pulled is None else "pulled" if pulled else "fresh",
                    total_ms=round((time.perf_counter() - started) * 1000, 1),
                    queue_ms=round(timing.queue_ms, 1),
                    lock_wait_ms=round(timing.lock_wait_ms, 1),
                    lock_hold_ms=round(timing.lock_hold_ms, 1),
                )
                if pulled is not None and not stop.is_set():
                    self.state.publish("sync-ok")
                failures = 0
                interval = _BACKGROUND_SYNC_INTERVAL_SECONDS
                retry_interval = _SYNC_RETRY_INTERVAL_SECONDS
            except Exception as error:  # noqa: BLE001  # 定期同期の境界。失敗を記録して再試行する
                _timings.record_event(
                    self.timing_log,
                    "background-sync",
                    outcome="error",
                    total_ms=round((time.perf_counter() - started) * 1000, 1),
                )
                failures += 1
                logger.log(sessions_models.failure_level(failures), "WIの定期Git同期に失敗しました: %s", error)
                if not stop.is_set():
                    self.state.publish("sync-error")
                # 一時的な通信失敗から早く復旧し、継続する障害では通常周期まで間隔を戻す。
                interval = retry_interval
                retry_interval = min(retry_interval * 2, _BACKGROUND_SYNC_INTERVAL_SECONDS)
            finally:
                _git_sync.LOCK_OBSERVER.reset(lock_token)
                _timings.CURRENT.reset(token)


def register_lifecycle(
    app: quart.Quart,
    runtime: ServeRuntime,
    plans: serve_plans.PlansContext,
    sessions: serve_sessions.SessionsContext,
) -> None:
    """バックグラウンド同期とリモート接続の開始・終了処理を登録する。"""

    @app.before_serving
    async def start_background_tasks() -> None:
        try:
            ssh_transport.install(app)
            await serve_plans.start_local_watchers_async(plans)
            serve_plans.start_remote_watchers(plans)
            await serve_sessions.start_local_watch_async(sessions)
            serve_sessions.start_remote_clients(sessions)
            runtime.background_task = asyncio.create_task(runtime.background_sync_loop())

            runtime.warmup_task = asyncio.create_task(runtime.warm_index())
            runtime.remote_stop_task = asyncio.create_task(stop_remote_connections_on_shutdown())
        except BaseException:
            await finish_task(asyncio.create_task(stop_background_tasks()))
            raise

    async def stop_remote_connections_on_shutdown() -> None:
        # 停止要求から`after_serving`までの間に常駐SSHが終わると、常駐接続はバックオフの後に再接続する。
        # systemdがcgroup全体へSIGTERMを送る停止では常駐SSHが同時に終わるため、停止要求の時点で停止を始める。
        await runtime.state.shutdown_requested.wait()
        await serve_sessions.stop_remote_clients(sessions)
        await serve_plans.stop_remote_watchers(plans)

    @app.after_serving
    async def stop_background_tasks() -> None:
        await finish_task(asyncio.create_task(stop_all()))

    async def stop_all() -> None:
        runtime.state.stop_requested.set()
        background: list[asyncio.Task[typing.Any]] = []
        if runtime.remote_stop_task is not None:
            if not runtime.remote_stop_task.done():
                runtime.remote_stop_task.cancel()
            background.append(runtime.remote_stop_task)
            runtime.remote_stop_task = None
        if runtime.background_task is not None:
            runtime.background_task.cancel()
            background.append(runtime.background_task)
            runtime.background_task = None
        if runtime.warmup_task is not None:
            runtime.warmup_task.cancel()
            background.append(runtime.warmup_task)
            runtime.warmup_task = None
        previous = asyncio.gather(*background, return_exceptions=True)
        try:
            outcomes = await asyncio.gather(
                serve_sessions.stop_remote_clients(sessions),
                serve_sessions.stop_local_watch_async(sessions),
                serve_plans.stop_remote_watchers(plans),
                serve_plans.stop_local_watchers_async(plans),
                remote_reads.stop(app),
                return_exceptions=True,
            )
        finally:
            await asyncio.to_thread(ssh_transport.close, app)
        for outcome in (*await previous, *outcomes):
            if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                raise outcome
