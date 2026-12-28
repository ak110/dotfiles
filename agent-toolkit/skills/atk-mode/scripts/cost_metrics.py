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
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import session_ci_first_runs as ci_first_runs
import yaml
from agent_toolkit._agents_server import tool_call_metrics
from agent_toolkit._atk import config_settings, git_sync_diagnostics, output_file, review_table, session_record_format
from agent_toolkit._atk.wi import bundle_origins
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import layout as wi_layout
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._common import (
    background_priority,
    diagnostic_redaction,
    file_times,
    host_homes,
    launch_tree,
    model_pricing,
    private_notes,
    process_tree,
    record_metadata_index,
    record_metadata_scan,
    review_batch_observation,
    session_cost,
    session_record_paths,
    state_paths,
)
from agent_toolkit._common.next_action import ActionableError, for_error, next_action_line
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
_SELF_RECORD_LABEL = re.compile(r"担当の記録\s*[:：]")
_JUDGMENT_RECORD = re.compile(r"(?:実装時|実装中)の(?:技術)?(?:判断|解釈)の(?:記録|引き継ぎ)")


@dataclasses.dataclass
class _Session:
    item: _CollectedRecord
    start: datetime.datetime | None
    ancestors: frozenset[str] = frozenset()
    is_subagent: bool = False

    @property
    def identity(self) -> str:
        return self.item.record_id.partition(":")[2]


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
    """WIのバージョンは増え続けるため、バージョンごとにgitを起動せずまとめて読む。 pyfltr: allow-comment(判断の理由)"""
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


@dataclasses.dataclass(frozen=True, eq=False)
class _RecordSource:
    root: Path
    runtime: str
    records: list[Path]


def _scan_sessions(
    roots: dict[str, Path],
    since: datetime.datetime,
    codex_archive: Path | None = None,
    *,
    reuse_metadata: bool = False,
) -> tuple[list[_Session], dict[str, tuple[Path, _Runtime]], dict[str, Any]]:
    """期間より前に書き終えた記録は、期間内に書かれた記録から委譲先をたどって届くものだけを読む。

    届かない記録は、期間内に始まった会話の祖先と子孫の間に入らないため、起点の選び方を変えない。
    更新の後は索引を作り直すため、全部を読むと所要が保持中の記録の総量で決まる。 pyfltr: allow-comment(判断の理由)
    """
    sessions: list[_Session] = []
    paths: dict[str, list[tuple[Path, _Runtime]]] = collections.defaultdict(list)
    parents: dict[str, set[str]] = collections.defaultdict(set)
    older: dict[str, list[tuple[_RecordSource, Path]]] = collections.defaultdict(list)
    tree = launch_tree.current()

    def refer(parent: str, references: Iterable[tuple[str, int]]) -> None:
        for child, _line in launch_tree.child_references(tree, parent, references):
            parents[child].add(parent)

    def summarize(source: _RecordSource, selected: list[Path]) -> dict[Path, record_metadata_scan.RecordSummary]:
        if not reuse_metadata:
            return {path: record_metadata_scan.summary(path) for path in selected}
        if not selected:
            return {}
        return record_metadata_index.summaries(source.root, source.runtime, selected, existing=source.records)

    by_runtime: dict[str, dict[str, Any]] = {
        runtime: {"oldest_record_at": None, "unreadable_record_count": 0} for runtime in roots
    }
    coverage: dict[str, Any] = {"by_runtime": by_runtime, "unknown_start_count": 0}
    for runtime, root in roots.items():
        oldest: datetime.datetime | None = None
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
        sources = [_RecordSource(root, runtime, records)]
        if codex_archive is not None:
            sources.append(_RecordSource(codex_archive, runtime, archives))
        summaries: dict[Path, record_metadata_scan.RecordSummary] = {}
        for source in sources:
            selected: list[Path] = []
            for path in source.records:
                try:
                    included = file_times.maybe_written_after(path.stat(), since.timestamp())
                except OSError:
                    by_runtime[runtime]["unreadable_record_count"] += 1
                    continue
                if included:
                    selected.append(path)
                    continue
                identity = (
                    session_record_format.codex_session_id(path)
                    if runtime == "codex"
                    else session_record_format.agy_session_id(path)
                    if runtime == "agy"
                    else path.stem
                )
                paths[identity].append((path, "codex" if runtime == "codex" else "agy" if runtime == "agy" else "claude"))
                older[identity].append((source, path))
            summaries.update(summarize(source, selected))
        for path, meta in sorted(summaries.items()):
            if meta.failure is not None or meta.runtime is None:
                by_runtime[runtime]["unreadable_record_count"] += 1
            if meta.runtime is None:
                continue
            item = _CollectedRecord(meta.record_id, path, [], meta.runtime, None, None, None, "main", ("main",))
            start = meta.start
            if start is not None:
                oldest = start if oldest is None else min(oldest, start)
            else:
                coverage["unknown_start_count"] += 1
            session_id = item.record_id.partition(":")[2]
            paths[session_id].append((path, meta.runtime))
            refer(session_id, meta.child_references)
            if path.parent.name == "subagents":
                parents[session_id].add(path.parent.parent.name)
            sessions.append(_Session(item, start, is_subagent=meta.is_subagent))
        by_runtime[runtime]["oldest_record_at"] = oldest.astimezone().isoformat() if oldest else None
    while reached := parents.keys() & older.keys():
        pending: dict[_RecordSource, dict[Path, str]] = collections.defaultdict(dict)
        for identity in reached:
            for source, path in older.pop(identity):
                pending[source][path] = identity
        for source, identities in pending.items():
            for path, meta in summarize(source, list(identities)).items():
                refer(identities[path], meta.child_references)
    candidates = {identity: items[0] for identity, items in paths.items() if len(items) == 1}
    linked = [dataclasses.replace(session, ancestors=_ancestors(session.identity, parents)) for session in sessions]
    return linked, candidates, coverage


