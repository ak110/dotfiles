"""統括（常駐スケジューラー）の画面のルート。報告・状態・要求と処置の履歴を表示する。  pyfltr: allow-comment

serveはスケジューラーの記録を読むだけで書かない。`state.json`・`runner.json`・`reports/`・`inbox/`・`requests/`・`responses/`を読む。
要求は`atk wi process-loop`の操作のサブコマンドが受付箱へ書く（ユーザーが起動した会話がユーザーと合意して使う）。
報告の本文は書いた後に変わらないので、報告は`before`で古い側へページを辿り、要求と処置は全件を別に返す。
"""

from __future__ import annotations

import asyncio
import contextlib
import pathlib
import time
import typing
from collections.abc import Callable

import quart

from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import state_compat
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, render_index, safe_base_path
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.process_identity import ProcessIdentity

STALE_SECONDS = 300
PAGE_LIMIT = 20


def register_process_loop_routes(app: quart.Quart, directory: Callable[[], pathlib.Path] = loop_store.root) -> None:
    @app.get("/process-loop")
    async def process_loop_index() -> quart.Response:
        return no_store(
            render_index(app.config["PLANS_CONTEXT"], safe_base_path(quart.request.root_path), "process-loop"),
            "text/html; charset=utf-8",
        )

    @app.get("/api/process-loop/state")
    async def process_loop_state() -> quart.Response:
        return json_no_store(await asyncio.to_thread(read_state, directory(), time.time()))

    @app.get("/api/process-loop/reports")
    async def process_loop_reports() -> quart.Response:
        before = quart.request.args.get("before") or None
        try:
            limit = min(max(int(quart.request.args.get("limit", PAGE_LIMIT)), 1), 200)
        except ValueError:
            raise WebInputError("limitは整数で指定する", next_action="画面を開き直す") from None
        return json_no_store(await asyncio.to_thread(read_reports, directory(), before, limit))

    @app.get("/api/process-loop/requests")
    async def process_loop_requests() -> quart.Response:
        return json_no_store(await asyncio.to_thread(read_requests, directory()))


def read_state(directory: pathlib.Path, now: float) -> dict[str, typing.Any]:
    heartbeat = loop_store.read_heartbeat(directory) or {}
    try:
        state = state_compat.read_state((directory / "state.json").read_bytes())
    except OSError, ValueError:
        state = None
    cycle_at = heartbeat.get("cycle_at")
    fresh = isinstance(cycle_at, (int, float)) and now - cycle_at <= STALE_SECONDS
    return {
        "recorded": state is not None,
        "running": bool(fresh and _alive(heartbeat.get("process"))),
        "cycle_at": cycle_at,
        "pid": heartbeat.get("pid"),
        "version": heartbeat.get("version"),
        "stale_seconds": STALE_SECONDS,
        "state": None
        if state is None
        else {
            "mode": state.mode,
            "selection_paused": state.selection_paused,
            "capacity": state.capacity.model_dump(mode="json"),
            "lanes": [
                lane.model_dump(mode="json", include={"lane_id", "repo", "phase", "phase_since", "wis"})
                for lane in state.lanes.values()
            ],
            "judgments": len(state.judgments),
            "pending_requests": len(state.waiting_responses),
            "escalations": [line.model_dump(mode="json") for line in state.escalations.values()],
        },
    }


def read_reports(directory: pathlib.Path, before: str | None, limit: int) -> dict[str, typing.Any]:
    names = sorted((path.stem for path in (directory / "reports").glob("*.json")), reverse=True)
    if before is not None:
        names = [name for name in names if name < before]
    page = names[:limit]
    reports = []
    for name in page:
        with contextlib.suppress(OSError, ValueError):
            reports.append(
                m.Report.model_validate_json((directory / "reports" / f"{name}.json").read_bytes()).model_dump(mode="json")
            )
    return {"reports": reports, "next_before": page[-1] if len(names) > limit else None}


def read_requests(directory: pathlib.Path) -> dict[str, typing.Any]:
    """要求と処置の組の全件を、新しい順に返す。  pyfltr: allow-comment"""
    responses: dict[str, m.Response] = {}
    for path in (directory / "responses").glob("*.json"):
        with contextlib.suppress(OSError, ValueError):
            response = state_compat.read_response(path.read_bytes())
            responses[response.request_id] = response
    found: list[tuple[m.Request, bool]] = []
    for folder, accepted in (("inbox", False), ("requests", True)):
        for path in (directory / folder).glob("*.json"):
            with contextlib.suppress(OSError, ValueError):
                found.append((m.Request.model_validate_json(path.read_bytes()), accepted))
    found.sort(key=lambda pair: pair[0].at, reverse=True)
    items = []
    for request, accepted in found:
        response = responses.get(request.request_id)
        items.append(
            {
                "request": request.model_dump(mode="json"),
                "accepted": accepted,
                "response": response.model_dump(mode="json") if response else None,
            }
        )
    return {"requests": items}


def _alive(process: object) -> bool:
    try:
        return ProcessIdentity.parse(process).exists()
    except ValueError:
        return False
