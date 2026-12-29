import asyncio
import contextlib
import json
import tempfile
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from typing import Any

from agent_toolkit._common import process_tree, stream_lines

_RESPONSE_TIMEOUT_SECONDS = 30.0
_CANCEL_POLL_SECONDS = 0.2


async def _next_line(lines: AsyncIterator[bytes], name: str, method: str) -> bytes:
    reader = asyncio.ensure_future(anext(lines, b""))
    deadline = asyncio.get_running_loop().time() + _RESPONSE_TIMEOUT_SECONDS
    try:
        while not reader.done():
            if process_tree.cancellation_requested():
                raise process_tree.ProcessCancelled
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise ValueError(f"{name}の{method}が時間内に応答しませんでした")
            await asyncio.wait({reader}, timeout=min(_CANCEL_POLL_SECONDS, remaining))
        return reader.result()
    finally:
        reader.cancel()


class Client:
    def __init__(self, process: asyncio.subprocess.Process, name: str, envelope: dict[str, str], diagnostics: Any) -> None:
        assert process.stdin is not None and process.stdout is not None
        self._stdin = process.stdin
        self._lines = stream_lines.iter_lines(process.stdout)
        self._name = name
        self._envelope = envelope
        self._diagnostics = diagnostics
        self._next_id = 0

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"method": method, "params": params})

    async def _send(self, message: dict[str, Any]) -> None:
        self._stdin.write((json.dumps({**self._envelope, **message}, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        await self._send({"id": self._next_id, "method": method, "params": params})
        while True:
            line = await _next_line(self._lines, self._name, method)
            if not line:
                self._diagnostics.seek(0)
                detail = self._diagnostics.read(4096).decode("utf-8", errors="replace").strip()
                raise ValueError(f"{self._name}が{method}の応答前に終了しました: {detail}")
            try:
                response = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"{self._name}が不正なJSONを返しました") from error
            if not isinstance(response, dict) or "method" in response or response.get("id") != self._next_id:
                continue
            if "error" in response:
                raise ValueError(f"{self._name}の{method}が失敗しました: {response['error']}")
            result = response.get("result")
            if not isinstance(result, dict):
                raise ValueError(f"{self._name}の{method}が不正な結果を返しました")
            return result


@contextlib.asynccontextmanager
async def connect(
    name: str,
    command: Sequence[str],
    *,
    context: str,
    cwd: str | None = None,
    environment: dict[str, str] | None = None,
    envelope: dict[str, str] | None = None,
    creationflags: int = 0,
) -> AsyncGenerator[Client]:
    with tempfile.TemporaryFile(mode="w+b") as diagnostics:
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=cwd,
                env=environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=diagnostics,
                creationflags=creationflags,
            )
        except OSError as error:
            raise ValueError(f"{name}を起動できません: {error}") from error
        try:
            yield Client(process, name, envelope or {}, diagnostics)
        finally:
            assert process.stdin is not None
            process.stdin.close()

            result = None
            if process.returncode is None:
                result = await asyncio.to_thread(process_tree.stop_tree_by_pid, process.pid)
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
                await process.wait()
            await process_tree.close_pipes(process)
            if result is not None:
                process_tree.log_residual(result.descriptions(exclude_pid=process.pid), context=context)
