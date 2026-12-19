from __future__ import annotations

import dataclasses
import datetime
import os
import pathlib
import re
import sys
import typing

from agent_toolkit._agents_server import logs_markdown, logs_since, record_paths
from agent_toolkit._atk import session_record_format
from agent_toolkit._common import display_time, host_homes
from agent_toolkit._common.next_action import recover_from_failure, report, report_failure

MISSING_RECORD_NEXT_ACTION = "`atk agents list --include-terminated`でsession_idを確かめてから再実行してください"
UNREADABLE_RECORD_NEXT_ACTION = "記録ファイルの権限を確かめてから再実行してください"
BROKEN_LINES_NEXT_ACTION = recover_from_failure(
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
        selected = record_paths.find_session_record(session_id)
        if selected is None:
            report_failure(f"sessionの記録が見つかりません: {session_id}", next_action=MISSING_RECORD_NEXT_ACTION)
            return 2
        targets = [_target(selected.engine, selected.paths[0], session_id)]
    else:
        targets = _bulk_targets(project_dir)
        if latest is not None:
            targets = targets[:latest]
    if not targets:
        report_failure(
            "対象のsession記録が見つかりません",
            next_action="`--project-dir`の作業ディレクトリを確かめるか、`--all`で全プロジェクトの記録を対象にする",
        )
        return 2

    destinations: list[pathlib.Path] | None = None
    if output_dir is not None:
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            destinations = _destinations(output_dir, targets)
        except (OSError, FileExistsError) as error:
            report_failure(f"出力先を準備できません: {error}", next_action=_OUTPUT_DIR_NEXT_ACTION)
            return 2

    for index, target in enumerate(targets):
        try:
            records, broken = session_record_format.parse_records(target.path.read_text(encoding="utf-8", errors="replace"))
        except OSError as error:
            report_failure(
                f"sessionの記録を読めません: {target.session_id}: {error}", next_action=UNREADABLE_RECORD_NEXT_ACTION
            )
            return 2
        if broken:
            report(f"解析できない行: {broken}: {target.path}", next_action=BROKEN_LINES_NEXT_ACTION)
        if output_format == "markdown":
            rendered = logs_markdown.render_session(
                target.engine,
                records,
                target.session_id,
                target.path,
                include_thinking=include_thinking,
                include_subagents=include_subagents,
                tool_details=tool_details,
            )
        else:
            rendered = _render_text(target, records, bulk=session_id is None, verbose=verbose)
        if destinations is None:
            sys.stdout.write(rendered)
            if index + 1 < len(targets):
                sys.stdout.write("\n")
        else:
            destination = destinations[index]
            try:
                with destination.open("x", encoding="utf-8") as stream:
                    stream.write(rendered)
            except OSError as error:
                report_failure(f"出力ファイルを書けません: {destination}: {error}", next_action=_OUTPUT_DIR_NEXT_ACTION)
                return 2
            print(f"出力: {destination}")
    return 0


def _bulk_targets(project_dir: pathlib.Path | None) -> list[RecordTarget]:
    """Claude Codeの親セッションとCodexの全記録を件数制限なしに列挙する。"""
    targets: list[RecordTarget] = []
    project = os.path.abspath(os.fspath(project_dir)) if project_dir is not None else None
    claude_projects = host_homes.claude_config_dir() / "projects"
    if claude_projects.is_dir():
        if project is None:
            project_roots = sorted(path for path in claude_projects.iterdir() if path.is_dir())
        else:
            encoded = project.replace("/", "-").replace(".", "-")
            project_roots = [claude_projects / encoded]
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
    targets.sort(key=lambda item: (_timestamp(item.started_at), item.session_id), reverse=True)
    return targets


def _target(engine: str, path: pathlib.Path, session_id: str) -> RecordTarget:
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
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
    """Codexの先頭`session_meta`だけをプロジェクト選択の根拠にする。"""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            first_line = next(stream, "")
    except OSError:
        return None
    records, _ = session_record_format.parse_records(first_line)
    if not records or records[0].get("type") != "session_meta":
        return None
    payload = records[0].get("payload")
    cwd = payload.get("cwd") if isinstance(payload, dict) else None
    return cwd if isinstance(cwd, str) else None


def _timestamp(value: str | None) -> datetime.datetime:
    if value is None:
        return datetime.datetime.min.replace(tzinfo=datetime.UTC)
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.datetime.min.replace(tzinfo=datetime.UTC)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)


def _destinations(output_dir: pathlib.Path, targets: list[RecordTarget]) -> list[pathlib.Path]:
    destinations: list[pathlib.Path] = []
    chosen: set[pathlib.Path] = set()
    for target in targets:
        started = _timestamp(target.started_at)
        stem = (
            started.astimezone().strftime("%Y%m%d_%H%M%S")
            if target.started_at and started.year > 1
            else _safe_stem(target.session_id)
        )
        primary = output_dir / f"{stem}.md"
        if primary.exists() or primary in chosen:
            primary = output_dir / f"{stem}_{_safe_stem(target.session_id)}.md"
        if primary.exists() or primary in chosen:
            raise FileExistsError(primary)
        chosen.add(primary)
        destinations.append(primary)
    return destinations


def _safe_stem(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z_-]", "-", value) or "session"


def _render_text(target: RecordTarget, records: list[dict[str, typing.Any]], *, bulk: bool, verbose: bool) -> str:
    items = [f"### {target.session_id}"] if bulk else []
    items.extend(text_items(target.engine, records, verbose=verbose))
    return "".join(f"{item}\n\n" for item in items)


def text_items(
    engine: str, records: typing.Iterable[dict[str, typing.Any]], *, verbose: bool, since: logs_since.Instant | None = None
) -> list[str]:
    """text表示の項目を1件1文字列で返す。項目の間には呼び出し側が空行を1行置く。

    `verbose`が偽の場合は会話の流れを要約し、振り返りの通常表示と同じ基準でツール呼び出し、成功したツール結果と思考を除き、
    本文を同じ上限で切り詰める。失敗したツール結果は会話の流れに作用するため残す。`verbose`は全イベントを全文で返す。
    """
    items: list[str] = []
    for event in session_record_format.record_events(engine, records):
        if since is not None and not logs_since.is_later(event.timestamp, since):
            continue
        detail = event.text or event.name or ""
        if not verbose:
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
