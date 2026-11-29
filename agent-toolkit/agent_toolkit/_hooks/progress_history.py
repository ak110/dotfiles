import datetime
import json
import os
import pathlib
import subprocess
from collections.abc import Callable
from functools import partial

from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

_MAX_RECORD_BYTES = 512 * 1024


def review_response_times(
    session: str, engine: str, wanted_turns: set[int], responses: tuple[tuple[int, str], ...], now: float
) -> dict[int, float]:
    wanted = {body.strip() for turn, body in responses if turn in wanted_turns}
    turns: dict[str, set[int]] = {}
    for turn, body in responses:
        if (text := body.strip()) in wanted:
            turns.setdefault(text, set()).add(turn)
    stamps: dict[str, set[float]] = checked(partial(_review_text_timestamps, session, engine, wanted, now), {})
    return {
        turn: stamp
        for text, expected in turns.items()
        if len(matches := stamps.get(text, set())) == len(expected)
        for turn, stamp in zip(sorted(expected), sorted(matches), strict=True)
    }


def _review_text_timestamps(session: str, engine: str, wanted: set[str], now: float) -> dict[str, set[float]]:
    from agent_toolkit._common import session_record_paths  # pylint: disable=import-outside-toplevel

    if engine not in {"claude", "codex"}:
        return {}
    locate = session_record_paths.find_codex_records if engine == "codex" else session_record_paths.find_claude_records
    found: dict[str, set[float]] = {}
    for path in locate(session):
        with path.open("rb") as stream:
            offset = max(0, path.stat().st_size - _MAX_RECORD_BYTES)
            stream.seek(offset)
            if offset:
                stream.readline(_MAX_RECORD_BYTES)
            for raw in stream.read(_MAX_RECORD_BYTES).splitlines():
                if b'"assistant"' not in raw:
                    continue
                row = checked(partial(json.loads, raw), None)
                if not isinstance(row, dict):
                    continue
                payload = row.get("payload") if engine == "codex" and row.get("type") == "response_item" else None
                message = row.get("message") if engine == "claude" and row.get("type") == "assistant" else None
                if isinstance(payload, dict) and payload.get("role") == "assistant" and payload.get("phase") == "final_answer":
                    message = payload
                blocks = message.get("content") if isinstance(message, dict) else None
                if not isinstance(blocks, list):
                    continue
                text = "\n".join(
                    block["text"] for block in blocks if isinstance(block, dict) and isinstance(block.get("text"), str)
                ).strip()
                if text not in wanted or (stamp := checked(partial(read_timestamp, row.get("timestamp"), now), None)) is None:
                    continue
                found.setdefault(text, set()).add(stamp)
    return found


def _processing_times(notes: pathlib.Path, now: float) -> dict[str, float] | None:
    result = git.run(
        ["log", "--max-count=256", "--grep=^chore: start processing ", "--format=%x1e%at", "--name-only", "-z", "HEAD", "--"],
        cwd=notes,
        capture_output=True,
        text=True,
        timeout=2.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    if result.returncode or len(result.stdout) > _MAX_RECORD_BYTES:
        return None
    times: dict[str, float] = {}
    for block in result.stdout.split("\x1e")[1:]:
        raw_time, _, paths = block.partition("\0")
        if not raw_time.isdecimal():
            return None
        stamp = float(raw_time)
        if stamp > now:
            continue
        for raw in paths.strip("\n\0").split("\0"):
            name = pathlib.PurePosixPath(raw).name
            if DATED_NAME.fullmatch(name) and raw == f"{name[:4]}/{name[4:6]}/{name}":
                times[name] = max(stamp, times.get(name, stamp))
    return times


def processing_times(notes: pathlib.Path, now: float) -> dict[str, float] | None:
    return checked(partial(_processing_times, notes, now), None)


def read_timestamp(value: object, now: float, *, future: bool = False) -> float | None:
    if not isinstance(value, str):
        return None
    stamp = datetime.datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        return None
    seconds = stamp.timestamp()
    return seconds if future or seconds <= now else None


def checked[T](read: Callable[[], T], default: T) -> T:
    try:
        return read()
    except OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError:
        return default
