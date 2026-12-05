"""旧版の待機が移譲に備えて残したrun（`retain_for_handoff`）の受領の証拠を、会話記録から読む。  pyfltr: allow-comment

旧版はこのrunの結果を出力しただけでは受領済みとせず、呼び出した会話の記録に本文と通知が見えたかを結果・通知ごとに確かめた。
新版はその判定を読むだけで写し、証拠の無い結果と通知を後任の待機が案内し直す（at-least-once）。
照合は旧版の出力の形（`wait_receipt.py`の`_match_receipts`）に合わせる。本モジュールは`wait_legacy`と一緒に消す。
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import json
import pathlib
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from agent_toolkit._agents_server import retained_results, shared_layout, wait_journal, wait_summary
from agent_toolkit._common import session_record_paths, transcript
from agent_toolkit._common.json_lines import split_lines
lazy from agent_toolkit._atk import managed_temp

_RECEIPT_PREFIX = "待機結果の保存先: "
_NOTICE_RUN_PREFIX = "通知本文のrun記録: "
_TERMINAL = frozenset({"completed", "failed", "interrupted"})


@dataclasses.dataclass(frozen=True)
class Receipt:
    result: bool = False
    notice_ids: frozenset[str] = frozenset()

    def contains_notice(self, path: pathlib.Path) -> bool:
        return path.stem.partition(".")[2] in self.notice_ids


def receipts(run_path: pathlib.Path, rows: Sequence[dict[str, Any]], state_root: pathlib.Path | None) -> dict[str, Receipt]:
    """runを出力した会話の記録から、sessionごとの本文と通知の受領を返す。読めなければ受領なしとする。  pyfltr: allow-comment"""
    outputs = _printed_waits(_printer(run_path), state_root).get(f"{_RECEIPT_PREFIX}{run_path}", ())
    if not outputs:
        return {}
    found: dict[str, Receipt] = {}
    expected_notices = wait_summary.notice_text(rows)
    blocks = _notice_blocks(rows)
    for visible in outputs:
        lines = frozenset(split_lines(visible))
        notices = _visible_notices(visible, blocks, run_path, expected_notices)
        for row in rows:
            identifier = row["session_id"]
            previous = found.get(identifier, Receipt())
            terminal = row.get("status") in _TERMINAL
            found[identifier] = Receipt(
                result=previous.result or (terminal and _terminal_visible(run_path, visible, lines, row, identifier)),
                notice_ids=previous.notice_ids.union(notices.get(identifier, ())),
            )
    return found


def _printer(run_path: pathlib.Path) -> str:
    """runを出力した会話。旧版の書込主体の索引が示す会話を優先し、無ければ書込主体の名前の会話とする。  pyfltr: allow-comment"""
    root, writer = run_path.parent.parent.parent.name, run_path.parent.name
    with contextlib.suppress(OSError, ValueError):
        data = json.loads((run_path.parents[2] / "hosts" / writer).read_text(encoding="utf-8"))
        host = data.get("host_session_id") if isinstance(data, dict) and data.get("version") == 1 else None
        if isinstance(host, str) and shared_layout.valid_session_id(host):
            return host
    return root if writer == "root.json" else pathlib.Path(writer).stem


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
                    if not visible.startswith(_RECEIPT_PREFIX):
                        continue
                    marker, _, body = visible.partition("\n")
                    outputs.setdefault(marker.rstrip("\r"), []).append(body)
    return outputs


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
    """REPLの結果の表示から、待機の出力の文字列を取り出す。  pyfltr: allow-comment"""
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


def _notice_blocks(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[tuple[str, str | None]]]:
    blocks: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
    for row in rows:
        session, notices = row["session_id"], row.get("notices")
        for notice in notices if isinstance(notices, list) else []:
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
        (line == f"{_NOTICE_RUN_PREFIX}{path}" and path.is_file()) or _file_has_notices(line, expected)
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
        # 同文が一部だけ記録にある時は、どのIDだったかを確定できない。  # pyfltr: allow-comment
        if has_reference or counts[block] == len(pairs):
            for session, notice_id in pairs:
                if notice_id is not None:
                    verified[session].add(notice_id)
    return verified


def _terminal_visible(path: pathlib.Path, visible: str, lines: frozenset[str], row: dict, identifier: str) -> bool:
    # 旧版の終了行は受領の証拠の項目を出さなかった。  # pyfltr: allow-comment
    terminal = wait_summary.terminal_line(
        {key: value for key, value in row.items() if key != wait_journal.SAVED_BODY_RECEIPT_KEY}
    )
    if terminal not in lines:
        return False
    body_path = row.get("agent_message_path")
    if isinstance(body_path, str) and _read_body(pathlib.Path(body_path), limit=1):
        return True
    body = row.get("agent_message")
    if not isinstance(body, str):
        body = _saved_result_body(path, identifier, row)
    return isinstance(body, str) and f"\n{terminal}\n{wait_summary.body_block(identifier, body)}" in f"\n{visible}"


def _saved_result_body(path: pathlib.Path, identifier: str, row: dict) -> str | None:
    """出力の行に本文が無い時は、同じrunの退避物から状態と終了が一致する本文を1つに決める。  pyfltr: allow-comment"""
    stash = path.with_suffix("")
    candidates: list[object] = []
    with contextlib.suppress(OSError, ValueError):
        candidates.append(json.loads((stash / "results" / f"{identifier}.json").read_text(encoding="utf-8")))
    with contextlib.suppress(OSError, ValueError, AttributeError):
        snapshot = json.loads((stash / "handoff-results" / f"{identifier}.json").read_text(encoding="utf-8"))
        candidates.extend(entry.get("payload") for entry in snapshot.values() if not entry.get("received"))
    bodies = {
        body
        for payload in candidates
        if isinstance(payload, dict)
        and payload.get("status") == row.get("status")
        and retained_results.result_end(payload) == retained_results.result_end(row)
        and isinstance(body := payload.get("agent_message"), str)
    }
    return next(iter(bodies)) if len(bodies) == 1 else None
