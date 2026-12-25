from __future__ import annotations

import datetime
import re
import shlex
from typing import TYPE_CHECKING, NamedTuple

from agent_toolkit._common import context_usage_record, json_lines, record_operations, record_rows
from agent_toolkit._common.transcript import read_transcript_bytes
from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload

if TYPE_CHECKING:
    from collections.abc import Iterator

REPEATED = 2

_MARKERS = (b'"tool_use"', b'"tool_result"', b'_call"', b'_call_output"')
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


_COUNT_LINE = re.compile(
    r"^(?:.*\b\d+ (?:failed|passed|errors?)\b.* in [\d.]+s.*|.*test result: .*|\s*Tests\s+\d.*"
    r"|\s*\d+ (?:failed|passed)(?:\s+\([\d.]+m?s?\))?\s*)$",
    re.MULTILINE,
)
_COUNT = re.compile(r"\b(\d+) (failed|passed|errors?)\b")
_TEST_FILE = re.compile(r"[\w.-]*(?:test|spec)[\w.-]*\.(?:py|[cm]?[jt]sx?)\b")
_SELECTOR = re.compile(r"\s(?:-k|-t|-g|--grep)[\s=]")
_EXPANSION = re.compile(r"[*${]")
_REDIRECT = re.compile(r">{1,2}\s*[\"']?([^\s\"'&|;>]+)")
_SEPARATOR = re.compile(r"[;|&\n]+")
_ASSIGNMENT = re.compile(r"^\w+=")
_DISPLAY = frozenset(
    [
        "awk",
        "cat",
        "cd",
        "cut",
        "do",
        "done",
        "echo",
        "egrep",
        "fgrep",
        "grep",
        "head",
        "jq",
        "less",
        "ls",
        "printf",
        "ps",
        "rg",
        "sed",
        "sleep",
        "sort",
        "tail",
        "tr",
        "true",
        "uniq",
        "until",
        "wait",
        "wc",
    ]
)


class _Run(NamedTuple):
    command: str | None
    output: str


def repeated_failures(payload: dict, since: float) -> dict[str, int]:
    """`since`の後の別々の実行で繰り返し失敗し、その後に成功を観測していない試験と、失敗した回数を返す。

    直す間に別の試験を動かすのは通常の作業なので、回数を消すのは、その試験を含む実行で失敗しなかったと分かる時に限る。
    pyfltr: allow-comment(判断の理由)
    """
    counts: dict[str, int] = {}
    sizes: dict[str, int] = {}
    seen: dict[str, set[str | None]] = {}
    logs: dict[str, str] = {}
    for command, text in _runs(payload, since):
        display = command is None or _only_displays(command)
        if command is not None and not display:
            logs.update(dict.fromkeys(_REDIRECT.findall(command), command))
        clean = _ESCAPE.sub("", text)
        summaries = _RUN_SUMMARY.findall(clean)
        if not summaries:
            continue
        # 速い試験は所要まで同じ集計行になるため、同じコマンドの再実行は別の実行として数える。
        # pyfltr: allow-comment(判断の理由)
        if (commands := seen.setdefault(summaries[-1], set())) and (display or command not in commands):
            continue
        commands.add(command)
        failed = {name.strip() for pattern in _FAILED for name in pattern.findall(clean)}
        # cargoは試験の実行ファイルごと、VitestとPlaywrightは所要と別の行に、件数を出す。 pyfltr: allow-comment(外部制約)
        found = [_COUNT.findall(line) for line in set(_COUNT_LINE.findall(clean))]
        size = sum(int(count) for line in found for count, _kind in line)
        for name in failed:
            counts[name] = counts.get(name, 0) + 1
            sizes[name] = size
        ran = (_logged_command(command, logs) if display else command) or ""
        shown = bool(found) and sum(int(count) for line in found for count, kind in line if kind == "failed") <= len(failed)
        if shown:
            counts = {
                name: count
                for name, count in counts.items()
                if name in failed or not _covers(ran, name, wide=size >= sizes[name])
            }
    return {name: count for name, count in counts.items() if count >= REPEATED}


def _only_displays(command: str) -> bool:
    for segment in _SEPARATOR.split(command):
        words = [word for word in segment.split() if not _ASSIGNMENT.match(word)]
        if words and words[0] not in _DISPLAY:
            return False
    return True


def _logged_command(command: str | None, logs: dict[str, str]) -> str | None:
    if command is None:
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    return next((logs[word] for word in words if word in logs), None)


def _covers(command: str, name: str, *, wide: bool) -> bool:
    """対象を変数や範囲で渡した実行は、その試験が失敗した時より小さければ、含むと言えない。
    pyfltr: allow-comment(判断の理由)
    """
    function = name.rpartition("::")[2].partition("[")[0]
    files = _TEST_FILE.findall(command)
    if (own := _TEST_FILE.search(name)) is not None and own.group() in files:
        return function in command if f"{own.group()}::" in command or _SELECTOR.search(command) else True
    if files and not _EXPANSION.search(command):
        return False
    return wide and (_SELECTOR.search(command) is None or function in command)


def _runs(payload: dict, since: float) -> Iterator[_Run]:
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
        if not any(marker in line for marker in _MARKERS) or (entry := record_rows.decode_row(line)) is None:
            continue
        if (stamp := _timestamp(entry.get("timestamp"))) is None:
            continue
        if stamp <= since:
            break
        if agent is None and record_rows.is_sidechain(entry):
            continue
        recent.append(entry)
    commands: dict[object, str] = {}
    for entry in reversed(recent):
        for call in record_operations.tool_calls(entry):
            commands[call.call_id] = _command(call.decoded_input)
        for result in record_operations.tool_results(entry):
            yield _Run(commands.get(result.call_id), _text(result.output))


def _command(arguments: object) -> str:
    if isinstance(arguments, dict):
        arguments = arguments.get("command") or arguments.get("cmd") or f"cat {arguments.get('file_path')}"
    return arguments if isinstance(arguments, str) else str(arguments)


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
