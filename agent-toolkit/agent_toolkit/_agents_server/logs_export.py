from __future__ import annotations

import contextlib
import dataclasses
import os
import pathlib
import re
import sys
import typing

from agent_toolkit._agents_server import logs_markdown, record_paths
from agent_toolkit._atk import logs_since, outcome, session_record_format
from agent_toolkit._common import agents_db, display_time, host_homes
from agent_toolkit._common.next_action import recover_from_failure, report
from agent_toolkit._common.record_rows import RowHistory

MISSING_RECORD_NEXT_ACTION = "`atk agents list --include-terminated`でsession_idを確かめてから再実行してください"
_UNREADABLE_RECORD_NEXT_ACTION = "記録ファイルの権限を確かめてから再実行してください"
_BROKEN_LINES_NEXT_ACTION = recover_from_failure(
    component="ログの解析",
    evidence="元ログ",
    first_step="解析できなかった行が記録形式に従っているか確認してください",
    retry="形式の不整合を是正してから読み取りを再実行してください",
)
_OUTPUT_DIR_NEXT_ACTION = "`--output-dir`を書き込み可能で同名のファイルが無いディレクトリへ変えて再実行してください"


@dataclasses.dataclass(frozen=True)
class RecordTarget:
    engine: str
    path: pathlib.Path
    session_id: str
    started_at: str | None


@dataclasses.dataclass(frozen=True)
class Conversation:
    session_id: str
    record: record_paths.SessionRecord


def conversations_of(session_id: str) -> list[Conversation]:
    known = agents_db.conversation_history(session_id) if agents_db.is_agent_id(session_id) else []
    found: list[Conversation] = []
    missing: list[str] = []
    for conversation in known or [session_id]:
        record = record_paths.find_session_record(conversation)
        if record is None:
            missing.append(conversation)
        else:
            found.append(Conversation(conversation, record))
    if not found:
        outcome.report_failure(f"セッションの記録が見つかりません: {session_id}", next_action=MISSING_RECORD_NEXT_ACTION)
    elif missing:
        report(
            f"{session_id}の会話{len(known)}件のうち{len(missing)}件は記録が見つからず、出力に含まれません: "
            f"{', '.join(missing)}",
            next_action="出力に無い会話の分は未確認として扱ってください",
        )
    return found


def replaced_line(previous: str, following: str) -> str:
    return f"--- 会話が替わった: {previous} → {following} ---"


class LogReader:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self.stream: typing.BinaryIO | None = None
        self.pending = b""
        self.history = RowHistory()

    def read(self, session_id: str, follow: contextlib.ExitStack | None = None) -> list[dict[str, typing.Any]] | None:
        try:
            if follow is None:
                with self.path.open("rb") as stream:
                    complete, _ = session_record_format.split_unfinished_line(stream.read())
            else:
                if self.stream is None:
                    self.stream = follow.enter_context(self.path.open("rb"))
                if not (data := self.stream.read()):
                    return []
                complete, _, self.pending = (self.pending + data).rpartition(b"\n")
        except OSError as error:
            outcome.report_failure(
                f"セッションの記録を読めません: {session_id}: {error}", next_action=_UNREADABLE_RECORD_NEXT_ACTION
            )
            return None
        records, broken = session_record_format.parse_records(complete, history=self.history)
        if broken:
            report(f"解析できない行: {broken}: {self.path}", next_action=_BROKEN_LINES_NEXT_ACTION)
        return records


def export_logs(
    *,
    session_id: str | None,
    project_dir: pathlib.Path | None,
    latest: int | None,
    output_format: str,
    output_dir: pathlib.Path | None,
    include_thinking: bool,
    include_subagents: bool,
    tool_details: bool,
    verbose: bool = False,
) -> int:
    if session_id is not None:
        targets = [
            _target(item.record.engine, path, item.session_id)
            for item in conversations_of(session_id)
            for path in item.record.paths
        ]
        if not targets:
            return 2
    else:
        targets = _bulk_targets(project_dir)
        if latest is not None:
            targets = targets[:latest]
    if not targets:
        outcome.report_failure(
            "対象のセッション記録が見つかりません",
            next_action="`--project-dir`の作業ディレクトリを確かめるか、`--all`で全プロジェクトの記録を対象にする",
        )
        return 2

    destinations: list[pathlib.Path] | None = None
    if output_dir is not None:
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            destinations = _destinations(output_dir, targets)
        except (OSError, FileExistsError) as error:
            outcome.report_failure(f"出力先を準備できません: {error}", next_action=_OUTPUT_DIR_NEXT_ACTION)
            return 2

    parts: list[tuple[pathlib.Path, list[dict[str, typing.Any]]]] = []
    for index, target in enumerate(targets):
        records = LogReader(target.path).read(target.session_id)
        if records is None:
            return 2
        if output_format == "markdown":
            parts.append((target.path, records))
            if (
                destinations is None
                and session_id is not None
                and index + 1 < len(targets)
                and targets[index + 1].session_id == target.session_id
            ):
                continue
            rendered = logs_markdown.render_session(
                target.engine,
                parts[0][1],
                target.session_id,
                parts[0][0],
                additional=parts[1:],
                include_thinking=include_thinking,
                include_subagents=include_subagents,
                tool_details=tool_details,
            )
            parts.clear()
        else:
            rendered = _render_text(target, records, bulk=session_id is None, verbose=verbose)
        if destinations is None:
            sys.stdout.write(rendered)
            if index + 1 < len(targets):
                sys.stdout.write("\n")
                if session_id is not None and target.session_id != targets[index + 1].session_id:
                    sys.stdout.write(f"{replaced_line(target.session_id, targets[index + 1].session_id)}\n\n")
        else:
            destination = destinations[index]
            try:
                with destination.open("x", encoding="utf-8") as stream:
                    stream.write(rendered)
            except OSError as error:
                outcome.report_failure(f"出力ファイルを書けません: {destination}: {error}", next_action=_OUTPUT_DIR_NEXT_ACTION)
                return 2
            print(f"出力: {destination}")
    return 0


