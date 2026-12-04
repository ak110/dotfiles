from __future__ import annotations

import ast
import contextlib
import dataclasses
import json
import pathlib
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence

from agent_toolkit._agents_server import handoff_wait_results, retained_results, wait_run, wait_summary
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import session_record_paths, transcript
from agent_toolkit._common.json_lines import split_lines


@dataclasses.dataclass(frozen=True)
class Receipt:
    result: bool = False
    notice_ids: frozenset[str] = frozenset()

    def contains_notice(self, path: pathlib.Path) -> bool:
        return path.stem.partition(".")[2] in self.notice_ids


def _receipt_text(value: object, depth: int = 0) -> Iterator[str]:
    if depth > 4:
        return
    if isinstance(value, str):
        yield value
        if value.lstrip().startswith(("{", "[")):
            with contextlib.suppress(ValueError):
                yield from _receipt_text(json.loads(value), depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _receipt_text(item, depth + 1)
    elif isinstance(value, dict):
        for key in ("stdout", "output", "text", "content"):
            if key in value:
                yield from _receipt_text(value[key], depth + 1)


def _tool_results(entry: dict, engine: str) -> Iterator[object]:
    if engine == "codex":
        payload = entry.get("payload")
        if (
            entry.get("type") == "response_item"
            and isinstance(payload, dict)
            and payload.get("type") in {"custom_tool_call_output", "function_call_output"}
        ):
            yield payload.get("output")
        return
    message = entry.get("message")
    if not isinstance(message, dict):
        return
    content = message.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                yield block.get("content")


_STRING_FRAGMENT = re.compile(r"""[ ]*(?P<value>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")(?P<more> \+|,)?""")


def _repl_output(text: str) -> str:
    lines = split_lines(text)
    if (
        len(lines) > 2
        and lines[0].startswith("<system>")
        and lines[0].endswith("</system>")
        and lines[1].startswith("<event")
        and lines[2].startswith("<result>")
    ):
        text = "\n".join(lines[2:]) + "\n"
    if not text.startswith("<result>"):
        return text
    visible = text.removeprefix("<result>").rstrip().removesuffix("</result>")
    if not visible.startswith("{\n"):
        return visible
    parts: list[str] = []
    continuing = False
    for line in split_lines(visible):
        if not parts and not continuing:
            if not line.startswith("  out: "):
                continue
            line = line.removeprefix("  out: ")
        elif not line.startswith("    "):
            break
        match = _STRING_FRAGMENT.fullmatch(line)
        if match is None:
            break
        try:
            part = ast.literal_eval(match["value"])
        except SyntaxError, ValueError:
            break
        if not isinstance(part, str):
            break
        parts.append(part)
        continuing = match["more"] == " +"
        if not continuing:
            break
    return "".join(parts)


def _printed_waits(owner: str, state_root: pathlib.Path | None) -> dict[str, list[str]]:
    record = session_record_paths.find_session_record(owner, state_root=state_root)
    if record is None or record.engine not in {"claude", "codex", "agy"}:
        return {}
    outputs: dict[str, list[str]] = {}
    for path in record.paths:
        for entry in transcript.read_transcript_entries(str(path)):
            for result in _tool_results(entry, record.engine):
                for text in _receipt_text(result):
                    visible = _repl_output(text)
                    if not visible.startswith(wait_run.HANDOFF_RECEIPT_PREFIX):
                        continue
                    marker, _, body = visible.partition("\n")
                    outputs.setdefault(marker.rstrip("\r"), []).append(body)
    return outputs


def _read_body(path: pathlib.Path, *, limit: int = -1) -> str | None:
    try:
        if not path.is_file():
            return None
        with path.open(encoding="utf-8", newline="") as stream:
            return stream.read(limit)
    except OSError, UnicodeError, ValueError:
        return None


def _file_has_notices(line: str, expected: str) -> bool:
    if not line.startswith(wait_summary.NOTICE_FILE_PREFIX):
        return False
    path = pathlib.Path(line.removeprefix(wait_summary.NOTICE_FILE_PREFIX))
    try:
        if (
            not path.is_absolute()
            or not path.resolve().is_relative_to(managed_temp.temp_root_path().resolve())
            or not re.fullmatch(r"notices(?:-[0-9]+)?\.md", path.name)
        ):
            return False
    except OSError, RuntimeError, managed_temp.ManagedTempError:
        return False
    return _read_body(path, limit=len(expected) + 1) == expected


def _notice_blocks(rows: list[dict]) -> dict[str, list[tuple[str, str | None]]]:
    blocks: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
    for row in rows:
        session = row.get("session_id")
        if not isinstance(session, str) or not isinstance(row.get("notices"), list):
            continue
        for notice in row["notices"]:
            if isinstance(notice, dict) and isinstance(body := notice.get("body"), str):
                notice_id = notice.get("notice_id")
                blocks[wait_summary.body_block(session, body)].append(
                    (session, notice_id if isinstance(notice_id, str) and notice_id else None)
                )
    return blocks


def _visible_notices(
    visible: str, blocks: dict[str, list[tuple[str, str | None]]], path: pathlib.Path, expected: str
) -> dict[str, set[str]]:
    if not blocks:
        return {}
    visible = "\n" + visible
    marker = "\n" + wait_summary.WAIT_BODY_START_PREFIX
    header = visible.partition("\n終了: ")[0].partition(marker)[0]
    has_reference = any(
        (line == f"{wait_summary.NOTICE_RUN_PREFIX}{path}" and path.is_file()) or _file_has_notices(line, expected)
        for line in split_lines(header)
    )
    counts: Counter[str] = Counter()
    if not has_reference and visible[len(header) :].startswith(marker):
        pos = len(header) + 1
        while block := max((item for item in blocks if visible.startswith(item, pos)), key=len, default=""):
            counts[block] += 1
            pos += len(block)
    verified: dict[str, set[str]] = defaultdict(set)
    for block, pairs in blocks.items():
        # 同文が一部だけ見える時は、どのIDだったかを確定できない。  # pyfltr: allow-comment
        if has_reference or counts[block] == len(pairs):
            for session, notice_id in pairs:
                if notice_id is not None:
                    verified[session].add(notice_id)
    return verified


def _saved_result_body(path: pathlib.Path, identifier: str, row: dict) -> str | None:
    stash = path.with_suffix("")
    try:
        result = retained_results.read_handoff_stash(stash / "results" / f"{identifier}.json", path.parent.name)
        if result is not None:
            candidates = [result]
        else:
            snapshot = handoff_wait_results.snapshot_path(stash, identifier)
            candidates = [candidate.payload for candidate in handoff_wait_results.read_prior_snapshot(snapshot, received=False)]
    except OSError, ValueError:
        # 受領の補助読取だけを諦め、回復用の候補と後任での診断を残す。  # pyfltr: allow-comment
        return None
    bodies = {
        body
        for payload in candidates
        if payload.get("status") == row.get("status")
        and retained_results.result_end(payload) == retained_results.result_end(row)
        and isinstance(body := payload.get("agent_message"), str)
    }
    return next(iter(bodies)) if len(bodies) == 1 else None


def _terminal_visible(path: pathlib.Path, visible: str, lines: frozenset[str], row: dict, identifier: str) -> bool:
    terminal = wait_summary.terminal_line(row)
    if terminal not in lines:
        return False
    body_path = row.get("agent_message_path")
    if isinstance(body_path, str) and _read_body(pathlib.Path(body_path), limit=1):
        return True
    body = row.get("agent_message")
    if not isinstance(body, str):
        body = _saved_result_body(path, identifier, row)
    return isinstance(body, str) and f"\n{terminal}\n{wait_summary.body_block(identifier, body)}" in f"\n{visible}"


class HandoffReceipts:
    def __init__(self, state_root: pathlib.Path | None) -> None:
        self._state_root = state_root
        self._per_owner: dict[str, dict[str, list[str]]] = {}
        self._runs: dict[tuple[str, pathlib.Path], dict[str, Receipt]] = {}

    def received(self, owner: str, path: pathlib.Path, run: wait_run.WaitRun, identifier: str) -> Receipt:
        key = (owner, path)
        if key not in self._runs:
            if owner not in self._per_owner:
                self._per_owner[owner] = _printed_waits(owner, self._state_root)
            outputs = self._per_owner[owner].get(wait_run.handoff_receipt_line(path), ())
            self._runs[key] = _match_receipts(path, run, outputs)
        return self._runs[key].get(identifier, Receipt())


def confirmed_deliveries(
    directory: pathlib.Path, turns: dict[str, int], owner: str, state_root: pathlib.Path | None
) -> set[str]:
    confirmed: set[str] = set()
    receipts = HandoffReceipts(state_root)
    for path in directory.glob("*.json"):
        if path.name == "current.json":
            continue
        with contextlib.suppress(OSError, UnicodeError, ValueError):
            run = wait_run.read_run(path)
            if run is None or isinstance(run, wait_run.RunningRun) or run.stream != "stdout":
                continue
            for identifier, seq in run.result_turns.items():
                if identifier in confirmed or turns.get(identifier) != seq:
                    continue
                if run.retain_for_handoff:
                    received = receipts.received(owner, path, run, identifier).result
                else:
                    # CLI単独の回収は標準出力の書き出しまで進んだrunを使う。  # pyfltr: allow-comment
                    received = isinstance(run, (wait_run.ForegroundDeliveredRun, wait_run.ConsumedRun)) and any(
                        isinstance(row := json.loads(line), dict)
                        and row.get("session_id") == identifier
                        and row.get("status") in {"completed", "failed", "interrupted"}
                        for line in split_lines(run.output)
                        if line.strip()
                    )
                if received:
                    confirmed.add(identifier)
            if confirmed == turns.keys():
                break
    return confirmed


def _match_receipts(path: pathlib.Path, run: wait_run.WaitRun, outputs: Sequence[str]) -> dict[str, Receipt]:
    if not outputs or isinstance(run, wait_run.RunningRun) or run.stream != "stdout":
        return {}
    try:
        rows = [row for line in split_lines(run.output) if line.strip() and isinstance(row := json.loads(line), dict)]
    except ValueError:
        return {}
    receipts: dict[str, Receipt] = {}
    expected_notices = wait_summary.notice_text(rows)
    blocks = _notice_blocks(rows)
    for visible in outputs:
        lines = frozenset(split_lines(visible))
        notices = _visible_notices(visible, blocks, path, expected_notices)
        for row in rows:
            identifier = row.get("session_id")
            if not isinstance(identifier, str):
                continue
            previous = receipts.get(identifier, Receipt())
            terminal = row.get("status") in {"completed", "failed", "interrupted"}
            receipts[identifier] = Receipt(
                result=previous.result or (terminal and _terminal_visible(path, visible, lines, row, identifier)),
                notice_ids=previous.notice_ids.union(notices.get(identifier, ())),
            )
    return receipts
