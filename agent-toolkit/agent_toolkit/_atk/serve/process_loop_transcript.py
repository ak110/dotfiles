"""ページの位置は（世代の番号, 記録内のバイト位置）の組で、記録は追記だけなので後から読んでも同じ発話を指す。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import os
import pathlib
import re
import typing
from collections.abc import Callable, Iterator, Sequence

from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._atk.serve import read_thread
from agent_toolkit._atk.serve.sessions_models import SessionsContext, report_message
from agent_toolkit._common.record_rows import decode_row, recorded_before
from agent_toolkit._common.session_record_paths import find_session_record

if typing.TYPE_CHECKING:
    import quart

PAGE_LIMIT = 200
MAX_PAGE_LIMIT = 500
CHUNK_BYTES = 1 << 20
_CURSOR = re.compile(r"(\d{1,9}):(\d{1,15})")


@dataclasses.dataclass(frozen=True)
class Cursor:
    generation: int
    offset: int

    @classmethod
    def parse(cls, raw: str) -> Cursor:
        match = _CURSOR.fullmatch(raw)
        if match is None:
            raise ValueError(raw)
        return cls(int(match[1]), int(match[2]))

    def __str__(self) -> str:
        return f"{self.generation}:{self.offset}"


@dataclasses.dataclass(frozen=True)
class Page:
    events: list[dict[str, typing.Any]]
    before: Cursor | None


def generations(directory: pathlib.Path) -> list[tuple[int, tuple[str, ...]]]:
    rows = orchestrator_identity.generations(state_file.read(directory), directory.parent.parent)
    found = {row["generation"]: names for row, names in rows if isinstance(row.get("generation"), int)}
    return sorted(found.items())


def _records(
    names: tuple[str, ...], claude_home: pathlib.Path, codex_home: pathlib.Path
) -> list[tuple[str, pathlib.Path, int]]:
    records = [find_session_record(name, claude_home=claude_home, codex_home=codex_home) for name in names]
    found = []
    for record in records:
        if record is not None and record.engine in {"claude", "codex"}:
            with contextlib.suppress(FileNotFoundError):
                status = record.paths[0].stat()
                found.append((status.st_mtime_ns, record.engine, record.paths[0], status.st_size))
    result, base = [], 0
    for _changed, engine, path, size in sorted(found):
        result.append((engine, path, base))
        base += size
    return result


def read_page(
    directory: pathlib.Path,
    *,
    before: Cursor | None,
    limit: int,
    claude_home: pathlib.Path,
    codex_home: pathlib.Path,
    after: Sequence[int] | None = None,
) -> Page:
    history = generations(directory)
    numbers = [number for number, _ in history]

    @functools.cache
    def records_of(names: tuple[str, ...]) -> list[tuple[str, pathlib.Path, int]]:
        return _records(names, claude_home, codex_home)

    floor = None if after is None else _floor(history, after, records_of)
    if before is not None and before.generation not in numbers:
        raise ValueError(f"世代{before.generation}は歴代のオーケストレーターに無い")
    last = numbers.index(before.generation) if before is not None else len(history) - 1
    pages: list[list[dict[str, typing.Any]]] = []
    count = 0
    for position in range(last, -1, -1):
        number, names = history[position]
        end = before.offset if before is not None and number == before.generation else None
        lower = floor.offset if floor is not None and number == floor.generation else None
        for engine, path, base in reversed(records_of(names)):
            if end is not None and end <= base:
                continue
            first = 0 if lower is None else max(0, lower - base)
            for offset, line in _lines_before(path, None if end is None else end - base, first):
                events = _utterances(engine, line, path, offset)
                if not events:
                    continue
                start = base + offset
                for ordinal, event in enumerate(events):
                    event["position"] = [number, start, ordinal]
                pages.append(events)
                count += len(events)
                if count >= limit:
                    more = start > 0 or position > 0
                    return Page(_oldest_first(pages), Cursor(number, start) if more else None)
                if start == lower:
                    return Page(_oldest_first(pages), None)
    return Page(_oldest_first(pages), None)


def _floor(
    history: list[tuple[int, tuple[str, ...]]],
    after: Sequence[int],
    records_of: Callable[[tuple[str, ...]], list[tuple[str, pathlib.Path, int]]],
) -> Cursor | None:
    generation, target, ordinal = after
    names = dict(history).get(generation)
    if names is None:
        return None
    for engine, path, base in reversed(records_of(names)):
        if target < base:
            continue
        with contextlib.suppress(FileNotFoundError), path.open("rb") as stream:
            stream.seek(max(0, target - base - 1))
            if target > base and stream.read(1) != b"\n":
                return None
            if 0 <= ordinal < len(_utterances(engine, stream.readline(), path, target - base)):
                return Cursor(generation, target)
        return None
    return None


def _oldest_first(pages: list[list[dict[str, typing.Any]]]) -> list[dict[str, typing.Any]]:
    return [event for events in reversed(pages) for event in events]


def _lines_before(path: pathlib.Path, end: int | None, first: int = 0) -> Iterator[tuple[int, bytes]]:
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return
    with stream:
        size = os.fstat(stream.fileno()).st_size
        position = size if end is None else min(end, size)
        carry = b""
        trim = end is None
        while position > first:
            start = max(first, position - CHUNK_BYTES)
            stream.seek(start)
            block = stream.read(position - start) + carry
            position = start
            if trim:
                cut = block.rfind(b"\n")
                if cut < 0:
                    carry = b""
                    continue
                block = block[: cut + 1]
                trim = False
            parts = block.split(b"\n")
            carry = parts[0] if start > first else b""
            offset = start + len(carry) + 1 if start > first else first
            located: list[tuple[int, bytes]] = []
            for line in parts[1:] if start > first else parts:
                located.append((offset, line))
                offset += len(line) + 1
            for offset, line in reversed(located):
                if line.strip():
                    yield offset, line


def _utterances(engine: str, line: bytes, path: pathlib.Path, offset: int) -> list[dict[str, typing.Any]]:
    record = decode_row(line)
    if record is None or recorded_before(path, record, offset):
        return []
    utterances = []
    for event in session_record_format.record_events(engine, [record]):
        report = report_message(event)
        if report is not None:
            event = dataclasses.replace(event, kind="assistant", text=report, name=None, detail=None, call_id=None)
        if event.text and event.kind in {"user", "assistant", "injected"}:
            utterances.append(event.to_json())
    return utterances


def _policies(private_notes: pathlib.Path) -> list[dict[str, str]]:
    from agent_toolkit._atk.wi import provisional

    return [
        {"wi": pathlib.PurePosixPath(path).name, "target": item.target, "text": item.rule, "release": item.release}
        for path, item in sorted(provisional.active(private_notes).items())
    ]


def register(
    app: quart.Quart,
    context: SessionsContext,
    private_notes: pathlib.Path,
    directory: Callable[[], pathlib.Path] = orchestrator_identity.supervisor_directory,
) -> None:
    import quart

    from agent_toolkit._atk.serve import loop_observations, process_loop_remote
    from agent_toolkit._atk.serve.shell_routes import (
        json_no_store,
        no_store,
        render_index,
        safe_base_path,
        with_assistant_html,
    )
    from agent_toolkit._atk.serve.wi_operations import MARKDOWN, WebApiInputError

    store = loop_observations.register(app, context, directory)
    loop_observations.register_history(store, context, directory)

    @app.get("/process-loop")
    async def process_loop_index() -> quart.Response:
        return no_store(
            render_index(app.config["PLANS_CONTEXT"], safe_base_path(quart.request.root_path), "process-loop"),
            "text/html; charset=utf-8",
        )

    @app.get("/api/process-loop/reports")
    async def process_loop_reports() -> quart.Response:
        root = directory()
        host = loop_observations.active(store, quart.request.args.get("place"))
        op = process_loop_remote.REPORTS
        try:
            sample = store.get("loop-reports", host) if host is not None else None
            if sample is not None and sample.value is None and sample.error is None:
                return json_no_store({"host": host, "state": "reading"})
            result = (
                sample.value or {} if sample is not None else await read_thread.run(process_loop_remote.payload, op, {}, root)
            )
            reports = []
            for row in result["reports"]:
                report = {"at": row["at"], "session": row["session"], "html": MARKDOWN.render(row["text"])}
                if "next_release" in row:
                    report["next_release"] = row["next_release"]
                reports.append(report)
        except Exception:  # noqa: BLE001
            return json_no_store({"host": host, "state": "unavailable"})
        return json_no_store(
            {
                "host": host,
                "state": "ok" if reports else "none",
                "reports": reports,
                "stale": sample is not None and sample.error is not None,
            }
        )

    @app.get("/api/process-loop/directives")
    async def process_loop_directives() -> quart.Response:
        root = directory()
        host = loop_observations.active(store, quart.request.args.get("place"))
        op = process_loop_remote.DIRECTIVES
        try:
            sample = store.get("loop-directives", host) if host is not None else None
            if sample is not None and sample.value is None and sample.error is None:
                return json_no_store({"host": host, "state": "reading"})
            result = (
                sample.value or {} if sample is not None else await read_thread.run(process_loop_remote.payload, op, {}, root)
            )
            stale = sample is not None and sample.value is not None and sample.error is not None
            policies = await read_thread.run(_policies, private_notes)
        except Exception:  # noqa: BLE001
            return json_no_store({"host": host, "state": "unavailable"})
        reason = result.get("lane_reason")
        if result.get("lane_reason_state") == "ok" and isinstance(reason, dict):
            lane_reason = {"lane_reason_state": "ok", "lane_reason": {"text": reason.get("text"), "at": reason.get("at")}}
        elif result.get("lane_reason_state") == "none":
            lane_reason = {"lane_reason_state": "none"}
        else:
            lane_reason = {"lane_reason_state": "unavailable"}
        return json_no_store(
            {
                "host": host,
                "state": "ok",
                "policies": policies,
                "stale": stale,
                **lane_reason,
            }
        )

    @app.get("/api/process-loop/transcript")
    async def process_loop_transcript() -> quart.Response:
        arguments = quart.request.args
        if set(arguments) - {"before", "after", "limit", "host", "place"}:
            raise WebApiInputError("指定できるqueryはbefore・after・limit・host・placeだけです")
        try:
            before = Cursor.parse(arguments["before"]) if "before" in arguments else None
            after = [int(value) for value in arguments["after"].split(":")] if "after" in arguments else None
            limit = int(arguments.get("limit", PAGE_LIMIT))
        except ValueError as error:
            raise WebApiInputError(
                "beforeは前の応答のbefore、afterは発話のpositionを:でつないだ値、limitは整数で指定してください"
            ) from error
        if not 1 <= limit <= MAX_PAGE_LIMIT:
            raise WebApiInputError(f"limitは1から{MAX_PAGE_LIMIT}までで指定してください")
        root = directory()
        running = await read_thread.run(state_file.is_running, root)
        host = loop_observations.active(store, quart.request.args.get("place"))
        if before is not None and "host" in arguments and arguments["host"] != (host or ""):
            return json_no_store({"events": [], "before": None, "running": running, "host": host})
        stale = False
        if host is not None:
            sample = store.get("loop-log", host)
            stale = sample.error is not None
            if sample.value is None and sample.error is not None:
                response = json_no_store({"error": f"{host}の発話を取得できません。"})
                response.status_code = 503
                return response
            if sample.value is None:
                return json_no_store({"state": "reading", "events": [], "before": None, "running": True, "host": host})
            events, older = loop_observations.page_for(store, host, before, limit)
            running = True
        else:
            try:
                page = await read_thread.run(
                    read_page, root, before=before, limit=limit, claude_home=context.claude_home, codex_home=context.codex_home
                )
            except ValueError as error:
                raise WebApiInputError("beforeは前の応答のbeforeをそのまま指定してください") from error
            events, older = page.events, None if page.before is None else str(page.before)
        joined = {}
        if after is not None:
            joined = {"joined": older is None or any(event["position"] <= after for event in events)}
            events = [event for event in events if event["position"] > after]
        rendered = await read_thread.run(with_assistant_html, {"events": events})
        return json_no_store(
            {
                **joined,
                "stale": stale,
                "events": rendered["events"],
                "before": older,
                "running": running,
                "host": host,
            }
        )
