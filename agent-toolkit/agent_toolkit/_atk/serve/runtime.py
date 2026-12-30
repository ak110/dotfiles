import asyncio
import contextlib
import json
import logging
import pathlib
import time
import typing

import quart

from agent_toolkit._atk import git_sync as _git_sync
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import read_thread, remote_reads, retained, sessions_models
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.serve import timings as _timings
from agent_toolkit._atk.serve import wi_operations as _wi_operations
from agent_toolkit._atk.ssh import ssh_transport
from agent_toolkit._atk.wi import archive_writer
from agent_toolkit._common.async_operations import failures, finish_task

logger = logging.getLogger(__name__)

_BACKGROUND_SYNC_INTERVAL_SECONDS = 60.0

_SYNC_RETRY_INTERVAL_SECONDS = 5.0


SSE_HEARTBEAT_SEC = 15.0


SSE_STALL_SEC = SSE_HEARTBEAT_SEC * 3


SUBSCRIBE_RETRY_SEC = 1.5


SUBSCRIBE_RETRY_MAX_SEC = 30.0


READ_NOTICE_SEC = 30.0
"""画面が自動でやり直している失敗を、この時間続いた時だけ知らせる。
`update-dotfiles`による再起動は最長17秒で、画面は停止の22.5秒後のやり直しで直る（2026年12月26日〜27日のeuryale）。
pyfltr: allow-comment(判断の理由)
"""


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
    def __init__(self, limit: int, *, read_only: bool = False) -> None:
        self._read_only = read_only
        self._semaphore = asyncio.Semaphore(limit)
        self._detached: set[asyncio.Task[typing.Any]] = set()

    def _finish_detached(self, task: asyncio.Task[typing.Any]) -> None:
        self._detached.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            _log_worker_failure(task.get_name(), error)

    async def run[**P, R](self, function: typing.Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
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


def prepend_script(inner: typing.Any, path: str, script: pathlib.Path) -> typing.Any:
    """pytilpackはアプリのスクリプトを自分の処理の後ろにつなぐため、画面を開く要求へ先に答えられない。
    pyfltr: allow-comment(外部制約)
    """

    async def respond(scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        if scope.get("type") != "http" or scope["path"] != (scope.get("root_path") or "") + path:
            await inner(scope, receive, send)
            return
        added = await read_thread.run(script.read_bytes)

        async def prepend(message: dict[str, typing.Any]) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (name, str(int(value) + len(added)).encode() if name.lower() == b"content-length" else value)
                    for name, value in message["headers"]
                ]
                message = {**message, "headers": headers}
            await send(message)
            if message["type"] == "http.response.start":
                await send({"type": "http.response.body", "body": added, "more_body": True})

        await inner(scope, receive, prepend)

    return respond


class ShutdownAwareAsgi:
    """hypercornは停止時に`server.wait_closed()`で全接続の終了を待ってから`graceful_timeout`を適用するため、処理に時間の
    かかるリクエスト（一覧・検索の走査やリモート取得）が接続を保持すると停止がその完了まで待つ。
    pyfltr: allow-comment(外部制約)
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
            return
        await send({"type": "http.response.body", "body": b"", "more_body": False})


class ServeRuntime:
    """`workers`はWIの変更とGit同期、`read_workers`は一覧・詳細・候補の参照に使う。
    変更と同期は`repo_lock`を最大30秒待つため、同じ枠を共有すると参照が更新の完了を待つ。
    参照はローカルの保存済み内容だけを読み、古い表示を許容する要件のため枠を分ける。
    pyfltr: allow-comment(判断の理由)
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
        self.stall_task: asyncio.Task[None] | None = None
        self.remote_stop_task: asyncio.Task[None] | None = None
        self.sync_requested = asyncio.Event()

    def _periodic_sync(self) -> bool | None:
        notes = self.operations.private_notes
        archive = archive_writer.due(notes)
        result = self.operations.background_sync(self.state.stop_requested, archive=archive)
        if archive and result and (reason := archive_writer.failure_today(notes)):
            logger.error("完了したWIをGitの履歴へ移せませんでした: %s", reason)
        return result

    async def warm_index(self, before_texts: typing.Callable[[], typing.Awaitable[None]] | None = None) -> None:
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

        if before_texts is not None:
            await before_texts()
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
        if self.sync_task is None or self.sync_task.done():
            self.sync_task = asyncio.create_task(self.workers.run(self.operations.sync))
            self.sync_task.add_done_callback(self._sync_finished)
        return await asyncio.shield(self.sync_task)

    async def synchronize_after_save(self) -> bool:
        # 進行中の同期は、保存より前の内容を受け取っていることがある。 pyfltr: allow-comment(判断の理由)
        if self.sync_task is not None:
            await asyncio.wait([self.sync_task])
        return await self.synchronize()

    def _sync_finished(self, task: asyncio.Task[bool]) -> None:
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
            try:
                pulled = await self.workers.run(self._periodic_sync)
                _timings.record_event(
                    self.timing_log,
                    "background-sync",
                    outcome="skipped" if pulled is None else "pulled" if pulled else "fresh",
                    total_ms=round((time.perf_counter() - started) * 1000, 1),
                    queue_ms=round(timing.queue_ms, 1),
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
                interval = retry_interval
                retry_interval = min(retry_interval * 2, _BACKGROUND_SYNC_INTERVAL_SECONDS)
            finally:
                _timings.CURRENT.reset(token)


def register_lifecycle(
    app: quart.Quart,
    runtime: ServeRuntime,
    plans: serve_plans.PlansContext,
    sessions: serve_sessions.SessionsContext,
) -> None:
    async def start_background_tasks() -> None:
        try:
            ssh_transport.install(app)
            await serve_plans.start_local_watchers_async(plans)
            await serve_sessions.start_local_watch_async(sessions)
            serve_plans.start_remote_watchers(plans)
            serve_sessions.start_remote_clients(sessions)
            runtime.background_task = asyncio.create_task(runtime.background_sync_loop())
            runtime.stall_task = asyncio.create_task(_timings.record_stalls(runtime.timing_log))

            runtime.warmup_task = asyncio.create_task(runtime.warm_index(retained.for_app(app).after_foremost))
            runtime.remote_stop_task = asyncio.create_task(stop_remote_connections_on_shutdown())
        except BaseException:
            await finish_task(asyncio.create_task(stop_background_tasks()))
            raise

    # 待受は全ての準備の後に始まる。裏の集計（`retained.Observations`）が先に始まると、監視の準備と処理を取り合い、
    # 待受が数秒から10秒ほど遅れる。 pyfltr: allow-comment(判断の理由)
    app.before_serving_funcs.insert(0, start_background_tasks)

    async def stop_remote_connections_on_shutdown() -> None:
        # 停止要求から`after_serving`までの間に常駐SSHが終わると、常駐接続はバックオフの後に再接続する。
        # systemdがcgroup全体へSIGTERMを送る停止では常駐SSHが同時に終わるため、停止要求の時点で停止を始める。
        # pyfltr: allow-comment(判断の理由)
        await runtime.state.shutdown_requested.wait()
        await stop_remote_connections()

    async def stop_remote_connections() -> None:
        errors = failures(
            await asyncio.gather(
                serve_sessions.stop_remote_clients(sessions),
                serve_plans.stop_remote_watchers(plans),
                return_exceptions=True,
            )
        )
        if errors:
            raise BaseExceptionGroup("リモート監視の停止に失敗した", errors)

    @app.after_serving
    async def stop_background_tasks() -> None:
        await finish_task(asyncio.create_task(stop_all()))

    async def stop_all() -> None:
        runtime.state.stop_requested.set()
        background: list[asyncio.Task[typing.Any]] = []
        # 始まった停止を取り消すと、先に終わった監視の失敗が失われるため、その完了を待つ。
        # pyfltr: allow-comment(判断の理由)
        if runtime.remote_stop_task is not None and runtime.state.shutdown_requested.is_set():
            remote_stop = runtime.remote_stop_task
        else:
            if runtime.remote_stop_task is not None:
                runtime.remote_stop_task.cancel()
                background.append(runtime.remote_stop_task)
            remote_stop = asyncio.create_task(stop_remote_connections())
        runtime.remote_stop_task = None
        if runtime.background_task is not None:
            runtime.background_task.cancel()
            background.append(runtime.background_task)
            runtime.background_task = None
        if runtime.stall_task is not None:
            runtime.stall_task.cancel()
            background.append(runtime.stall_task)
            runtime.stall_task = None
        if runtime.warmup_task is not None:
            runtime.warmup_task.cancel()
            background.append(runtime.warmup_task)
            runtime.warmup_task = None
        previous = asyncio.gather(*background, return_exceptions=True)
        try:
            outcomes = await asyncio.gather(
                remote_stop,
                serve_sessions.stop_local_watch_async(sessions),
                serve_plans.stop_local_watchers_async(plans),
                remote_reads.stop(app),
                return_exceptions=True,
            )
        finally:
            await asyncio.to_thread(ssh_transport.close, app)
        errors = failures((*await previous, *outcomes))
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("停止処理に失敗した", errors)
