"""統括（常駐スケジューラー）の画面のルート。報告・要求・処置の表示と、コメントの受付を扱う。  pyfltr: allow-comment

serveはスケジューラーの状態を書かず、`state.json`・`runner.json`・`reports/`・`responses/`を読み、要求だけを`inbox/`へ書く。
受付は、ブラウザーが付ける`Sec-Fetch-Site: same-origin`がある時だけ、ユーザーの入力（`origin: user`）として認める。
"""

from __future__ import annotations

import asyncio
import contextlib
import pathlib
import secrets
import time
import typing
from collections.abc import Callable

import pydantic
import quart

from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, render_index, safe_base_path
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.process_identity import ProcessIdentity

STALE_SECONDS = 300
PAGE_LIMIT = 20
_MAX_BYTES = 16 * 1024
_KINDS = ("comment", "abort", "abort_cancel")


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

    @app.post("/api/process-loop/requests")
    async def process_loop_request() -> tuple[quart.Response, int]:
        if quart.request.headers.get("Sec-Fetch-Site") != "same-origin":
            response = quart.jsonify(
                error="この画面以外からはコメントと操作を受け付けない",
                next_action="atk serveの統括の画面から送る",
            )
            return response, 403
        if (quart.request.content_length or 0) > _MAX_BYTES:
            raise WebInputError("要求が大きすぎる", next_action="コメントを2000文字以内にする")
        data = await quart.request.get_json(silent=True)
        request = await asyncio.to_thread(accept_request, directory(), data, time.time())
        return quart.jsonify(request_id=request.request_id), 201


def accept_request(directory: pathlib.Path, data: object, now: float) -> m.Request:
    if not isinstance(data, dict) or data.get("kind") not in _KINDS:
        raise WebInputError("kindはcomment・abort・abort_cancelのどれかで指定する", next_action="画面を開き直す")
    body = data.get("body", "")
    report_id = data.get("report_id")
    if not isinstance(body, str) or (data["kind"] == "comment" and not body.strip()):
        raise WebInputError("コメントが空", next_action="コメントを入力して送る")
    if report_id is not None and (
        not isinstance(report_id, str) or not (directory / "reports" / f"{pathlib.PurePath(report_id).name}.json").is_file()
    ):
        raise WebInputError("宛先の報告が無い", next_action="画面を開き直して報告を選び直す")
    try:
        request = m.Request(
            request_id=f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{secrets.token_hex(4)}",
            at=now,
            kind=data["kind"],
            report_id=report_id,
            body=body.strip(),
            urgent=data.get("urgent") is True,
            origin="user",
            channel="serve",
        )
    except pydantic.ValidationError:
        raise WebInputError("コメントは2000文字以内にする", next_action="コメントを短くして送る") from None
    loop_store.submit_request(directory, request)
    return request


def read_state(directory: pathlib.Path, now: float) -> dict[str, typing.Any]:
    heartbeat = loop_store.read_heartbeat(directory) or {}
    try:
        state = m.LoopState.model_validate_json((directory / "state.json").read_bytes())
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
            "pending_requests": len(state.requests),
            "escalations": [line.model_dump(mode="json") for line in state.escalations.values()],
        },
    }


def read_reports(directory: pathlib.Path, before: str | None, limit: int) -> dict[str, typing.Any]:
    names = sorted((path.stem for path in (directory / "reports").glob("*.json")), reverse=True)
    if before is not None:
        names = [name for name in names if name < before]
    page = names[:limit]
    comments = _comments(directory)
    reports = []
    for name in page:
        with contextlib.suppress(OSError, ValueError):
            report = m.Report.model_validate_json((directory / "reports" / f"{name}.json").read_bytes())
            reports.append({**report.model_dump(mode="json"), "comments": comments.get(name, [])})
    return {
        "reports": reports,
        "general": comments.get(None, []) if before is None else [],
        "next_before": page[-1] if len(names) > limit else None,
    }


def _comments(directory: pathlib.Path) -> dict[str | None, list[dict[str, typing.Any]]]:
    responses: dict[str, m.Response] = {}
    for path in (directory / "responses").glob("*.json"):
        with contextlib.suppress(OSError, ValueError):
            response = m.Response.model_validate_json(path.read_bytes())
            responses[response.request_id] = response
    grouped: dict[str | None, list[dict[str, typing.Any]]] = {}
    for folder, accepted in (("inbox", False), ("requests", True)):
        for path in (directory / folder).glob("*.json"):
            with contextlib.suppress(OSError, ValueError):
                request = m.Request.model_validate_json(path.read_bytes())
                response = responses.get(request.request_id)
                grouped.setdefault(request.report_id, []).append(
                    {
                        "request": request.model_dump(mode="json"),
                        "accepted": accepted,
                        "response": response.model_dump(mode="json") if response else None,
                    }
                )
    for items in grouped.values():
        items.sort(key=lambda item: item["request"]["at"])
    return grouped


def _alive(process: object) -> bool:
    try:
        return ProcessIdentity.parse(process).exists()
    except ValueError:
        return False
