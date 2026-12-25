from __future__ import annotations

import datetime
import re
from typing import TYPE_CHECKING

from agent_toolkit._common import context_usage_record, json_lines, record_operations, record_rows
from agent_toolkit._common.transcript import read_transcript_bytes
from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload

if TYPE_CHECKING:
    from collections.abc import Iterator

REPEATED = 2

_RESULT_MARKERS = (b'"tool_result"', b'_call_output"')
_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
_FAILED = (
    re.compile(r"^(?:FAILED|ERROR)\s+(\S+::\S+)", re.MULTILINE),
    re.compile(r"^\s*(?:\d+:)?\s*✘\s+\d+\s+(?:\[[^\]]+\]\s+›\s+)?(.+?)(?:\s+\([\d.]+m?s?\))?\s*$", re.MULTILINE),
    re.compile(r"^\s*FAIL\s+(\S+\.(?:test|spec)\.\S+(?:\s+>\s+.+)?)$", re.MULTILINE),
    re.compile(r"^test (\S+) \.\.\. FAILED", re.MULTILINE),
)
_RUN_SUMMARY = re.compile(
    r"^.*(?:\b\d+ (?:failed|passed)\b.* in [\d.]+s|test result: .* finished in [\d.]+s|^\s*Duration\s+[\d.]+m?s"
    r"|^\s*\d+ (?:passed|failed) \([\d.]+m?s?\)).*$",
    re.MULTILINE,
)


def repeated_failures(payload: dict, since: float) -> dict[str, int]:
    """`since`の後の実行で続けて失敗し、最後の実行でも失敗した試験と、続いた回数を返す。

    所要を含む集計行が同じ出力は、同じログの読み直しとして1回に数える。
    pyfltr: allow-comment(判断の理由)
    """
    streaks: dict[str, int] = {}
    seen: set[str] = set()
    for text in _results(payload, since):
        clean = _ESCAPE.sub("", text)
        summaries = _RUN_SUMMARY.findall(clean)
        if not summaries or summaries[-1] in seen:
            continue
        seen.add(summaries[-1])
        failed = {name.strip() for pattern in _FAILED for name in pattern.findall(clean)}
        streaks = {name: streaks.get(name, 0) + 1 for name in failed}
    return {name: count for name, count in streaks.items() if count >= REPEATED}


def _results(payload: dict, since: float) -> Iterator[str]:
    if is_antigravity_payload(payload):
        return
    session, path, agent = (
        value if isinstance(value := payload.get(key), str) and value else None
        for key in ("session_id", "transcript_path", "agent_id")
    )
    if session is None or path is None:
        return
    record = context_usage_record.own_record(session, "codex" if is_codex_payload(payload) else "claude", path, agent_id=agent)
    if record is None or (data := read_transcript_bytes(str(record))) is None:
        return
    recent = []
    for line in reversed(json_lines.split_lines(data)):
        if not any(marker in line for marker in _RESULT_MARKERS) or (entry := record_rows.decode_row(line)) is None:
            continue
        if (stamp := _timestamp(entry.get("timestamp"))) is None:
            continue
        if stamp <= since:
            break
        if agent is None and record_rows.is_sidechain(entry):
            continue
        recent.append(entry)
    for entry in reversed(recent):
        for result in record_operations.tool_results(entry):
            yield _text(result.output)


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _text(output: object) -> str:
    if isinstance(output, str):
        return output
    if not isinstance(output, list):
        return ""
    return "\n".join(block["text"] for block in output if isinstance(block, dict) and isinstance(block.get("text"), str))
