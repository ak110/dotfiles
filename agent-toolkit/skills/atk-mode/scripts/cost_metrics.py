"""期間内のルートセッション、採用AWI、実行レビューをローカル週ごとに手動集計する。"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import dataclasses
import datetime
import io
import itertools
import json
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import session_ci_first_runs as ci_first_runs
import yaml
from agent_toolkit._agents_server import record_paths, tool_call_metrics
from agent_toolkit._atk import config_settings, git_sync_diagnostics, output_file, review_table, session_record_format
from agent_toolkit._atk.wi import bundle_origins
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import layout as wi_layout
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._common import (
    background_priority,
    diagnostic_redaction,
    host_homes,
    model_pricing,
    private_notes,
    process_tree,
    record_metadata_index,
    review_batch_observation,
    session_cost,
    session_record_paths,
    state_paths,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.session_family import _scan_record_metadata
from agent_toolkit._git import command as git_command
from agent_toolkit._plan import locations
from agent_toolkit._review import review_table_format
from session_ci_failure_evidence import collect as collect_ci_failure
from session_ci_job_cache import JobCache
from session_evidence_catalog import _workflow_evidence
from session_evidence_extract import _CollectedRecord, _load_records, _parse_timestamp, _Record, _Runtime
from session_evidence_hook_notices import _hook_notice_events
from session_evidence_records import _collect_records
from session_evidence_stats import _add_tokens, _codex_normalized_tokens, _parse_cli_timestamp, _stats_summary_data
from session_mcp_tool_metrics import measure as measure_mcp_tool_calls
from session_quality_metrics import collect_quality_events, first_pass_metrics

_TOKEN_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
_JUDGMENT_LABEL = re.compile(r"(?:実装時|実装中)の(?:技術)?(?:判断|解釈)\s*[:：]")
# 担当が自分で足す行の指摘箇所の書き出し。
# 定義は`skills/exec-review/SKILL.md`「指摘管理表」にある。
# 通常の指摘の本文がこの語を引用しても外さないよう、指摘箇所の列だけで判定する。
_SELF_RECORD_LABEL = re.compile(r"担当の記録\s*[:：]")
_JUDGMENT_RECORD = re.compile(r"(?:実装時|実装中)の(?:技術)?(?:判断|解釈)の(?:記録|引き継ぎ)")


@dataclasses.dataclass
class _Session:
    item: _CollectedRecord
    start: datetime.datetime | None
    end: datetime.datetime | None = None
    mtime: float | None = None


@dataclasses.dataclass(frozen=True)
class _CiPeriod:
    weeks: dict[str, dict[str, Any]]
    since: datetime.datetime
    until: datetime.datetime


def _week(moment: datetime.datetime) -> str:
    day = moment.astimezone().date()
    return (day - datetime.timedelta(days=day.weekday())).isoformat()


def _empty_tokens() -> dict[str, int]:
    return dict.fromkeys(_TOKEN_KEYS, 0)


def _new_week(day: str) -> dict[str, Any]:
    return {
        "kind": "cost-metrics-week",
        "week": day,
        "adopted_awi_count": 0,
        "hook_notices": [],
        "first_pass": [],
        "tokens": {
            scope: {"total": _empty_tokens(), "by_runtime": {runtime: _empty_tokens() for runtime in ("claude", "codex")}}
            for scope in ("all", "process-wi")
        },
        "root_session_count": {"all": 0, "process-wi": 0},
        "review": {
            "table_count": 0,
            "rounds": dict.fromkeys(("0", "1", "2", "3", "4", "5", "6+"), 0),
            "levels": dict.fromkeys((*review_table_format.LEVEL_VALUES, "未記録"), 0),
            "finding_count": 0,
            "without_modification_count": 0,
            "excluded_judgment_count": 0,
            "excluded_judgments": [],
        },
    }


def _git(repo: Path, *args: str) -> str:
    # 全履歴の照会は約10秒かかり、混んだホストでは照会の既定の上限（30秒）を超える。  pyfltr: allow-comment
    result = git_command.run(args, cwd=repo, capture_output=True, text=True, check=True, timeout=300)
    return result.stdout


def _failure_text(error: Exception) -> str:
    if isinstance(error, subprocess.TimeoutExpired) and git_command.timeout_cwd(error) is not None:
        return git_sync_diagnostics.git_timeout_reason(error)
    if isinstance(error, subprocess.CalledProcessError) and error.stderr:
        detail = error.stderr.decode("utf-8", errors="replace") if isinstance(error.stderr, bytes) else error.stderr
        return f"{error} {diagnostic_redaction.diagnostic_excerpt(detail.strip(), tail_chars=600)}"
    return str(error)


def _history(repo: Path) -> list[tuple[str, str, datetime.datetime]]:
    history: list[tuple[str, str, datetime.datetime]] = []
    commit = ""
    timestamp: datetime.datetime | None = None
    for line in _git(
        repo,
        "-c",
        "core.quotePath=false",
        "log",
        "--no-renames",
        "--reverse",
        "--first-parent",
        "--diff-merges=first-parent",
        "--format=COMMIT %H %cI",
        "--name-only",
        "--diff-filter=AM",
    ).splitlines():
        if line.startswith("COMMIT "):
            _, commit, time_text = line.split()
            timestamp = _parse_cli_timestamp(time_text)
        elif line and timestamp is not None:
            history.append((line, commit, timestamp))
    return history


def _wi_texts(
    repo: Path, history: list[tuple[str, str, datetime.datetime]], since: datetime.datetime
) -> Iterator[tuple[str, str, datetime.datetime, str]]:
    """期間の開始後に変更があったWIの版を、期間前の版も含めて履歴の順に返す。

    期間の開始後に変更がないWIは採用数に影響しない。
    終了後の変更は、束ねた代表を数えない判定に使う。
    WIの版は増え続けるため、版ごとにgitを起動せずまとめて読む。  pyfltr: allow-comment
    """
    # WI共通の列挙契約と同じ年月配置・旧状態配置だけを解析する。
    entries = [
        (path, commit, timestamp)
        for path, commit, timestamp in history
        if path.endswith(".md")
        and (
            len((location := Path(path)).parts) == 2
            and location.parts[0] in WI_STATES
            or len(location.parts) == 3
            and location.match("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
        )
    ]
    changed = {Path(path).name for path, _, timestamp in entries if since <= timestamp}
    selected = (entry for entry in entries if Path(entry[0]).name in changed)
    for batch in itertools.batched(selected, 256, strict=False):
        queries = "".join(f"{commit}:{path}\n" for path, commit, _ in batch).encode()
        result = git_command.run(["cat-file", "--batch"], cwd=repo, capture_output=True, input=queries, check=True)
        stream = io.BytesIO(result.stdout)
        for path, commit, timestamp in batch:
            header = stream.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise ValueError(f"WI履歴の本文を取得できない: {path} (commit={commit})")
            text = stream.read(int(header[2])).decode("utf-8")
            stream.read(1)
            yield path, commit, timestamp, text.replace("\r\n", "\n")


@dataclasses.dataclass(frozen=True)
class SavedReviewTable:
    path: Path
    timestamp: datetime.datetime
    rows: list[tuple[int, list[str]]]
    judgment_rows: list[tuple[int, list[str]]]
    raw_rows: list[list[str]]


@dataclasses.dataclass(frozen=True)
class SavedReviewTables:
    tables: list[SavedReviewTable]
    all_paths: list[Path]
    unreadable: int
    without_history: int

    def unique_names(self) -> set[str]:
        counts = collections.Counter(path.name for path in self.all_paths)
        return {name for name, count in counts.items() if count == 1}


def saved_review_tables(
    repo: Path, history: list[tuple[str, str, datetime.datetime]], since: datetime.datetime, until: datetime.datetime
) -> SavedReviewTables:
    first_additions: dict[str, datetime.datetime] = {}
    for path, _commit, timestamp in history:
        first_additions.setdefault(path, timestamp)
    paths = sorted(
        path
        for directory in locations.PLAN_DIRECTORIES
        for path in locations.saved_plans_root(repo, directory).rglob("*.exec-review.tsv")
    )
    tables: list[SavedReviewTable] = []
    unreadable = 0
    without_history = 0
    for path in paths:
        timestamp = first_additions.get(path.relative_to(repo).as_posix())
        if timestamp is None:
            without_history += 1
            continue
        if not since <= timestamp <= until:
            continue
        try:
            rows: list[tuple[int, list[str]]] = []
            judgment_rows: list[tuple[int, list[str]]] = []
            raw_rows = review_table.read_rows(path)
            for number, row in enumerate(raw_rows, 1):
                if row[1] != "exec-review":
                    continue
                int(row[0])

                is_judgment = (
                    bool(_SELF_RECORD_LABEL.match(row[2].strip()))
                    or any(_JUDGMENT_LABEL.match(row[column].strip()) for column in (2, 3, 6))
                    or bool(_JUDGMENT_RECORD.search(row[6]))
                )
                (judgment_rows if is_judgment else rows).append((number, row))
        except OSError, UnicodeError, ValueError:
            unreadable += 1
            continue
        tables.append(SavedReviewTable(path, timestamp, rows, judgment_rows, raw_rows))
    return SavedReviewTables(tables, paths, unreadable, without_history)


def _queue_metrics(
    repo: Path, weeks: dict[str, dict[str, Any]], since: datetime.datetime, until: datetime.datetime
) -> dict[str, Any]:
    """採用AWI数とレビュー表の集計を週へ入れる。

    `adopted_awi_count`は、private-notesのGit履歴で期間内に採用状態へ変わったAWIを、同名ファイルを週内で1件として数える。
    初出から採用済みのAWIも数え、配置移行・本文編集と、複数のAWIを束ねた代表と、公開後の確認は数えない。  pyfltr: allow-comment
    """
    history = _history(repo)
    adopted: dict[str, dict[str, dict[str, Any]]] = collections.defaultdict(dict)
    states: dict[str, str] = {}
    headers: dict[str, dict[str, Any]] = {}
    for path, commit, timestamp, text in _wi_texts(repo, history, since):
        location = Path(path)
        if text.startswith("---\n") and "\n---" in text[4:]:
            frontmatter = text[4:].split("\n---", 1)[0]
            try:
                metadata = yaml.safe_load(frontmatter)
            except yaml.YAMLError as error:
                raise ValueError(f"WI履歴のfrontmatterが不正: {path} (commit={commit}): {error}") from error
            if isinstance(metadata, dict) and metadata.get("type") == "awi":
                try:
                    state = wi_layout.entry_state_from_metadata(location, metadata)
                except ActionableError as error:
                    raise ValueError(f"AWI履歴の状態が不正: {path} (commit={commit}): {error}") from error
                name = location.name
                if state == "adopted" and states.get(name) != "adopted" and since <= timestamp <= until:
                    adopted[_week(timestamp)][name] = metadata
                states[name] = state
                headers[name] = metadata
    for week, metadata_by_name in adopted.items():
        origins = bundle_origins.read(repo, metadata_by_name)
        origins |= {name: headers[name] for name, state in states.items() if state == "adopted"}
        weeks[week]["adopted_awi_count"] = len(wi_frontmatter.counted_adoptions(metadata_by_name, origins))

    saved = saved_review_tables(repo, history, since, until)
    unique_saved_names = saved.unique_names()
    by_name = {table.path.name: table for table in saved.tables if table.path.name in unique_saved_names}
    for week in weeks.values():
        for quality in week["first_pass"]:
            if quality["stage"] != "review":
                continue
            for unit in quality["units"]:
                names = unit.get("review_tables", [])
                if names and all(name in by_name for name in names):
                    findings = [row for name in names for _, row in by_name[name].rows]
                    unit["finding_count"] = len(findings)
                    unit["accepted_finding_count"] = sum(
                        review_table_format.response_state(row) == "adopted" for row in findings
                    )
    for table in saved.tables:
        rows = table.rows
        rounds = max((int(row[0]) for _, row in rows), default=0)
        review = weeks[_week(table.timestamp)]["review"]
        review["table_count"] += 1
        review["rounds"][str(rounds) if rounds < 6 else "6+"] += 1
        review["finding_count"] += len(rows)
        review["excluded_judgment_count"] += len(table.judgment_rows)
        review["excluded_judgments"].extend({"table": str(table.path), "row": number} for number, _ in table.judgment_rows)
        for _, row in rows:
            level = row[4] or "未記録"
            review["levels"][level] = review["levels"].get(level, 0) + 1
            review["without_modification_count"] += review_table_format.response_state(row) == "rejected"
    saved_names = {(path.relative_to(repo).parts[0], path.name) for path in saved.all_paths}
    unsaved = sum(
        (directory, path.name) not in saved_names
        for directory in locations.PLAN_DIRECTORIES
        for path in locations.working_lists_root(None, directory).glob("*.exec-review.tsv")
    )
    return {
        "unreadable_table_count": saved.unreadable,
        "tables_without_history_count": saved.without_history,
        "unsaved_table_count": unsaved,
    }


def _scan_sessions(
    roots: dict[str, Path],
    since: datetime.datetime,
    codex_archive: Path | None = None,
    *,
    extra_coverage: tuple[datetime.datetime, dict[str, Any]] | None = None,
    reuse_metadata: bool = False,
    progress: bool = False,
) -> tuple[list[_Session], dict[str, tuple[Path, _Runtime]], dict[str, Any]]:
    sessions: list[_Session] = []
    paths: dict[str, list[tuple[Path, _Runtime]]] = collections.defaultdict(list)
    referenced: set[str] = set()
    coverage: dict[str, Any] = {}
    periods = ((since, coverage),) if extra_coverage is None else ((since, coverage), extra_coverage)
    for _, counters in periods:
        counters.update(
            by_runtime={runtime: {"oldest_record_at": None, "unreadable_record_count": 0} for runtime in roots},
            unknown_start_count=0,
        )
    for runtime, root in roots.items():
        if progress:
            _ci_progress(f"セッション記録の索引を確認中: {runtime}")
        oldest: dict[datetime.datetime, datetime.datetime] = {}
        records = list(root.rglob("*.jsonl"))
        archives: list[Path] = []
        if runtime == "codex":
            records = [path for path in records if path.name.startswith("rollout-")]
            if codex_archive is not None:
                archives = [path for path in codex_archive.glob("rollout-*.jsonl") if path.name.startswith("rollout-")]
        elif runtime == "agy":
            records = [
                path
                for path in records
                if path.name == "transcript_full.jsonl"
                or path.name == "transcript.jsonl"
                and not path.with_name("transcript_full.jsonl").is_file()
            ]
        summaries: dict[Path, record_metadata_index.RecordSummary] = {}
        if reuse_metadata:
            if records:
                summaries.update(record_metadata_index.summaries(root, runtime, records))
            if archives and codex_archive is not None:
                summaries.update(record_metadata_index.summaries(codex_archive, runtime, archives))
        for path in sorted([*records, *archives]):
            included = [counters for _, counters in periods]
            try:
                mtime = path.stat().st_mtime
                included = [counters for start, counters in periods if mtime >= start.timestamp()]
                meta = summaries[path] if reuse_metadata else _scan_record_metadata(path)
                if mtime < since.timestamp():
                    identity = (
                        session_record_format.codex_session_id(path)
                        if runtime == "codex"
                        else session_record_format.agy_session_id(path)
                        if runtime == "agy"
                        else path.stem
                    )
                    paths[identity].append((path, "codex" if runtime == "codex" else "agy" if runtime == "agy" else "claude"))

                    if meta.failure is None:
                        referenced.update(meta.child_ids)
                    continue
            except OSError:
                for counters in included:
                    counters["by_runtime"][runtime]["unreadable_record_count"] += 1
                continue
            if meta.failure is not None or meta.runtime is None:
                for counters in included:
                    counters["by_runtime"][runtime]["unreadable_record_count"] += 1
                continue
            item = _CollectedRecord(meta.record_id, path, [], meta.runtime, None, None, None, "main", ("main",))
            start = meta.start
            if start is not None:
                for boundary, _ in periods:
                    if mtime >= boundary.timestamp():
                        oldest[boundary] = min(oldest.get(boundary, start), start)
            else:
                for counters in included:
                    counters["unknown_start_count"] += 1
            session_id = item.record_id.partition(":")[2]
            paths[session_id].append((path, meta.runtime))
            referenced.update(meta.child_ids)
            if meta.is_subagent:
                referenced.add(session_id)

            sessions.append(_Session(item, start, meta.end, mtime))
        for boundary, counters in periods:
            earliest = oldest.get(boundary)
            counters["by_runtime"][runtime]["oldest_record_at"] = earliest.astimezone().isoformat() if earliest else None
    candidates = {identity: items[0] for identity, items in paths.items() if len(items) == 1}
    return [session for session in sessions if session.item.record_id.partition(":")[2] not in referenced], candidates, coverage


def _session_metrics(
    roots: dict[str, Path],
    weeks: dict[str, dict[str, Any]],
    since: datetime.datetime,
    until: datetime.datetime,
    codex_archive: Path | None = None,
    *,
    ci_only: bool = False,
    ci_sources: dict[tuple[str, int], dict[str, Any]] | None = None,
    previous_ci: _CiPeriod | None = None,
    previous_coverage: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    periods = (_CiPeriod(weeks, since, until),) if previous_ci is None else (previous_ci, _CiPeriod(weeks, since, until))
    current_coverage: dict[str, Any] = {}
    sessions, candidates, scanned = _scan_sessions(
        roots,
        periods[0].since,
        codex_archive,
        extra_coverage=(since, current_coverage) if previous_ci is not None else None,
        reuse_metadata=True,
        progress=ci_only,
    )
    coverage = scanned if previous_ci is None else current_coverage
    coverages = {since: coverage}
    if previous_ci is not None and previous_coverage is not None:
        previous_coverage.update(scanned)
        coverages[previous_ci.since] = previous_coverage
    cli_resolved: dict[str, _Runtime] = {}
    cli_unreadable: dict[datetime.datetime, dict[_Runtime, set[str]]] = collections.defaultdict(
        lambda: collections.defaultdict(set)
    )

    def resolve(session_id: str) -> tuple[Path, _Runtime] | None:
        if session_id in candidates:
            return candidates[session_id]
        found = record_paths.find_session_record(session_id)
        if found is not None and found.engine in {"agy", "opencode"} and len(found.paths) == 1:
            runtime: _Runtime = "opencode" if found.engine == "opencode" else "agy"
            cli_resolved[session_id] = runtime
            return found.paths[0], runtime
        return None

    seen: set[Path] = set()
    unresolved: dict[datetime.datetime, set[tuple[str, int, str]]] = collections.defaultdict(set)
    unreadable: dict[datetime.datetime, set[Path]] = collections.defaultdict(set)
    session_rows: list[dict[str, Any]] = []
    session_progress = time.monotonic() + 20
    if ci_only:
        _ci_progress(f"候補セッション {len(sessions)} 件のCI実行を照合中")
    for index, session in enumerate(sorted(sessions, key=lambda value: (value.start or until, str(value.item.path))), 1):
        if ci_only and time.monotonic() >= session_progress:
            _ci_progress(f"候補セッションのCI実行を照合中 ({index}/{len(sessions)} 件)")
            session_progress = time.monotonic() + 20
        if session.start is None:
            continue
        eligible = [
            period
            for period in periods
            if session.start <= period.until
            and (session.mtime is None or session.mtime >= period.since.timestamp())
            and (session.start >= period.since or (session.end is not None and session.end >= period.since))
        ]
        if not eligible:
            continue
        observations_only = session.start < since
        records = _load_records(str(session.item.path))
        if records is None:
            for period in eligible:
                unreadable[period.since].add(session.item.path)
            continue
        family, missing = _collect_records(str(session.item.path), records, session_resolver=resolve)
        for period in eligible:
            unresolved[period.since].update((item.record_id, item.line, item.kind) for item in missing)
            for item in missing:
                if item.record_id in cli_resolved:
                    cli_unreadable[period.since][cli_resolved[item.record_id]].add(item.record_id)
        item = family[0]
        workflow, _ = _workflow_evidence(item)
        events = collect_quality_events(family, workflow)
        if ci_sources is not None:
            for event in events:
                if event["stage"] == "ci" and (key := ci_first_runs.run_key(event["identity"])) is not None:
                    ci_sources.setdefault(
                        key,
                        {"source": event["source"], "review_tables": event.get("review_tables", []), "workflow": workflow},
                    )
        if not ci_only:
            stages = [event for event in events if event["stage"] != "ci"]
            for period in eligible:
                if session.start < period.since:
                    continue
                for quality in first_pass_metrics(stages, period.since, period.until):
                    period.weeks[quality["week"]]["first_pass"].append(quality)
        if ci_only or observations_only:
            del records, family, item
            continue
        week = weeks[_week(session.start)]
        family_cost = session_cost.estimate_family(
            [
                session_cost.CostRecord(
                    item.record_id,
                    item.runtime or "unknown",
                    [record.entry for record in item.records],
                    item.role,
                    item.source_record,
                )
                for item in family
            ],
            incomplete=bool(missing),
        )
        amounts = dict(family_cost)
        amounts.pop("pricing")
        cwd = _session_cwd(records)
        session_rows.append(
            {
                "kind": "cost-metrics-session",
                "engine": session.item.runtime,
                "session_id": session.item.record_id.partition(":")[2],
                "started_at": session.start.astimezone().isoformat(),
                "cwd": cwd,
                **amounts,
            }
        )
        scopes = ("all", "process-wi") if workflow == "process-wi" else ("all",)
        for scope in scopes:
            week["root_session_count"][scope] += 1
        for item in family:
            physical = item.path.resolve()
            if physical in seen or item.runtime is None:
                continue
            seen.add(physical)
            if item.runtime in {"claude", "codex"}:
                for notice in _hook_notice_events(item.records):
                    if notice["kind"] == "hook-notice":
                        week["hook_notices"].append({**notice, "runtime": item.runtime})
            summary = _stats_summary_data(item.records, item.runtime)
            raw = summary.get("tokens", {})
            if item.runtime not in roots:
                runtime_info = coverage["by_runtime"].setdefault(
                    item.runtime, {"oldest_record_at": None, "unreadable_record_count": 0}
                )
                start_text = summary.get("start")
                if start_text and (
                    runtime_info["oldest_record_at"] is None
                    or _parse_timestamp(start_text) < _parse_timestamp(runtime_info["oldest_record_at"])
                ):
                    runtime_info["oldest_record_at"] = _parse_timestamp(start_text).astimezone().isoformat()
            tokens = _codex_normalized_tokens(raw) if item.runtime == "codex" else raw
            for scope in scopes:
                target = week["tokens"][scope]
                _add_tokens(target["total"], tokens)
                _add_tokens(target["by_runtime"].setdefault(item.runtime, _empty_tokens()), tokens)
        del records, family, item
    for boundary, counters in coverages.items():
        counters["unresolved_delegate_count"] = len(unresolved[boundary])
        counters["records_lost_during_collection_count"] = len(unreadable[boundary])
        for runtime, unreadable_ids in cli_unreadable[boundary].items():
            counters["by_runtime"].setdefault(runtime, {"oldest_record_at": None})["unreadable_record_count"] = len(
                unreadable_ids
            )
    if not ci_only:
        coverage["pricing"] = model_pricing.pricing_metadata()
    return coverage, session_rows


def _session_cwd(records: list[_Record]) -> str | None:
    for record in records:
        entry = record.entry
        if isinstance(entry.get("cwd"), str):
            return entry["cwd"]
        payload = entry.get("payload")
        if entry.get("type") == "session_meta" and isinstance(payload, dict) and isinstance(payload.get("cwd"), str):
            return payload["cwd"]
    return None


def _ci_progress(text: str) -> None:
    output_file.write_progress(f"cost-metrics: {text}")


def _add_ci_first_runs(
    periods: list[_CiPeriod], sources: dict[tuple[str, int], dict[str, Any]], *, progress: bool = False
) -> dict[str, Any]:
    repositories = ci_first_runs.github_repositories(config_settings.repository_settings(check_paths=False, read_only=True))
    since = min(period.since for period in periods)
    until = max(period.until for period in periods)
    issues: list[dict[str, str]] = []
    units: list[dict[str, Any]] = []
    for index, repo in enumerate(repositories, 1):
        if progress:
            _ci_progress(f"実行一覧・初回試行を取得中 ({index}/{len(repositories)}): {repo}")
        try:
            found, problems = ci_first_runs.first_runs(repo, since, until)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            issues.append({"repository": repo, "missing": f"実行一覧を取得できない: {_failure_text(error)}"})
            continue
        units.extend(found)
        issues.extend({"repository": repo, "missing": problem} for problem in problems)
    for period in periods:
        for group in ci_first_runs.first_pass_groups(units, period.since, period.until, sources, _week):
            period.weeks[group["week"]]["first_pass"].append(group)
    return {"repositories": repositories, "lookback_days": ci_first_runs.LOOKBACK.days, "issues": issues}


def _add_ci_failure_evidence(
    weeks: dict[str, dict[str, Any]], cache: dict[str, dict[str, Any]] | None = None, *, progress: bool = False
) -> None:
    if cache is None:
        cache = {}
    units = [unit for unit in _ci_units(weeks) if unit["first_outcome"] == "failure" and unit.get("run_url")]
    pending: dict[str, JobCache | None] = {}
    for unit in units:
        url = unit["run_url"]
        if url in cache:
            continue
        attempts = unit.get("attempts")
        completed = unit.get("latest_outcome") in ("success", "failure", "cancelled", "not-performed")
        if completed and isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 0:
            pending[url] = JobCache(attempts)
        else:
            pending[url] = None
    if progress and pending:
        _collect_ci_evidence(pending, cache)
    else:
        for url in pending:
            cache[url] = _ci_evidence(url, pending[url])
    for unit in units:
        unit["ci_failure_evidence"] = cache[unit["run_url"]]


def _ci_evidence(url: str, job_cache: JobCache | None) -> dict[str, Any]:
    if job_cache is None:
        return collect_ci_failure(url)
    return collect_ci_failure(url, job_cache=job_cache)


def _collect_ci_evidence(pending: dict[str, JobCache | None], cache: dict[str, dict[str, Any]]) -> None:
    cancelled = threading.Event()

    def collect(url: str) -> dict[str, Any]:
        with process_tree.cancel_scope(cancelled):
            return _ci_evidence(url, pending[url])

    _ci_progress(f"初回失敗の証拠を取得中 (0/{len(pending)} 件)")
    next_report = time.monotonic() + 20
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    try:
        futures = {executor.submit(collect, url): url for url in pending}
        for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
            cache[futures[future]] = future.result()
            if done == len(pending) or time.monotonic() >= next_report:
                hits = sum(1 for url, record in pending.items() if url in cache and record and record.hit)
                _ci_progress(f"初回失敗の証拠の取得処理 ({done}/{len(pending)} 件、保存から {hits} 件、取得 {done - hits} 件)")
                next_report = time.monotonic() + 20
    finally:
        cancelled.set()
        executor.shutdown(cancel_futures=True)


def _ci_units(weeks: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        unit for week in weeks.values() for group in week["first_pass"] if group["stage"] == "ci" for unit in group["units"]
    ]


def _print_ci_summary(period: _CiPeriod, coverage: dict[str, Any], period_name: str) -> None:
    units = _ci_units(period.weeks)
    failures = [
        {key: unit[key] for key in ("work", "run_url", "latest_outcome")}
        for unit in units
        if unit["first_outcome"] == "failure"
    ]
    missing = collections.Counter(unit["rerun_comparison_missing"] for unit in units if "rerun_comparison_missing" in unit)
    issues = coverage["ci_runs"]["issues"]
    row = {
        "kind": "cost-metrics-ci-period",
        "period": period_name,
        "since": period.since.astimezone().isoformat(),
        "until": period.until.astimezone().isoformat(),
        "listed_unit_count": len(units),
        "first_failure_count": len(failures) if failures or not issues else None,
        "first_failures": failures,
        "rerun_comparison_missing_count": sum(missing.values()) if missing or not issues else None,
        "rerun_comparison_missing": dict(missing),
        "session_coverage": {key: value for key, value in coverage.items() if key != "ci_runs"},
    }
    print(json.dumps(row, ensure_ascii=False))


def _fill_weeks(weeks: dict[str, dict[str, Any]], since: datetime.datetime, until: datetime.datetime) -> None:
    day = datetime.date.fromisoformat(_week(since))
    while day.isoformat() <= _week(until):
        weeks[day.isoformat()] = _new_week(day.isoformat())
        day += datetime.timedelta(days=7)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--since", metavar="DATE", help="開始日時（efficiencyは7日前、他は必須）。日付・ISO 8601、時差なしはローカル時刻。"
    )
    parser.add_argument("--until", metavar="DATE", help="終了日時。省略時は実行時刻。日付はローカル0時。")
    parser.add_argument(
        "--previous-since",
        metavar="DATE",
        help="前期間の開始日時。--only ci専用。前期間の終了は--sinceの1マイクロ秒前。",
    )
    parser.add_argument(
        "--batch-observation", action="store_true", help="振り返りbatchの起動区間ごとの工程観測だけを集計する。"
    )
    parser.add_argument(
        "--ci-failure-evidence",
        action="store_true",
        help="初回CI失敗の分類材料をGitHub Actionsから取得する。通常の集計は記録だけを読む。",
    )
    parser.add_argument(
        "--only",
        choices=("mcp", "ci", "efficiency"),
        help=(
            "MCPの計測、初回CIと失敗の証拠、効率の点検（efficiency）から選ぶ。"
            "efficiencyは直近7日の予算・利用枠による起動待ち秒数と採用の種類、現在の見送りを示す。"
            "採用単価はatk run-script wi-stage-costs -- periodで調べる。"
            "MCPの行は週・ツール・版ごとに、結果別件数、入力不正の種類別件数（input_errors: unknown_tool・"
            "missing_required・type_mismatch・other。otherは他の種類に分類されない入力不正で、ツール固有の入力検査の拒否はその一例）、"
            "宣言外の引数を捨てた呼び出し数（calls_with_ignored_fields）、所要の中央値とp95を示す。"
            "期間の先頭まで記録が残っていない時は、cost-metrics-coverageのperiod_start_not_retainedが真になる。"
        ),
    )
    parser.add_argument(
        "--claude-projects-dir", type=Path, metavar="DIR", help="Claude記録ディレクトリのパス。省略時は~/.claude/projects。"
    )
    parser.add_argument(
        "--codex-sessions-dir", type=Path, metavar="DIR", help="Codex記録の所在。省略時はCodexの通常記録とアーカイブ。"
    )
    parser.add_argument(
        "--agy-brain-dir",
        type=Path,
        metavar="DIR",
        help="Antigravity対話記録のbrainディレクトリ。省略時は~/.gemini/antigravity-cli/brain。",
    )
    parser.add_argument(
        "--private-notes",
        type=Path,
        metavar="DIR",
        help="private-notesのGit作業ツリーのパス。省略時はatk config get private_notesと同じ解決。",
    )
    args = parser.parse_args(argv)
    if not args.since and args.only != "efficiency":
        parser.error("--since が必要です")
    if args.previous_since is not None and args.only != "ci":
        parser.error("--previous-sinceを使うには --only ci を指定してください")
    if args.only and (args.batch_observation or args.ci_failure_evidence):
        parser.error("--only は --batch-observation や --ci-failure-evidence と併用できません。")
    try:
        until = _parse_cli_timestamp(args.until) if args.until else datetime.datetime.now().astimezone()
        since = _parse_cli_timestamp(args.since) if args.since else until - datetime.timedelta(days=7)
        if since > until:
            raise ValueError("開始が終了より後である")
        previous_ci = None
        if args.previous_since is not None:
            previous_since = _parse_cli_timestamp(args.previous_since)
            if previous_since >= since:
                raise ValueError("前期間の開始は当期間の開始より前にする")
            previous_ci = _CiPeriod({}, previous_since, since - datetime.timedelta(microseconds=1))
            _fill_weeks(previous_ci.weeks, previous_ci.since, previous_ci.until)
        if args.batch_observation:
            summary = review_batch_observation.summarize(state_paths.state_dir() / "run-skill", since, until)
            print(json.dumps({"kind": "batch-observation", **summary}, ensure_ascii=False))
            return 0
        if args.only == "efficiency":
            import efficiency_metrics

            notes = (args.private_notes or private_notes.default_private_notes()).expanduser().resolve()
            current_state_dir = state_paths.state_dir()
            state = current_state_dir / "process-loop" / "supervisor" / "state.json"
            print(
                json.dumps(
                    efficiency_metrics.metrics(notes, state, since, until, state_dir=current_state_dir),
                    ensure_ascii=False,
                )
            )
            return 0
        if args.only == "mcp":
            mcp_rows, mcp_coverage = measure_mcp_tool_calls(
                state_paths.state_dir() / tool_call_metrics.FILE_NAME, since, until, _week, summarize_period=True
            )
            for row in mcp_rows:
                print(json.dumps(row, ensure_ascii=False))
            print(
                json.dumps(
                    {
                        "kind": "cost-metrics-coverage",
                        "since": since.astimezone().isoformat(),
                        "until": until.astimezone().isoformat(),
                        "scan_roots": {},
                        "mcp_tool_calls": mcp_coverage,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        weeks: dict[str, dict[str, Any]] = {}
        _fill_weeks(weeks, since, until)
        codex_sessions, codex_archive = session_record_paths.codex_record_roots(host_homes.codex_home())
        roots = {
            "claude": args.claude_projects_dir or Path.home() / ".claude" / "projects",
            "codex": args.codex_sessions_dir or codex_sessions,
            "agy": args.agy_brain_dir or Path.home() / ".gemini" / "antigravity-cli" / "brain",
        }
        if args.agy_brain_dir is None and not roots["agy"].is_dir():
            roots.pop("agy")
        roots = {key: value.expanduser().resolve() for key, value in roots.items()}
        archive_root = codex_archive.resolve() if args.codex_sessions_dir is None else None
        scan_roots = {key: str(value) for key, value in roots.items()}
        if archive_root is not None:
            scan_roots["codex_archive"] = str(archive_root)
        ci_only = args.only == "ci"
        ci_sources: dict[tuple[str, int], dict[str, Any]] | None = {} if ci_only or args.ci_failure_evidence else None
        previous_coverage: dict[str, Any] = {}
        if ci_only:
            _ci_progress("セッション記録とCI実行の対応を収集中")
        coverage, session_rows = _session_metrics(
            roots,
            weeks,
            since,
            until,
            codex_archive=archive_root,
            ci_only=ci_only,
            ci_sources=ci_sources,
            previous_ci=previous_ci,
            previous_coverage=previous_coverage,
        )
        if ci_sources is not None:
            periods = [_CiPeriod(weeks, since, until)] if previous_ci is None else [previous_ci, _CiPeriod(weeks, since, until)]
            coverage["ci_runs"] = previous_coverage["ci_runs"] = _add_ci_first_runs(periods, ci_sources, progress=ci_only)
        mcp_rows = []
        if not ci_only:
            notes = (args.private_notes or private_notes.default_private_notes()).expanduser().resolve()
            coverage.update(_queue_metrics(notes, weeks, since, until))
            mcp_rows, coverage["mcp_tool_calls"] = measure_mcp_tool_calls(
                state_paths.state_dir() / tool_call_metrics.FILE_NAME, since, until, _week
            )
    except (ValueError, OSError, yaml.YAMLError, subprocess.SubprocessError) as error:
        print(
            json.dumps(
                {
                    "kind": "error",
                    "text": _failure_text(error),
                    "next_action": "次の操作: ホストの負荷が下がってから再実行する"
                    if isinstance(error, subprocess.TimeoutExpired)
                    else "次の操作: 日時と記録・private-notesの所在、Git履歴の読取権限を確認して再実行する",
                },
                ensure_ascii=False,
            )
        )
        return 2
    if previous_ci is not None:
        evidence_cache: dict[str, dict[str, Any]] = {}
        ci_issues = coverage["ci_runs"]["issues"]
        print(
            json.dumps(
                {
                    "kind": "cost-metrics-ci-comparison-coverage",
                    "issues": ci_issues,
                    "affected_repository_count": len({issue["repository"] for issue in ci_issues}),
                },
                ensure_ascii=False,
            )
        )
        for period_name, period, counters in (
            ("previous", previous_ci, previous_coverage),
            ("current", _CiPeriod(weeks, since, until), coverage),
        ):
            _add_ci_failure_evidence(period.weeks, evidence_cache, progress=True)
            _print_ci_summary(period, counters, period_name)
            for week in period.weeks.values():
                row = {key: week[key] for key in ("kind", "week", "first_pass")}
                print(json.dumps({**row, "period": period_name}, ensure_ascii=False))
            print(
                json.dumps(
                    {
                        "kind": "cost-metrics-coverage",
                        "period": period_name,
                        "since": period.since.astimezone().isoformat(),
                        "until": period.until.astimezone().isoformat(),
                        "scan_roots": scan_roots,
                        **counters,
                    },
                    ensure_ascii=False,
                )
            )
        return 0
    if ci_only or args.ci_failure_evidence:
        _add_ci_failure_evidence(weeks, progress=ci_only)
    if ci_only:
        _print_ci_summary(_CiPeriod(weeks, since, until), coverage, "current")
    for week in weeks.values():
        if ci_only:
            print(json.dumps({key: week[key] for key in ("kind", "week", "first_pass")}, ensure_ascii=False))
            continue
        notices = week.pop("hook_notices")
        notice_counts: collections.Counter[tuple[Any, ...]] = collections.Counter()
        for notice in notices:
            notice_counts[tuple(notice[key] for key in ("runtime", "hook", "hook_name", "tag", "kind_text"))] += notice["count"]
        for key, notice_count in sorted(notice_counts.items(), key=lambda item: str(item[0])):
            print(
                json.dumps(
                    {
                        "kind": "cost-metrics-hook-notice",
                        "week": week["week"],
                        **dict(zip(("runtime", "hook", "hook_name", "tag", "kind_text"), key, strict=True)),
                        "count": notice_count,
                    },
                    ensure_ascii=False,
                )
            )
        count = week["adopted_awi_count"]
        week["tokens_per_awi"] = {
            scope: {key: value / count for key, value in week["tokens"][scope]["total"].items()} if count else None
            for scope in ("all", "process-wi")
        }
        review = week["review"]
        review["five_or_more_ratio"] = (
            (review["rounds"]["5"] + review["rounds"]["6+"]) / review["table_count"] if review["table_count"] else None
        )
        review["without_modification_ratio"] = (
            review["without_modification_count"] / review["finding_count"] if review["finding_count"] else None
        )
        start = _parse_cli_timestamp(week["week"])
        week["missing_token_records"] = {
            runtime: info["oldest_record_at"] is None or start < _parse_cli_timestamp(info["oldest_record_at"])
            for runtime, info in coverage["by_runtime"].items()
        }
        print(json.dumps(week, ensure_ascii=False))
    for row in (*session_rows, *mcp_rows):
        print(json.dumps(row, ensure_ascii=False))
    print(
        json.dumps(
            {
                "kind": "cost-metrics-coverage",
                "since": since.astimezone().isoformat(),
                "until": until.astimezone().isoformat(),
                "scan_roots": scan_roots,
                **coverage,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    background_priority.lower_for_direct_run(__file__)
    sys.exit(main())
