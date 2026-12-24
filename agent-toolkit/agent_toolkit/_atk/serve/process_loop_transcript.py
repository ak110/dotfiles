"""process-loop画面の発話を、process-loopの歴代のオーケストレーターの記録から新しい側のページ単位で読む。  pyfltr: allow-comment

歴代のオーケストレーターはスーパーバイザーの`state.json`の`orchestrators`（採用と同じ1回の保存で書く）にあり、各世代の記録はセッションの記録の探索で引く。
ページの位置は（世代の番号, 記録内のバイト位置）の組で、記録は追記だけなので後から読んでも同じ発話を指す。
runnerの担当が会話を替えた世代では、前の会話の記録に今の会話の記録を続けた1本とみなして位置を決める。
1ページは指定の位置より前を末尾から逆向きに読み、必要な世代の必要な範囲だけを読む。
発話の形はセッション画面の詳細のイベントと同じにし、画面は同じ部品で描画する。send_to_userの呼び出しの`message`もアシスタントの発話として含める（送達の成否は区別しない）。
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import os
import pathlib
import re
import typing
from collections.abc import Callable, Iterator, Sequence

from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._atk.serve import read_thread
from agent_toolkit._atk.serve.sessions_models import SessionsContext, report_message
from agent_toolkit._common.compaction_copies import recorded_before
from agent_toolkit._common.session_record_paths import find_session_record
lazy from agent_toolkit._common import agents_db

if typing.TYPE_CHECKING:
    import quart

PAGE_LIMIT = 200
MAX_PAGE_LIMIT = 500
CHUNK_BYTES = 1 << 20
_CURSOR = re.compile(r"(\d{1,9}):(\d{1,15})")


@dataclasses.dataclass(frozen=True)
class Cursor:
    """この位置より前（古い側）を次のページとして読む。  pyfltr: allow-comment"""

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
    """古い順の発話。各発話の`position`（世代, 行頭のバイト位置, 行内の順）で新しい発話を見分ける。  pyfltr: allow-comment"""
    before: Cursor | None
    """さらに古い発話を読む位置。無ければ`None`。  pyfltr: allow-comment"""


def generations(directory: pathlib.Path) -> list[tuple[int, str]]:
    """歴代のオーケストレーターの（世代の番号, 担当か会話のID）を古い順に返す。  pyfltr: allow-comment"""
    records = (state_file.read(directory) or {}).get("orchestrators")
    found: dict[int, str] = {}
    for value in records if isinstance(records, list) else []:
        if not isinstance(value, dict):
            continue
        number, session_id = value.get("generation"), value.get("session_id")
        if isinstance(number, int) and isinstance(session_id, str):
            found[number] = session_id
    return sorted(found.items())


def _records(
    session_id: str, directory: pathlib.Path, claude_home: pathlib.Path, codex_home: pathlib.Path
) -> list[tuple[str, pathlib.Path, int]]:
    """1世代の会話の記録を、（エンジン, 記録, 世代の中での先頭の位置）で古い順に返す。  pyfltr: allow-comment"""
    names = [session_id]
    if agents_db.is_agent_id(session_id):
        names = [name for name in agents_db.with_conversations(names, directory.parent.parent) if name != session_id]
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
    """`before`より前の発話を新しい側から`limit`件以上（1行の発話は分けない）読み、古い順で返す。  pyfltr: allow-comment

    `after`（読み終えた最後の発話の`position`）を渡すと、その発話を含む行まで読んで止め、古い記録を読み直さない。
    その位置に今も発話が無ければ、記録が替わったとみなして`after`を使わない。
    """
    history = generations(directory)
    numbers = [number for number, _ in history]

    @functools.cache
    def records_of(session_id: str) -> list[tuple[str, pathlib.Path, int]]:
        return _records(session_id, directory, claude_home, codex_home)

    floor = None if after is None else _floor(history, after, records_of)
    if before is not None and before.generation not in numbers:
        raise ValueError(f"世代{before.generation}は歴代のオーケストレーターに無い")
    last = numbers.index(before.generation) if before is not None else len(history) - 1
    pages: list[list[dict[str, typing.Any]]] = []
    count = 0
    for position in range(last, -1, -1):
        number, session_id = history[position]
        end = before.offset if before is not None and number == before.generation else None
        lower = floor.offset if floor is not None and number == floor.generation else None
        for engine, path, base in reversed(records_of(session_id)):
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
    history: list[tuple[int, str]],
    after: Sequence[int],
    records_of: Callable[[str], list[tuple[str, pathlib.Path, int]]],
) -> Cursor | None:
    """`after`の発話が今も同じ位置にあれば、その行頭を返す。  pyfltr: allow-comment"""
    generation, target, ordinal = after
    session_id = dict(history).get(generation)
    if session_id is None:
        return None
    for engine, path, base in reversed(records_of(session_id)):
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
    """行頭の位置`first`から`end`より前までの完全な行を、行頭の位置と新しい順に返す。

    `end`の`None`は書きかけの最終行を除く末尾。  pyfltr: allow-comment
    """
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
                # 書き込み中の最終行（LFで終わらない）はまだ発話として読まない。  pyfltr: allow-comment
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
    try:
        record = json.loads(line)
    except ValueError:
        return []
    if not isinstance(record, dict) or recorded_before(path, record, offset):
        return []
    utterances = []
    for event in session_record_format.record_events(engine, [record]):
        report = report_message(event)
        if report is not None:
            # send_to_userの呼び出しの`message`をアシスタントの発話として出す。送達の成否は区別しない。  pyfltr: allow-comment
            event = dataclasses.replace(event, kind="assistant", text=report, name=None, detail=None, call_id=None)
        if event.text and event.kind in {"user", "assistant", "injected"}:
            utterances.append(event.to_json())
    return utterances


def register(
    app: quart.Quart,
    context: SessionsContext,
    directory: Callable[[], pathlib.Path] = orchestrator_identity.supervisor_directory,
) -> None:
    # SSH先のヘルパーはページの読み取りだけを使い、quartを持たない。  pyfltr: allow-comment
    # 画面の部品は遠隔の読み取りを経て本モジュールへ戻るため、登録のときに読む。  pyfltr: allow-comment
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
            result = (
                store.get("loop-reports", host).value or {}
                if host is not None
                else await read_thread.run(process_loop_remote.payload, op, {}, root)
            )
            reports = []
            for row in result["reports"]:
                report = {"at": row["at"], "session": row["session"], "html": MARKDOWN.render(row["text"])}
                if "next_release" in row:
                    report["next_release"] = row["next_release"]
                reports.append(report)
        except Exception:  # noqa: BLE001
            # pyfltr: allow-comment 旧版の遠隔ヘルパーや読めない履歴は「未報告」と区別する。
            return json_no_store({"host": host, "state": "unavailable"})
        return json_no_store(
            {"host": host, "state": "ok" if reports else "none", "reports": reports, "scheduled": result.get("scheduled", [])}
        )

    @app.get("/api/process-loop/directives")
    async def process_loop_directives() -> quart.Response:
        root = directory()
        host = loop_observations.active(store, quart.request.args.get("place"))
        op = process_loop_remote.DIRECTIVES
        try:
            result = (
                store.get("loop-directives", host).value or {}
                if host is not None
                else await read_thread.run(process_loop_remote.payload, op, {}, root)
            )
            kept = result["kept"]
            if not isinstance(kept, list):
                raise ValueError("指示の形式が不正")
        except Exception:  # noqa: BLE001
            return json_no_store({"host": host, "state": "unavailable"})
        # pyfltr: allow-comment 段取りを返さない旧版の遠隔ヘルパーは、続けて守る指示だけを示し段取りは読めないと示す。
        reason = result.get("lane_reason")
        if result.get("lane_reason_state") == "ok" and isinstance(reason, dict):
            lane_reason = {"lane_reason_state": "ok", "lane_reason": {"text": reason.get("text"), "at": reason.get("at")}}
        elif result.get("lane_reason_state") == "none":
            lane_reason = {"lane_reason_state": "none"}
        else:
            lane_reason = {"lane_reason_state": "unavailable"}
        return json_no_store({"host": host, "state": "ok", "kept": kept, **lane_reason})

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
            # pyfltr: allow-comment 古い側の位置は読んだホストの記録の中の位置なので、表示するホストが替わったら空で返す。
            return json_no_store({"events": [], "before": None, "running": running, "host": host})
        if host is not None:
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
            # 画面が持つ発話は送り直さない。`joined`が偽なら、間の発話がこのページに入りきっていない。  pyfltr: allow-comment
            joined = {"joined": older is None or any(event["position"] <= after for event in events)}
            events = [event for event in events if event["position"] > after]
        return json_no_store(
            {
                **joined,
                "events": with_assistant_html({"events": events})["events"],
                "before": older,
                "running": running,
                "host": host,
            }
        )
