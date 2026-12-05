"""レーンの操作の実行器の試験で、agents_serverの代わりに応答する偽物。  pyfltr: allow-comment

起動の要求は実物の`StartRequests`とCLIの応答の射影を通す。`_atk`の試験から`_agents_server`を直接importしないため、ここに置く。
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import threading
import typing

from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import service_start_requests, service_transport


class Crash(BaseException):
    """操作の途中でスケジューラーかagents_serverが落ちたことを表す。  pyfltr: allow-comment"""


class Agents:
    """agents_serverの代わり。  pyfltr: allow-comment

    配送IDを受理の前に予約し、受理で確定する（送信先の契約）。起動の要求（`start-submit`・`start-status`・引き継ぎ）は
    実物の`StartRequests`で処理し、要求IDの予約・記録と、CLIが表示する応答の射影まで実装のまま通す。偽るのは担当の起動だけである。
    """

    def __init__(self, directory: pathlib.Path) -> None:
        self.marks: dict[str, str] = {}
        self.accepted: list[str] = []
        self.status: dict[str, str | None] = {"s-1": "running"}
        self.kill_code = 0
        self.calls: list[list[str]] = []
        self.crash: str | None = None
        self.launch_fails = 0
        self.hold_handoff = False
        self.kill_released: threading.Event | None = None
        self.started: list[str] = []
        self.requests = service_start_requests.StartRequests(directory, service_transport.process_identity(os.getpid()))

    def __call__(self, args: typing.Sequence[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        args = list(args)
        self.calls.append(args)
        if args[:2] == ["agents", "send-message"]:
            return self._send(json.loads(args[3])["delivery_id"])
        if args[:2] == ["agents", "kill"]:
            target = json.loads(args[3])["session_id"]
            if self.kill_released is not None:
                # 中断を受理したが担当が終わらず、killは終了を待ち続ける（上限は270秒）。  # pyfltr: allow-comment
                self.kill_released.wait(30)
            if self.kill_code == 0:
                self.status[target] = "interrupted"
            return subprocess.CompletedProcess(args, self.kill_code, "", "kill failed" if self.kill_code else "")
        if args[:2] == ["agents", "show"]:
            if self.status.get(args[2]) is None:
                return subprocess.CompletedProcess(args, 1, "", f"unknown session: {args[2]}")
            return self._ok({"status": self.status[args[2]]})
        if args[:2] in (["agents", "start-submit"], ["agents", "start-status"]):
            arguments = json.loads(pathlib.Path(args[3]).read_text("utf-8") if args[2] == "--arguments-file" else args[3])
            result = asyncio.run(self._start_request(args[1], arguments))
            if self.crash == "起動の後・スケジューラーの記録前" and args[1] != "start-status":
                raise Crash
            return result
        return self._ok({})

    async def _start_request(self, verb: str, arguments: dict[str, typing.Any]) -> subprocess.CompletedProcess[str]:
        params = CallToolRequestParams(name=verb.replace("-", "_"), arguments=arguments)
        result = await self.requests.call("x", params, self._start)
        if not self.hold_handoff:
            await asyncio.gather(*list(self.requests.tasks))
        text = next(item.text for item in result.content if isinstance(item, TextContent))
        return subprocess.CompletedProcess([], 1 if result.is_error else 0, text, "")

    async def _start(self, params: CallToolRequestParams) -> CallToolResult:
        predecessor = (params.arguments or {}).get("handoff_from")
        if predecessor is None:
            return await self._launch(params)
        # 引き継ぎ: 同期のstartと同じく前任ごとの記録を予約し、後任の起動結果で確定する。  # pyfltr: allow-comment
        record = await self.requests.reserve_handoff("x", predecessor, "/wt")
        if self.hold_handoff:
            # 後任の起動が終わらない（起動枠やバックエンドの待ち）。受付の応答は予約の時点で返る。  # pyfltr: allow-comment
            await asyncio.Event().wait()
        launched = await self._launch(params)
        await self.requests.update_handoff(predecessor, {**record, "state": "started", "result": launched.structured_content})
        return launched

    async def _launch(self, _params: CallToolRequestParams) -> CallToolResult:
        if self.launch_fails:
            self.launch_fails -= 1
            return CallToolResult(content=[TextContent(type="text", text="起動に失敗した")], is_error=True)
        session = f"s-{len(self.status) + 1}"
        self.started.append(session)
        self.status[session] = "running"
        payload = {"session_id": session, "status": "running"}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))], structured_content=payload)

    def _send(self, delivery_id: str) -> subprocess.CompletedProcess[str]:
        known = self.marks.get(delivery_id)
        if known is not None:
            return self._ok({"delivery": "reply_duplicate" if known == "accepted" else "reply_ambiguous"})
        self.marks[delivery_id] = "reserved"
        self.accepted.append(delivery_id)
        if self.crash == "受理と確定の間":
            raise Crash
        self.marks[delivery_id] = "accepted"
        if self.crash == "受理の後・スケジューラーの記録前":
            raise Crash
        return self._ok({"delivery": "reply_started"})

    @staticmethod
    def _ok(payload: dict[str, typing.Any]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, json.dumps(payload), "")