def _ancestors(identity: str, parents: dict[str, set[str]]) -> frozenset[str]:
    found: set[str] = set()
    pending = [identity]
    while pending:
        added = parents.get(pending.pop(), set()) - found
        found |= added
        pending.extend(added)
    return frozenset(found - {identity})


def _root_sessions(sessions: list[_Session]) -> list[_Session]:
    """期間内に始まった会話から、集計の起点を選ぶ。同じ期間内の祖先がある会話だけを、その家族に入るため除く。

    期間より前に始まった親は集計されないため、その子も除くと、子の費用がどこにも数えられない。
    間の会話が期間より前に始まっていても、それを引き取った祖先が期間内なら家族に入るため、親だけでなく祖先の全部を見る。
    会話の中のサブエージェントは、親の会話の一部なので、起点にしない。 pyfltr: allow-comment(判断の理由)
    """
    starters = {session.identity: session for session in sessions if not session.is_subagent}

    def precedes(other: _Session, session: _Session) -> bool:
        if session.identity not in other.ancestors:
            return True
        # 互いを祖先に持つ壊れた記録では、片方だけを残す。 pyfltr: allow-comment(判断の理由)
        return other.identity < session.identity

    return [
        session
        for session in sessions
        if not session.is_subagent
        and not any(
            (other := starters.get(ancestor)) is not None and precedes(other, session) for ancestor in session.ancestors
        )
    ]


def _session_metrics(
    roots: dict[str, Path],
    weeks: dict[str, dict[str, Any]],
    since: datetime.datetime,
    until: datetime.datetime,
    codex_archive: Path | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    sessions, candidates, coverage = _scan_sessions(roots, since, codex_archive, reuse_metadata=True)
    locator = session_record_paths.RecordLocator()
    cli_resolved: dict[str, _Runtime] = {}
    cli_unreadable: dict[_Runtime, set[str]] = collections.defaultdict(set)

    def resolve(session_id: str) -> tuple[Path, _Runtime] | None:
        if session_id in candidates:
            return candidates[session_id]
        found = locator.find(session_id, refresh_missing=False)
        if found is not None and found.engine in {"agy", "opencode"} and len(found.paths) == 1:
            runtime: _Runtime = "opencode" if found.engine == "opencode" else "agy"
            cli_resolved[session_id] = runtime
            return found.paths[0], runtime
        return None

    seen: set[Path] = set()
    unresolved: set[tuple[str, int, str]] = set()
    unreadable: set[Path] = set()
    session_rows: list[dict[str, Any]] = []
    started = [session for session in sessions if session.start is not None and since <= session.start <= until]
    for session in sorted(_root_sessions(started), key=lambda value: (value.start or until, str(value.item.path))):
        assert session.start is not None
        records = _load_records(str(session.item.path))
        if records is None:
            unreadable.add(session.item.path)
            continue
        family, missing = _collect_records(str(session.item.path), records, session_resolver=resolve)
        unresolved.update((item.record_id, item.line, item.kind) for item in missing)
        for item in missing:
            if item.record_id in cli_resolved:
                cli_unreadable[cli_resolved[item.record_id]].add(item.record_id)
        item = family[0]
        workflow, _ = _workflow_evidence(item)
        for quality in first_pass_metrics(collect_quality_events(family, workflow), since, until):
            weeks[quality["week"]]["first_pass"].append(quality)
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
    coverage["unresolved_delegate_count"] = len(unresolved)
    coverage["records_lost_during_collection_count"] = len(unreadable)
    for runtime, unreadable_ids in cli_unreadable.items():
        coverage["by_runtime"].setdefault(runtime, {"oldest_record_at": None})["unreadable_record_count"] = len(unreadable_ids)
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


def _add_ci_first_runs(periods: list[_CiPeriod], *, progress: bool = False) -> dict[str, Any]:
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
        for group in ci_first_runs.first_pass_groups(units, period.since, period.until, _week):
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


def _print_ci_summary(period: _CiPeriod, issues: list[dict[str, str]], period_name: str) -> None:
    units = _ci_units(period.weeks)
    failures = [
        {key: unit[key] for key in ("work", "run_url", "latest_outcome")}
        for unit in units
        if unit["first_outcome"] == "failure"
    ]
    missing = collections.Counter(unit["rerun_comparison_missing"] for unit in units if "rerun_comparison_missing" in unit)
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
    }
    print(json.dumps(row, ensure_ascii=False))


