import asyncio
import asyncio.subprocess as _async_subprocess
import json
import logging
import re
import typing

from agent_toolkit._atk.ssh import remote


class ResidentHelperClient:
    def __init__(
        self,
        host: str,
        *,
        bootstrap: str,
        stream_limit: int,
        backoff: tuple[float, float],
        logger: logging.Logger,
        exception_subject: str,
        stderr_label: str,
        connect_failure: str,
    ) -> None:
        self.host = host
        self._bootstrap = bootstrap
        self._stream_limit = stream_limit
        self._backoff_initial, self._backoff_max = backoff
        self._backoff = self._backoff_initial
        self._logger = logger
        self._exception_subject = exception_subject
        self._stderr_label = stderr_label
        self._connect_failure = connect_failure
        self._proc: _async_subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[dict[str, typing.Any]]] = {}
        self._next_request_id = 1
        self._send_lock = asyncio.Lock()
        self._connected = False
        self._logged_failures: set[tuple[int, str]] = set()
        self._stderr_task: asyncio.Task[None] | None = None

    async def _read_events(self, stream: asyncio.StreamReader) -> None:
        raise NotImplementedError

    async def _set_status(self, status: typing.Literal["connecting", "connected", "disconnected"]) -> None:
        raise NotImplementedError

    async def _wait_before_reconnect(self) -> None:
        await asyncio.sleep(self._backoff)

    def _mark_connected(self) -> None:
        self._connected = True
        self._logged_failures.clear()
        self._backoff = self._backoff_initial

    def is_connected(self) -> bool:
        proc = self._proc
        return self._connected and proc is not None and proc.stdin is not None and not proc.stdin.is_closing()

    async def _request(self, op: str, args: typing.Mapping[str, typing.Any], *, timeout: float) -> dict[str, typing.Any]:
        proc = self._proc
        if proc is None or not self.is_connected():
            raise RuntimeError(f"{self._exception_subject} not connected: host={self.host}")
        req_id = self._next_request_id
        self._next_request_id += 1
        future: asyncio.Future[dict[str, typing.Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        line = json.dumps({"id": req_id, "op": op, **args}, ensure_ascii=False) + "\n"
        try:
            return await remote.send_rpc_request(proc, self._send_lock, line, future, op=op, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)

    async def run(self) -> None:
        while True:
            await self._set_status("connecting")
            proc: _async_subprocess.Process | None = None
            try:
                proc = await self._connect()
                self._proc = proc
                assert proc.stdout is not None
                await self._read_events(proc.stdout)
                await self._set_status("disconnected")
            except asyncio.CancelledError:
                self._fail_pending(asyncio.CancelledError(f"{self._exception_subject} cancelled"))
                raise
            except Exception as error:  # noqa: BLE001  # 失敗を記録してホスト単位で再接続し、2回続いたら警告する
                level = logging.WARNING if self._backoff > self._backoff_initial else logging.INFO
                failure = level, re.sub(r"\d+", "0", f"{type(error).__name__}: {error}")
                if failure not in self._logged_failures:
                    self._logged_failures.add(failure)
                    self._logger.log(level, "%s host=%s: %s", self._connect_failure, self.host, error)
                await self._set_status("disconnected")
            finally:
                self._fail_pending(ConnectionError(f"{self._exception_subject} disconnected: host={self.host}"))
                stderr_task, self._stderr_task = self._stderr_task, None
                self._connected = False

                await remote.stop_resident_helper_until_confirmed(proc, stderr_task, backoff=self._backoff)
                self._proc = None
            remote.raise_if_cancelling()
            await self._wait_before_reconnect()
            self._backoff = min(self._backoff * 2, self._backoff_max)

    async def _connect(self) -> _async_subprocess.Process:
        proc, self._stderr_task = await remote.start_resident_helper(
            self._bootstrap,
            self.host,
            ssh_options=remote.SSH_SESSION_OPTIONS,
            stream_limit=self._stream_limit,
            logger=self._logger,
            label=self._stderr_label,
        )
        return proc

    def _resolve_response(self, event: typing.Mapping[str, typing.Any]) -> None:
        req_id = event.get("id")
        future = self._pending.get(req_id) if isinstance(req_id, int) else None
        if future is not None and not future.done():
            future.set_result(dict(event))

    def _fail_pending(self, exc: BaseException) -> None:
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(exc)