def _bulk_targets(project_dir: pathlib.Path | None) -> list[RecordTarget]:
    targets: list[RecordTarget] = []
    project = os.path.abspath(os.fspath(project_dir)) if project_dir is not None else None
    claude_projects = host_homes.claude_config_dir() / "projects"
    if claude_projects.is_dir():
        if project is None:
            project_roots = sorted(path for path in claude_projects.iterdir() if path.is_dir())
        else:
            project_roots = [claude_projects / re.sub(r"[^0-9A-Za-z]", "-", project)]
        for root in project_roots:
            if not root.is_dir():
                continue
            for path in sorted(root.glob(f"*{session_record_format.RECORD_SUFFIX}")):
                if path.is_file():
                    targets.append(_target("claude", path, path.stem))
    for path in sorted(session_record_format.codex_session_records(host_homes.codex_home())):
        if project is not None and _first_codex_cwd(path) != project:
            continue
        targets.append(_target("codex", path, session_record_format.codex_session_id(path)))
    targets.sort(key=lambda item: (display_time.iso_sort_key(item.started_at), item.session_id), reverse=True)
    return targets


def _target(engine: str, path: pathlib.Path, session_id: str) -> RecordTarget:
    try:
        with path.open("rb") as stream:
            for line in stream:
                records, _ = session_record_format.parse_records(line)
                if not records:
                    continue
                record = records[0]
                timestamp = record.get("timestamp")
                if not isinstance(timestamp, str) and engine == "codex":
                    payload = record.get("payload")
                    timestamp = payload.get("timestamp") if isinstance(payload, dict) else None
                if isinstance(timestamp, str):
                    return RecordTarget(engine, path, session_id, timestamp)
    except OSError:
        pass
    return RecordTarget(engine, path, session_id, None)


def _first_codex_cwd(path: pathlib.Path) -> str | None:
    try:
        with path.open("rb") as stream:
            first_line = next(stream, b"")
    except OSError:
        return None
    records, _ = session_record_format.parse_records(first_line)
    if not records or records[0].get("type") != "session_meta":
        return None
    payload = records[0].get("payload")
    cwd = payload.get("cwd") if isinstance(payload, dict) else None
    return cwd if isinstance(cwd, str) else None


def _destinations(output_dir: pathlib.Path, targets: list[RecordTarget]) -> list[pathlib.Path]:
    destinations: list[pathlib.Path] = []
    chosen: set[pathlib.Path] = set()
    for target in targets:
        started = display_time.iso_sort_key(target.started_at)
        stem = (
            started.astimezone().strftime("%Y%m%d_%H%M%S")
            if target.started_at and started.year > 1
            else _safe_stem(target.session_id)
        )
        primary = output_dir / f"{stem}.md"
        if primary.exists() or primary in chosen:
            base = f"{stem}_{_safe_stem(target.session_id)}"
            primary = output_dir / f"{base}.md"
            suffix = 2
            while primary in chosen:
                primary = output_dir / f"{base}_{suffix}.md"
                suffix += 1
        if primary.exists():
            raise FileExistsError(primary)
        chosen.add(primary)
        destinations.append(primary)
    return destinations


def _safe_stem(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z_-]", "-", value) or "session"


def _render_text(target: RecordTarget, records: list[dict[str, typing.Any]], *, bulk: bool, verbose: bool) -> str:
    items = [f"### {target.session_id}"] if bulk else []
    items.extend(text_items(target.engine, records, target.path, TextView(verbose=verbose)))
    return "".join(f"{item}\n\n" for item in items)


@dataclasses.dataclass(frozen=True)
class TextView:
    verbose: bool = False
    responses: bool = False
    since: logs_since.Instant | None = None
    until: logs_since.Instant | None = None


def text_items(engine: str, records: typing.Iterable[dict[str, typing.Any]], path: pathlib.Path, view: TextView) -> list[str]:
    items: list[str] = []
    for event in session_record_format.record_events(engine, records, subagent=session_record_format.is_subagent_record(path)):
        if view.since is not None and not logs_since.is_later(event.timestamp, view.since):
            continue
        if view.until is not None and not logs_since.is_within(event.timestamp, view.until):
            continue
        detail = event.text or event.name or ""
        if view.responses:
            if event.kind != "assistant" or not detail.strip():
                continue
        elif not view.verbose:
            if event.kind in {"tool_call", "thinking"} or (
                event.kind == "tool_result" and not (event.detail or {}).get("is_error")
            ):
                continue
            detail = _clip(detail)
        items.append(
            f"[{display_time.format_display_iso(event.timestamp or '', seconds=True, unknown='-')}] {event.kind}: {detail}"
        )
    return items


def _clip(text: str) -> str:
    normalized = text.strip()
    if len(normalized) <= session_record_format.SUMMARY_TEXT_LIMIT:
        return normalized
    return normalized[: session_record_format.SUMMARY_TEXT_LIMIT] + session_record_format.OMISSION_MARK