def _print_ci(current: _CiPeriod, previous: _CiPeriod | None) -> None:
    periods = [("current", current)] if previous is None else [("previous", previous), ("current", current)]
    ci_runs = _add_ci_first_runs([period for _, period in periods], progress=True)
    issues = ci_runs["issues"]
    if previous is not None:
        row = {
            "kind": "cost-metrics-ci-comparison-coverage",
            "issues": issues,
            "affected_repository_count": len({issue["repository"] for issue in issues}),
        }
        print(json.dumps(row, ensure_ascii=False))
    evidence_cache: dict[str, dict[str, Any]] = {}
    for name, period in periods:
        label = {} if previous is None else {"period": name}
        _add_ci_failure_evidence(period.weeks, evidence_cache, progress=True)
        _print_ci_summary(period, issues, name)
        for week in period.weeks.values():
            row = {key: week[key] for key in ("kind", "week", "first_pass")}
            print(json.dumps({**row, **label}, ensure_ascii=False))
        coverage = {
            "kind": "cost-metrics-coverage",
            **label,
            "since": period.since.astimezone().isoformat(),
            "until": period.until.astimezone().isoformat(),
            "scan_roots": {},
            "ci_runs": ci_runs,
        }
        print(json.dumps(coverage, ensure_ascii=False))


def _fill_weeks(weeks: dict[str, dict[str, Any]], since: datetime.datetime, until: datetime.datetime) -> None:
    day = datetime.date.fromisoformat(_week(since))
    while day.isoformat() <= _week(until):
        weeks[day.isoformat()] = _new_week(day.isoformat())
        day += datetime.timedelta(days=7)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atk run-script cost-metrics", description=__doc__)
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
        "--batch-observation", action="store_true", help="振り返りバッチの起動区間ごとの工程観測だけを集計する。"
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
            "MCPの行は週・ツール・バージョンごとに、結果別件数、入力不正の種類別件数（input_errors: unknown_tool・"
            "missing_required・type_mismatch・other。otherは他の種類に分類されない入力不正で、ツール固有の入力検査の拒否はその一例）、"
            "宣言外の引数を捨てた呼び出し数（calls_with_ignored_fields）、所要の中央値とp95を示す。"
            "期間の先頭まで記録が残っていない時は、cost-metrics-coverageのperiod_start_not_retainedが真になる。"
        ),
    )
    parser.add_argument(
        "--claude-projects-dir",
        type=Path,
        metavar="DIR",
        help="Claude記録ディレクトリのパス。省略時は$CLAUDE_CONFIG_DIR/projects（CLAUDE_CONFIG_DIRが絶対パスでなければ~/.claude/projects）。",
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
        if args.only == "ci":
            _print_ci(_CiPeriod(weeks, since, until), previous_ci)
            return 0
        codex_sessions, codex_archive = session_record_paths.codex_record_roots(host_homes.codex_home())
        roots = {
            "claude": args.claude_projects_dir or host_homes.claude_config_dir() / "projects",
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
        coverage, session_rows = _session_metrics(roots, weeks, since, until, codex_archive=archive_root)
        if args.ci_failure_evidence:
            coverage["ci_runs"] = _add_ci_first_runs([_CiPeriod(weeks, since, until)])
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
                    "next_action": next_action_line(
                        for_error(
                            error,
                            known="ホストの負荷が下がってから再実行する"
                            if isinstance(error, subprocess.TimeoutExpired)
                            else None,
                            hint="日時と記録・private-notesの所在も確かめる",
                        )
                    ),
                },
                ensure_ascii=False,
            )
        )
        return 2
    if args.ci_failure_evidence:
        _add_ci_failure_evidence(weeks)
    for week in weeks.values():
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
