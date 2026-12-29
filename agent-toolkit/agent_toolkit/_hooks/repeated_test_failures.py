from __future__ import annotations

import datetime
import itertools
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
    re.compile(r"^(?:FAILED|ERROR)\s+(\S+?::[^\s\[]+\[.*?\](?=\s+- |\s*$)|\S+::\S+)", re.MULTILINE),
    # Windowsの端末では、失敗の印が`x`になる（`playwright`の`lib/reporters/list.js`）。 pyfltr: allow-comment(外部制約)
    re.compile(r"^\s*(?:\d+:)?\s*(?:✘|x(?=.* › ))\s+\d+\s+(?:\[[^\]]+\]\s+›\s+)?(.+?)(?:\s+\([\d.]+m?s?\))?\s*$", re.MULTILINE),
    re.compile(r"^\s*FAIL\s+(?:(?:\|[^|\n]+\||[\w-]+)\s+)?(\S+\.(?:test|spec)\.\S+(?:\s+>\s+.+)?)$", re.MULTILINE),
    re.compile(r"^test (\S+) \.\.\. FAILED", re.MULTILINE),
)
_RESULT_LINE = re.compile(
    r"^(?:.*\b\d+ (?:failed|passed|errors?)\b.* in [\d.]+s.*|.*test result: .*|\s*Tests\s+\d.*|\s*Duration\s+[\d.]+m?s.*"
    r"|\s*\d+ (?:failed|passed)(?:\s+\([\d.]+m?s?\))?\s*)$",
    re.MULTILINE | re.ASCII,
)
_COUNT = re.compile(r"\b(\d+) (failed|passed|errors?)\b", re.ASCII)
_EDGE = re.compile(
    r"^(?!.*test result:).*\b\d+ (?:failed|passed|errors?)\b.* in [\d.]+s.*\n?|^\s*Tests\s+\d.*\n?|^\s*\d+ passed \([\d.]+m?s?\)\s*?(?:\n|\Z)"
    r"|^(?=\s*Finished .*target\(s\) in )|^(?=Running \d+ tests? using )",
    re.MULTILINE | re.ASCII,
)
_RUNNER = re.compile(r"\b(?:pytest|vitest|playwright|test)\b", re.ASCII)
_TEST_FILE = re.compile(r"[\w.-]*(?:test|spec)[\w.-]*\.(?:py|[cm]?[jt]sx?)\b", re.ASCII)
_SELECTOR = re.compile(r"\s(?:-k|-t|-g|--grep)[\s=]")
_EXPANSION = re.compile(r"[*${]")
_REDIRECT = re.compile(r">{1,2}\s*[\"']?([^\s\"'&|;>]+)")
_SEPARATOR = re.compile(r"[;|&\n]+")
_ASSIGNMENT = re.compile(r"^\w+=")
_POWERSHELL_ASSIGNMENT = re.compile(r"(?:^|(?<=;))\s*(\$\w+)\s*=\s*", re.MULTILINE)
_FOREACH = re.compile(r"^\s*(?:foreach-object|foreach|%)\s*\{", re.IGNORECASE)
_VARIABLE = re.compile(r"\$\w+")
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
        # PowerShellのコマンドと別名。大文字と小文字を区別しない。 pyfltr: allow-comment(外部制約)
        "dir",
        "findstr",
        "format-list",
        "format-table",
        "gc",
        "gci",
        "get-childitem",
        "get-content",
        "get-item",
        "measure-object",
        "more",
        "out-host",
        "out-string",
        "select",
        "select-object",
        "select-string",
        "set-location",
        "sls",
        "sort-object",
        "start-sleep",
        "test-path",
        "type",
        "where-object",
        "write-host",
        "write-output",
    ]
)


class _Run(NamedTuple):
    command: str | None
    output: str


class _Logged(NamedTuple):
    order: int
    command: str


def repeated_failures(payload: dict, since: float) -> dict[str, int]:
    """`since`の後の別々の実行で繰り返し失敗し、その後に成功を観測していない試験と、失敗した回数を返す。

    直す間に別の試験を動かすのは通常の作業なので、回数を消すのは、その試験を含む実行で失敗しなかったと分かる時に限る。
    pyfltr: allow-comment(判断の理由)
    """
    counts: dict[str, int] = {}
    sizes: dict[str, int] = {}
    shown_by: dict[str, set[str | None]] = {}
    read: set[int] = set()
    logs: dict[str, _Logged] = {}
    for order, (command, text) in enumerate(_runs(payload, since)):
        display = command is None or _only_displays(command)
        if command is not None and not display:
            logs.update(dict.fromkeys(_REDIRECT.findall(command), _Logged(order, command)))
        clean = _ESCAPE.sub("", text)
        lines = _RESULT_LINE.findall(clean)
        if not lines:
            continue
        # 速い試験や、全部が失敗したPlaywrightは、別の実行でも集計行が同じになる。
        # 同じ集計行を別の実行とみなすのは、同じコマンドの再実行と、別の実行が書いたと分かるログの表示に限る。
        # pyfltr: allow-comment(外部制約)
        logged = _logged(command, logs) if display else _Logged(order, command or "")
        commands = shown_by.setdefault(lines[-1], set())
        if logged is not None and display:
            reread = logged.order in read
        else:
            reread = bool(commands) and (display or command not in commands)
        if reread:
            continue
        commands.add(command)
        if logged is not None:
            read.add(logged.order)
        ran = "" if logged is None else logged.command
        failed: set[str] = set()
        for part in _split_runs(ran, clean):
            size = _total(part.found)
            for name in part.failed:
                if name not in failed or name not in counts:
                    counts[name] = counts.get(name, 0) + 1
                sizes[name] = size
            failed |= part.failed
            if _shows_all_failures(part.found, part.failed):
                for name in counts.keys() - part.failed:
                    if part.covers(name, wide=size >= sizes[name]):
                        del counts[name]
        found = _tallies(lines)
        if _shows_all_failures(found, failed):
            size = _total(found)
            counts = {
                name: count
                for name, count in counts.items()
                if name in failed or not _covers(ran, name, wide=size >= sizes[name])
            }
    return {name: count for name, count in counts.items() if count >= REPEATED}


