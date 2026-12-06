"""隔離評価クライアントが実際のMCP入口へ呼び出し系列を送り、初回成功率と回復率を数える。  pyfltr: allow-comment

サーバーの`call_id`は1回の呼び出しの開始と終了だけを結ぶため、再試行の対応は評価側が系列の識別子で持つ。
各呼び出しの分類はサーバーの記録（`tool_call_metrics`）から読み、応答の文面には依存しない。
記録には引数の値を残さず、集計結果にも系列の識別子とツール名と件数だけを返す。
"""

from __future__ import annotations

import collections
import dataclasses
import json
import pathlib
import typing

from mcp.types import CallToolResult


class _Session(typing.Protocol):
    async def call_tool(self, name: str, arguments: dict[str, typing.Any]) -> CallToolResult: ...


@dataclasses.dataclass(frozen=True, slots=True)
class Attempt:
    series: str | None
    tool: str
    result: str
    input_error: str | None


class EvalClient:
    def __init__(self, session: _Session, metrics_path: pathlib.Path) -> None:
        self._session = session
        self._path = metrics_path
        self.attempts: list[Attempt] = []

    async def call(self, series: str | None, tool: str, arguments: dict[str, typing.Any]) -> CallToolResult:
        offset = self._path.stat().st_size if self._path.exists() else 0
        response = await self._session.call_tool(tool, arguments)
        with self._path.open("rb") as stream:
            stream.seek(offset)
            ends = [row for row in map(json.loads, stream) if row.get("phase") == "end"]
        end = ends[-1] if len(ends) == 1 else {"result": "unknown"}
        self.attempts.append(Attempt(series, tool, end["result"], end.get("input_error")))
        return response


def rates(attempts: list[Attempt]) -> dict[str, dict[str, typing.Any]]:
    """ツール別に、系列を識別できた呼び出しだけを母集団として率を返す。  pyfltr: allow-comment

    初回成功率は初回成功の系列数／系列数、回復率は初回が入力不正で後に成功した系列数／初回が入力不正の系列数。
    系列の識別子が無い呼び出しは`unknown_series`へ件数だけを数え、率の母集団に入れない。
    """
    series: dict[tuple[str, str], list[Attempt]] = collections.defaultdict(list)
    unknown: collections.Counter[str] = collections.Counter()
    for attempt in attempts:
        if attempt.series is None:
            unknown[attempt.tool] += 1
        else:
            series[(attempt.tool, attempt.series)].append(attempt)
    output: dict[str, dict[str, typing.Any]] = {}
    for tool in sorted({tool for tool, _ in series} | set(unknown)):
        groups = [calls for (name, _), calls in series.items() if name == tool]
        first_success = sum(1 for calls in groups if calls[0].result == "success")
        failed = [calls for calls in groups if calls[0].result == "invalid_input"]
        recovered = sum(1 for calls in failed if any(call.result == "success" for call in calls[1:]))
        output[tool] = {
            "series": len(groups),
            "first_success": first_success,
            "first_input_error": len(failed),
            "first_input_error_kinds": dict(collections.Counter(calls[0].input_error or "unclassified" for calls in failed)),
            "recovered": recovered,
            "first_authorization_denied": sum(1 for calls in groups if calls[0].result == "authorization_denied"),
            "unknown_series": unknown[tool],
            "first_success_rate": first_success / len(groups) if groups else None,
            "recovery_rate": recovered / len(failed) if failed else None,
        }
    return output