def _tallies(lines: list[str]) -> list[tuple[str, str]]:
    # cargoは試験の実行ファイルごとに集計行を出し、速い試験では同じ行が並ぶ。 pyfltr: allow-comment(外部制約)
    distinct = lines if any("test result:" in line for line in lines) else dict.fromkeys(lines)
    return [count for line in distinct for count in _COUNT.findall(line)]


def _total(found: list[tuple[str, str]], *kinds: str) -> int:
    return sum(int(count) for count, kind in found if not kinds or kind in kinds)


def _shows_all_failures(found: list[tuple[str, str]], failed: set[str]) -> bool:
    return bool(found) and _total(found, "failed", "error", "errors") <= len(failed)


class _Part(NamedTuple):
    command: str
    exact: bool
    text: str
    found: list[tuple[str, str]]
    failed: set[str]

    def covers(self, name: str, *, wide: bool) -> bool:
        """どの実行がどのファイルを動かしたかを読み分けられないコマンドでは、別のファイルの試験の合格と区別できない。
        pyfltr: allow-comment(判断の理由)
        """
        if _shows_pass(self.text, name):
            return True
        files = set(_TEST_FILE.findall(self.command))
        own = _TEST_FILE.search(name)
        if files and not (own is not None and own.group() in files and (self.exact or len(files) == 1)):
            return False
        return _covers(self.command, name, wide=wide)


def _split_runs(command: str, text: str) -> list[_Part]:
    starts = [0, *(edge.end() for edge in _EDGE.finditer(text)), len(text)]
    texts: list[str] = []
    shown: dict[str, int] = {}
    pending = ""
    for start, end in itertools.pairwise(starts):
        pending += text[start:end]
        lines = _RESULT_LINE.findall(pending)
        if not _tallies(lines):
            continue
        # 所要まで同じ集計行は、同じ実行をもう一度表示したものとして扱う。 pyfltr: allow-comment(判断の理由)
        summary = "" if "test result:" in pending else "\n".join(lines)
        if summary and (earlier := shown.setdefault(summary, len(texts))) < len(texts):
            texts[earlier] += pending
        else:
            texts.append(pending)
        pending = ""
    if texts:
        texts[-1] += pending
    else:
        texts = [pending]
    statements = [part for part in _SEPARATOR.split(command.replace("\\\n", " ")) if _RUNNER.search(part)]
    exact = len(statements) == len(texts)
    return [
        _Part(statements[index] if exact else command, exact, part, _tallies(_RESULT_LINE.findall(part)), _failed_names(part))
        for index, part in enumerate(texts)
    ]


def _failed_names(text: str) -> set[str]:
    return {name.strip() for pattern in _FAILED for name in pattern.findall(text)}


def _shows_pass(text: str, name: str) -> bool:
    escaped = re.escape(name)
    return (
        re.search(rf"^(?:.*\s)?PASSED {escaped}\s*$|^{escaped} PASSED(?!\S)|^test {escaped} \.\.\. ok$", text, re.MULTILINE)
        is not None
    )


def _only_displays(command: str) -> bool:
    variables = set(_POWERSHELL_ASSIGNMENT.findall(command))
    for segment in _SEPARATOR.split(command):
        # `ForEach-Object { … }`は、波かっこの中の命令で決まる。 pyfltr: allow-comment(外部制約)
        body = _FOREACH.sub("", _POWERSHELL_ASSIGNMENT.sub("", segment))
        words = [word for word in body.split() if not _ASSIGNMENT.match(word)]
        if not words or (first := words[0].lstrip("(")) == "}":
            continue
        variable = _VARIABLE.match(first)
        if first.lower() not in _DISPLAY and not (variable and variable.group() in {"$_", *variables}):
            return False
    return True


def _logged(command: str | None, logs: dict[str, _Logged]) -> _Logged | None:
    if command is None:
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        words = []
    # `shlex`は、Windowsのパスの区切りを消す。 pyfltr: allow-comment(外部制約)
    words += [word.strip("\"'();") for word in command.split()]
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
    recorded: set[object] = set()
    for entry in reversed(recent):
        for call in record_operations.tool_calls(entry):
            commands[call.call_id] = _command(call.decoded_input)
        for result in record_operations.tool_results(entry):
            recorded.add(result.call_id)
            yield _Run(commands.get(result.call_id), _text(result.output))
    # Claude Codeは、`PostToolUse`を呼んだ後でその実行の結果を会話の記録へ書く（2.1.358で確認）。
    # pyfltr: allow-comment(外部制約)
    if payload.get("tool_use_id") not in {None, *recorded} and isinstance(response := payload.get("tool_response"), dict):
        file = response.get("file")
        texts = (response.get("stdout"), response.get("stderr"), file.get("content") if isinstance(file, dict) else None)
        yield _Run(_command(payload.get("tool_input")), "\n".join(text for text in texts if isinstance(text, str)))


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
