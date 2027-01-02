"""スーパーバイザーが期日に動かす定期の仕事のコマンド。

スーパーバイザーが仕事ごとに子プロセスで起動し（`runner.AgentsOperations.start_command`）、結果を1つのJSONファイルへ書く。
見るのは既存のコマンドの終了コードと、処置の対象の件数が0かどうかだけで、何を選びどう直すかはオーケストレーターが決める。
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Mapping
from typing import Any

import filelock

from agent_toolkit._atk import config_repositories, run_skill_batch_hook, status_resources
from agent_toolkit._atk.loop import (
    boot_state,
    children,
    dependency_update,
    dotfiles_update,
    glatasks_request,
    neglect,
    publication_workers,
    quota_deadline,
    quota_recovery,
    report_history,
    selection,
    snapshot,
    surplus,
    update_digest,
    upstream_releases,
)
from agent_toolkit._atk.loop.followup_records import FOLLOWUP_RECORDS, read_record, record_path
from agent_toolkit._atk.loop.supervisor_commands import REVIEW_SECONDS
from agent_toolkit._atk.loop.supervisor_records import CommandResult
from agent_toolkit._atk.loop_state import publication_scope, state_file
from agent_toolkit._atk.status_resources import WI_QUEUE_LOCAL_LOCK_DEFERRED
from agent_toolkit._atk.wi import add as wi_add
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import entry_index, listing_candidates, notices, process_loop_alerts, uwi_scan
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import (
    display_time,
    inherited_venv,
    json_lines,
    private_notes,
    service_distribution,
    storage_locations,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._git import command as git
from agent_toolkit._git import remote as git_remote
lazy from agent_toolkit._atk.loop import lane_presence

_QUERY_SECONDS = 180.0
_ALERTS_SECONDS = 1200.0
_UPDATE_GAP = datetime.timedelta(hours=3)
"""ユーザーが示した頻度のため、短くする時はユーザーに確かめる（`20261216-103332-001.md`）。 pyfltr: allow-comment(判断の理由)"""
_PUBLICATION_ISSUES = frozenset({"publication_pending"})
_LANE_SUBJECT = ("lane", "repo", "delete_action", "reason", "stage")
_SURPLUS_BUNDLE_SECONDS = 2 * 3600
"""余り枠のWIだけの取り込みを、1回の公開にまとめる時間。2026年12月31日〜2027年1月2日の姉妹リポジトリ5件の取り込み202件に
当てはめると、公開は1時間で122回、2時間で101回、3時間で97回になり、2時間より延ばしてもほとんど減らない。
pyfltr: allow-comment(判断の理由)
"""
_VOLATILE_FACTS = frozenset(
    {
        "commit_age_seconds",
        "count",
        "elapsed_seconds",
        "inactive_seconds",
        "lanes",
        "load_1m",
        "median_seconds",
        "occupied",
        "rechecks",
        "samples",
        "wait_seconds",
        "waiting",
    }
)
_MEASURED_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_-])(?:\d{4}-\d{2}-\d{2}(?:T(?=\d))?|\d+(?:\.\d+)?(?:ms|s)?)(?![A-Za-z0-9_-])", re.ASCII
)
_MEASURED_TEXTS = frozenset({"description", "reason"})
FOLLOWUP_TITLE = "追従一覧の未適用項目を適用する"
_LEDGER_SKILLS = ("apply-followup-ledger",)
_LEDGER_ID = re.compile(r"^- 項目ID: (\S+)", re.MULTILINE)
_UPDATE_OUTPUTS = 10
_WI_NAME = re.compile(r"\d{8}-\d{6}-\d{3,}\.md")
_PROJECT_ROW = re.compile(r"^\| `(~/[^`]+)` \|", re.MULTILINE)
_PROJECT_LIST = re.compile(r"^#+ プロジェクト一覧|^- `(?:[A-Za-z]:\\|~/|/)", re.MULTILINE)


@dataclasses.dataclass(frozen=True)
class Context:
    directory: pathlib.Path
    supervisor_id: str
    since: float
    now: float
    notes: pathlib.Path

    @property
    def at(self) -> datetime.datetime:
        return datetime.datetime.fromtimestamp(self.now, datetime.UTC)


@dataclasses.dataclass
class _Report:
    reasons: list[str] = dataclasses.field(default_factory=list)
    outputs: list[str] = dataclasses.field(default_factory=list)

    def result(self, *, urgent: bool = False) -> CommandResult:
        head = "\n".join(f"- {reason}" for reason in self.reasons)
        return CommandResult(bool(self.reasons), "\n\n".join([head, *filter(None, self.outputs)]), urgent=urgent)


def _atk(context: Context, args: list[str], timeout: float = _QUERY_SECONDS) -> subprocess.CompletedProcess[str]:
    return children.atk(args, session_id=context.supervisor_id, timeout=timeout)


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(filter(None, (result.stdout.strip(), result.stderr.strip())))


def _failure(args: list[str], result: subprocess.CompletedProcess[str]) -> str:
    return f"atk {' '.join(args)}が失敗した（{children.tail(result)}）"


def _save_update_output(context: Context, result: dotfiles_update.UpdateResult, log: str) -> str:
    directory = context.directory / "commands"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = context.at.astimezone()
    name = f"{stamp:%Y%m%d-%H%M%S}.txt"
    path = directory / f"dotfiles-output-{name}"
    previous = [old for old in sorted(directory.glob("dotfiles-output-*.txt"), reverse=True) if old != path]
    head = (
        f"{stamp:%Y-%m-%d %H:%M} 所要{result.seconds:.0f}秒、終了{result.exit_code}、"
        f"バージョンの照合{result.versions}、候補{(result.candidate or '')[:12]}"
    )
    text = f"{head}\n\n{result.output}\n\n## 保存ログ（今回の更新だけ）\n{log}\n"
    atomic_write(path, text)
    kept = previous[: _UPDATE_OUTPUTS - 1]
    digest = directory / f"dotfiles-digest-{name}"
    earlier = [old.read_text(encoding="utf-8") for old in kept]
    content = f"全文: {path}\n\n{update_digest.digest(text, earlier)}"
    atomic_write(digest, content)
    request = directory / f"dotfiles-request-{name}"
    atomic_write(request, update_digest.request(content, digest))
    for pattern in ("dotfiles-output-*.txt", "dotfiles-digest-*.txt", "dotfiles-request-*.txt"):
        for old in sorted(directory.glob(pattern), reverse=True)[_UPDATE_OUTPUTS:]:
            old.unlink(missing_ok=True)
    return f"点検の依頼のファイル: {request}\n- {head}\n- 全文（前後の行を見たい時だけ開く）: {path}"


def _published_elsewhere(repo: pathlib.Path) -> bool:
    """担当を決められない時は、更新が遅れない側へ倒す。 pyfltr: allow-comment(判断の理由)"""
    try:
        upstream = _git_text(repo, "rev-parse", "--abbrev-ref", "@{upstream}") or ""
        origin = git_remote.normalize_remote_url(git_remote.origin_url(repo) or "")
        return upstream.partition("/")[2] == "develop" and not publication_scope.responsible(origin)
    except OSError, ValueError, subprocess.SubprocessError:
        return False


def _dotfiles_update(context: Context) -> CommandResult:
    repo = storage_locations.home() / "dotfiles"
    if not (repo / ".git").exists():
        return CommandResult(False)
    started = dotfiles_update.last_success_started()
    if started and datetime.timedelta(0) <= context.at - started < _UPDATE_GAP and _published_elsewhere(repo):
        return CommandResult(False, f"見送り（前回の開始 {started:%Y-%m-%d %H:%M}）")
    mismatch = context.directory / "commands" / "dotfiles-mismatch"
    attempted = set(mismatch.read_text(encoding="utf-8").split()) if mismatch.exists() else set()
    matched = context.directory / "commands" / "dotfiles-matched"
    applied = matched.read_text(encoding="utf-8").strip() if matched.exists() else None
    result = dotfiles_update.apply_update(repo, attempted=attempted, applied=applied)
    confirmed = result.status == "up_to_date" or (result.status == "updated" and result.versions == "match")
    if confirmed and result.candidate and result.candidate != applied:
        atomic_write(matched, result.candidate)
    if result.status == "updated" and result.versions != "match" and result.candidate:
        atomic_write(mismatch, result.candidate)
    text = f"状態: {result.status}、候補: {result.candidate or 'なし'}、理由: {result.reason}"
    if result.seconds is not None:
        log = dotfiles_update.saved_log(repo, result.request)
        return CommandResult(True, f"{text}\n\n{_save_update_output(context, result, log)}")
    return CommandResult(result.status == "failed" or result.selection == "error", text)


def _alerts(context: Context) -> CommandResult:
    args = ["wi", "check-alerts", "--configured-repos"]
    result = _atk(context, args, _ALERTS_SECONDS)
    output = _output(result)
    report = _Report(outputs=[output])
    submitted = process_loop_alerts.submitted_ci_failures(output)
    if submitted:
        report.reasons.append(f"CI失敗のAWIを{submitted}件登録した")
    if result.returncode:
        report.reasons.append(_failure(args, result))
    return report.result(urgent=bool(submitted))


def _running_publishers(context: Context, report: _Report) -> list[publication_workers.Publisher]:
    args = ["agents", "list", "--json"]
    result = _atk(context, args)
    if result.returncode:
        report.reasons.append(_failure(args, result))
        return []
    return publication_workers.running(children.json_output(result)["sessions"])


def _query_git(worktree: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return git.run(["-C", str(worktree), *args], capture_output=True, text=True, timeout=_QUERY_SECONDS)


def _git_text(worktree: pathlib.Path, *args: str) -> str | None:
    result = _query_git(worktree, *args)
    return result.stdout.strip() if result.returncode == 0 else None


def _published_refs(unknown: dict[str, bool]) -> dict[str, tuple[pathlib.Path, str]]:
    refs = {}
    for repo, item in publication_scope.repositories().items():
        if not publication_scope.responsible(repo):
            continue
        worktree = pathlib.Path(item["path"])
        if not worktree.is_dir():
            unknown[repo] = True
            continue
        settings = config_repositories.branch_settings(item)
        branches = settings.branches if settings is not None else [_git_text(worktree, "branch", "--show-current")]
        if None in branches:
            unknown[repo] = True
        refs.update({f"{repo}:{branch}": (worktree, branch) for branch in branches if branch})
    return refs


def unpublished_refs() -> tuple[list[tuple[str, str]], dict[str, bool]]:
    unknown: dict[str, bool] = {}
    return _ahead_refs(_published_refs(unknown), unknown), unknown


def _ahead_refs(published: dict[str, tuple[pathlib.Path, str]], unknown: dict[str, bool]) -> list[tuple[str, str]]:
    ahead_refs: list[tuple[str, str]] = []
    for name, (worktree, branch) in published.items():
        head = _query_git(worktree, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        if head.returncode:
            if head.returncode != 1:
                unknown[name] = True
            continue
        ahead = _git_text(worktree, "rev-list", "--count", f"{branch}@{{upstream}}..{branch}")
        if ahead is None:
            upstream = _query_git(worktree, "config", "--get", f"branch.{branch}.merge")
            unknown[name] = upstream.returncode != 1
        elif ahead != "0":
            ahead_refs.append((name, ahead))
    return ahead_refs


def _bundled_wis(worktree: pathlib.Path, branch: str, context: Context) -> set[str]:
    """公開をまとめて待っているWIを返す。通常の変更を含むか、分からないものがあれば待たせず、空を返す。
    pyfltr: allow-comment(判断の理由)
    """
    unpublished = f"{branch}@{{upstream}}..{branch}"
    mainline = _git_text(worktree, "log", "--first-parent", "--format=%ct", unpublished)
    changes = _git_text(worktree, "log", "--no-merges", "--format=WI:%(trailers:key=WI,valueonly,separator=%x20)", unpublished)
    if not mainline or not changes or context.now - min(map(int, mainline.split())) >= _SURPLUS_BUNDLE_SECONDS:
        return set()
    commits = [set(_WI_NAME.findall(row)) for row in changes.splitlines()]
    names = set().union(*commits)
    rows = snapshot.scan_entries(context.notes) or []
    surplus = {
        row.path.name for row in rows if row.path.name in names and listing_candidates.is_surplus_candidate(row.text, row.kind)
    }
    return names if all(commits) and names == surplus else set()


def _publication(context: Context) -> CommandResult:
    report = _Report()
    publishers = _running_publishers(context, report)
    unknown: dict[str, bool] = {}
    published = _published_refs(unknown)
    ahead_refs = _ahead_refs(published, unknown)
    report.reasons += [f"{name}の未公開の変更を照会できない" for name in unknown]
    failed = bool(report.reasons)
    refs = {name: published[name] for name, _ in ahead_refs if not publication_workers.covering(publishers, published[name][0])}
    bundled = {name: _bundled_wis(worktree, branch, context) for name, (worktree, branch) in refs.items()}
    refs = {name: ref for name, ref in refs.items() if not bundled[name]}
    waiting = set().union(*bundled.values())
    unpublished = [f"{name} {ahead}件" for name, ahead in ahead_refs if name in refs]
    if unpublished:
        report.reasons.append(f"未公開の変更があるのに公開の担当がいない: {'、'.join(unpublished)}")
    records = boot_state.publication_records(context.directory.parent)
    unfinished = [
        path
        for path in records
        if not publication_workers.holds(publishers, path)
        and waiting.isdisjoint(_WI_NAME.findall(path.read_text(encoding="utf-8", errors="replace")))
    ]
    if unfinished:
        report.reasons.append(f"前回の反映が終わっていない公開が{len(unfinished)}件ある")
        report.outputs += boot_state.publications(unfinished)
    lanes = _atk(context, ["lane", "delete", "--list", "--summary"])
    try:
        rows = [json.loads(line) for line in json_lines.split_lines(lanes.stdout) if line.strip()]
    except ValueError:
        rows = None
    if rows is None or (lanes.returncode and not rows):
        report.reasons.append(_failure(["lane", "delete", "--list", "--summary"], lanes))
        return report.result()
    left = [row for row in rows if row["delete_action"] != "recovered_absent" and not row.get("worker_running")]
    if left:
        report.reasons.append(f"片付いていないレーンが{len(left)}件ある")
        report.outputs += [json.dumps(row, ensure_ascii=False) for row in left]
    result = report.result()
    if failed or not result.handoff:
        return result
    # 公開の記録の本文は、オーケストレーターが判断を書き足すたびに変わるため、比べる対象に入れない。
    # pyfltr: allow-comment(判断の理由)
    subject = {
        "publishers": sorted(str(publisher.cwd) for publisher in publishers),
        "unpublished": sorted(unpublished),
        "heads": {name: _git_text(worktree, "rev-parse", f"refs/heads/{branch}") for name, (worktree, branch) in refs.items()},
        "unfinished": sorted(map(str, unfinished)),
        "lanes": sorted([str(row.get(name)) for name in _LANE_SUBJECT] for row in left),
    }
    return dataclasses.replace(result, subject=json.dumps(subject, ensure_ascii=False))


def _cooldowns(entries: list[entry_index.IndexedEntry], context: Context, ready: set[str]) -> tuple[list[str], list[str]]:
    expired, unfounded = [], []
    for row in entries:
        if row.state != wi_constants.WI_STATE_INBOX or not (value := row.metadata.get("cooldown_until")):
            continue
        try:
            until = datetime.datetime.fromisoformat(str(value)).timestamp()
        except ValueError:
            unfounded.append(row.path.name)
            continue
        if context.since < until <= context.now:
            if row.path.name in ready:
                expired.append(row.path.name)
        elif until > context.now and not any(
            row.metadata.get(key) for key in (wi_constants.WI_COOLDOWN_REASON_KEY, wi_constants.WI_COOLDOWN_RECHECK_KEY)
        ):
            unfounded.append(row.path.name)
    return expired, unfounded


def _reported(name: str, result: subprocess.CompletedProcess[str]) -> set[str]:
    saved = re.match(r"保存先: (.+)", result.stdout)
    pending = json.loads(pathlib.Path(saved[1]).read_text(encoding="utf-8")) if saved else children.json_output(result)
    return {
        *(f"{name} review:{row['databaseId']}" for row in pending["reviews"]),
        *(f"{name} thread:{row['pr']}" for row in pending["threads"]),
        *(
            f"{name} dependabot:{row['number']} {row['first_patched_version']} {row['category']}"
            for row in pending["dependabot"]["alerts"]
        ),
    }


def _reviews(context: Context) -> CommandResult:
    """監査の途中と既定ブランチが進んだ時は、同じ報告が減ったり戻ったりするため、前回との一致でなく報告ごとに知らせた時刻で比べる。
    pyfltr: allow-comment(判断の理由)
    """
    path = context.directory / "commands" / "reviews-told.json"
    told: dict[str, float] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    told = {item: at for item, at in told.items() if context.now - at < REVIEW_SECONDS}
    report = _Report()
    for repo in publication_scope.repositories():
        host, _, name = repo.partition("/")
        if host != "github.com" or not publication_scope.responsible(repo):
            continue
        args = ["review-audit", "pending", f"--repo={name}"]
        try:
            result = _atk(context, args)
        except subprocess.TimeoutExpired as error:
            result = subprocess.CompletedProcess(args, 124, "", f"{error.timeout:g}秒で終わらず打ち切った")
        items = {f"{name} 照会の失敗"} if result.returncode else _reported(name, result)
        if not (fresh := items - told.keys()):
            continue
        if result.returncode:
            report.reasons.append(_failure(args, result))
        else:
            report.reasons.append(f"{name}のCopilotとDependabotの報告が{len(items)}件ある（新しいもの{len(fresh)}件）")
            report.outputs.append(_output(result))
        told |= dict.fromkeys(items, context.now)
    atomic_write(path, json.dumps(told, ensure_ascii=False))
    return report.result()


def _queue_status_failure(report: _Report, args: list[str], result: subprocess.CompletedProcess[str]) -> None:
    try:
        observed = children.json_output(result)
    except ValueError:
        report.reasons.append(_failure(args, result))
        return
    rows = observed.get("unconfirmed") if isinstance(observed, dict) else None
    if isinstance(rows, list):
        for row in rows:
            if (
                isinstance(row, dict)
                and row.get("source") == "wi_queue"
                and row.get("code") == status_resources.WI_QUEUE_LOCK_TIMEOUT
            ):
                report.reasons.append(f"atk {' '.join(args)}が失敗した（終了{result.returncode}、WIキューの共有ロック）")
                report.outputs.append(json.dumps(row, ensure_ascii=False))
                return
    report.reasons.append(_failure(args, result))


def _without_numbers(text: str) -> str:
    """WIの名前やレーンの番号など、対象を見分ける数字は残す。 pyfltr: allow-comment(判断の理由)"""
    return _MEASURED_NUMBER.sub("", text)


def _same_target(row: Mapping[str, Any]) -> dict[str, Any]:
    kept = {key: value for key, value in row.items() if key not in _VOLATILE_FACTS}
    return {key: _without_numbers(str(value)) if key in _MEASURED_TEXTS else value for key, value in kept.items()}


def _count_adoptions(context: Context, counts: dict[str, int | None]) -> None:
    window = snapshot.regular_adoptions(context.notes, context.now)
    counts["処理量"] = None if window is None else window["adopted_regular"]
    if window is not None:
        counts.update(window["kinds"] or {})
        counts["観測時刻"] = int(context.now)


def _queue(context: Context) -> CommandResult:
    report = _Report()
    counts: dict[str, int | None] = {}
    subject: dict[str, Any] = {}
    args = ["wi", "reconcile-remote"]
    if (remote := _atk(context, args, _ALERTS_SECONDS)).returncode:
        report.reasons.append(_failure(args, remote))
        subject["reconcile"] = _without_numbers(report.reasons[-1])
    args = ["status", "--pull", "--json"]
    status = _atk(context, args)
    if status.returncode:
        _queue_status_failure(report, args, status)
    else:
        observed = children.json_output(status)
        freshness = observed.get("freshness") or {}
        if freshness.get("wi_queue") == WI_QUEUE_LOCAL_LOCK_DEFERRED:
            lock = json.dumps(freshness.get("wi_queue_lock"), ensure_ascii=False)
            return CommandResult(False, f"共有ロックの使用中のため見送った: {lock}", deferred=True)
        repositories = observed.get("repositories", [])
        for row in repositories:
            suffix = f":{row['target']}" if len(repositories) > 1 else ""
            lanes = row.get("lanes") or {}
            counts["使用中" + suffix] = lanes.get("used")
            counts["上限" + suffix] = lanes.get("limit")
            if spare := lanes.get("surplus"):
                counts["余り枠のレーンの使用中" + suffix] = spare["used"]
                counts["余り枠のレーンの上限" + suffix] = spare["limit"]
            divisions = row.get("divisions") or {}
            counts["未割当" + suffix] = divisions.get(listing_candidates.UNASSIGNED)
            for label in listing_candidates.BESIDES:
                if waiting := divisions.get(label):
                    counts[label + suffix] = waiting
        attention = [row for row in observed["attention"] if row["kind"] not in _PUBLICATION_ISSUES]
        counts["要対応"] = len(attention)
        unconfirmed = [row for row in observed["unconfirmed"] if row.get("source") != "sessions"]
        for label, rows in (("要対応", attention), ("未確認", unconfirmed)):
            if rows:
                report.reasons.append(f"atk statusの{label}が{len(rows)}件ある")
                report.outputs += [json.dumps(row, ensure_ascii=False) for row in rows]
                subject[label] = sorted(json.dumps(_same_target(row), ensure_ascii=False, sort_keys=True) for row in rows)
    entries = snapshot.scan_entries(context.notes)
    ready: set[str] = set()
    queue = snapshot.scan_queue(context.notes, context.now, entries, actionable=ready)
    rows, incomplete = lane_presence.resources()
    subject["lanes"] = lane_presence.from_queue(entries, ready, unknown=queue is None or incomplete, rows=rows)[1]
    report.reasons.extend(subject["lanes"])
    observed_at = time.time()
    if entries is None or queue is None or queue["unassigned"] is None:
        report.reasons.append("キューかレーンの登録を読めない")
        return dataclasses.replace(report.result(), queue_counts=counts)
    if answered := queue["unassigned"]["回答済みUWI"]["count"]:
        report.reasons.append(f"未割当の回答済みUWIが{answered}件ある")
    if high := lane_presence.unattended(entries, queue["high"], rows):
        report.reasons.append(f"着手できるのに担当が動いていないpriority: highのWIが{len(high)}件ある: {'、'.join(high)}")
    if undecided := queue["undecided"]:
        report.reasons.append(
            f"{selection.UNDECIDED}が{len(undecided)}件ある: {'、'.join(undecided)}。{selection.UNDECIDED_ACTION}"
        )
    expired, unfounded = _cooldowns(entries, context, ready)
    for label, names in (("期限を迎えた項目", expired), ("根拠のない冷却期限", unfounded)):
        if names:
            report.reasons.append(f"{label}が{len(names)}件ある: {'、'.join(names)}")
    for kind in ("通常", "マージ用"):
        counts[f"未割当{kind}"] = queue["unassigned"].get(kind, {}).get("count")
    _count_adoptions(context, counts)
    confirmed = not status.returncode
    state = state_file.read(context.directory)
    idle = snapshot.observe_neglect(context.directory, entries, queue, rows, observed_at) if confirmed else None
    if (summary := snapshot.neglect_summary(state, idle)) is not None:
        counts["放置"] = len(summary.neglected)
        if summary.neglected:
            hours = neglect.THRESHOLD_SECONDS // 3600
            report.reasons.append(
                f"進められるのに担当がいない時間が{hours}時間以上のWIが{len(summary.neglected)}件ある: "
                f"{neglect.names_text(summary.neglected)}。担当を付けるか、付けない理由を決める"
            )
        subject["neglected"] = sorted(name for name, _ in summary.neglected)
    if report.reasons:
        report.outputs += snapshot.queue_lines(context.directory, queue, entries)
    subject |= {
        "answered": sorted(queue["answered_uwi"]),
        "high": sorted(high),
        "undecided": sorted(undecided),
        "unfounded": sorted(unfounded),
    }
    # 期限を迎えた項目は届く回が1回だけで、照会の失敗は対象を確かめられないため、前回と比べずに渡す。
    # pyfltr: allow-comment(判断の理由)
    comparable = confirmed and not expired
    return dataclasses.replace(
        report.result(urgent=bool(high)),
        queue_counts=counts,
        neglect=idle,
        subject=json.dumps(subject, ensure_ascii=False) if comparable else None,
    )


def _queue_with_deadlines(context: Context) -> CommandResult:
    result = _queue(context)
    if result.deferred:
        return result
    try:
        if recovered := quota_recovery.observe(context.directory, context.now):
            reason = (
                f"- 利用枠が戻った: {'、'.join(recovered)}。"
                "`agent-toolkit:process-loop`「レーンの進め方」に従い、利用枠を理由に待たせた仕事を見直す"
            )
            result = dataclasses.replace(result, handoff=True, text=f"{reason}\n{result.text}".rstrip(), subject=None)
        return dataclasses.replace(result, expiring=quota_deadline.unsubmitted(context.supervisor_id))
    except surplus.UNREADABLE:
        return result


def _happened(context: Context, since: float) -> str | None:
    if publication_scope.publishing_place():
        history = snapshot.history(context.notes, context.now)
        if history is None:
            return "採用の履歴を読めない"
        if any(stamp > since for stamp in history[1].values()):
            return "採用"
    for worktree, branch in _published_refs({}).values():
        stamp = _git_text(worktree, "log", "-g", "-1", "--format=%gd", "--date=unix", f"{branch}@{{upstream}}")
        if stamp and (match := re.search(r"@\{(\d+)\}$", stamp)) and int(match[1]) > since:
            return "公開"
    state = state_file.read(context.directory) or {}
    stops = [*(state.get("failures") or ()), *(row["at"] for row in state.get("exhaustion") or () if row["causes"])]
    if any(stamp > since for stamp in stops):
        return "停止"
    return None


def _report(context: Context) -> CommandResult:
    try:
        previous = report_history.read(context.directory)
    except OSError, ValueError:
        previous = []
    if not previous:
        return CommandResult(True, "前回の点検報告がない。")
    latest = previous[0]
    since = max(latest["at"], latest.get("checked_at") or 0)
    if happened := _happened(context, since):
        reported = display_time.format_display_time(datetime.datetime.fromtimestamp(latest["at"], datetime.UTC))
        return CommandResult(
            True, f"前回の報告の後の変化: {happened}\n\n前回の点検報告（{reported}）の全文:\n\n{latest['text']}"
        )
    report_history.touch(context.directory, int(context.now))
    return CommandResult(False)


def _notices(context: Context) -> CommandResult:
    notices.deliver(context.notes, context.at)
    return CommandResult(False)


def _operations(context: Context) -> CommandResult:
    args = ["ops", "check"]
    result = _atk(context, args)
    report = _Report()
    if result.returncode:
        report.reasons.append("観測元の照会に失敗した")
    try:
        rows = json.loads(result.stdout)
    except ValueError:
        rows = []
        report.outputs.append(result.stdout.strip())
    if shown := [row for row in rows if row["status"] != "ok" or row["candidates"]]:
        report.outputs.append(json.dumps(shown, ensure_ascii=False))
    if quiet := len(rows) - len(shown):
        report.outputs.append(f"正常で候補のない観測元: {quiet}件（省略）")
    report.outputs.append(result.stderr.strip())
    if count := sum(len(row["candidates"]) for row in rows):
        report.reasons.append(f"候補が{count}件ある")
    return report.result()


def _glatasks(context: Context) -> CommandResult:
    args = ["wi", "glatasks", "check", "--json"]
    result = _atk(context, args)
    report = _Report(outputs=[_output(result)])
    if result.returncode:
        report.reasons.append("照会に失敗したか、再連携が必要")
    elif reason := glatasks_request.report(children.json_output(result)):
        report.reasons.append(reason)
    return report.result()


def _siblings(home: pathlib.Path) -> set[pathlib.Path]:
    text = (home / ".agents/rules/myprojects.md").read_text(encoding="utf-8")
    rows = _PROJECT_ROW.findall(text)
    if not rows and _PROJECT_LIST.search(text):
        raise ValueError("myprojects.mdの姉妹プロジェクトの作業ツリーを読めず、姉妹プロジェクトを除けない")
    return {(home / row.removeprefix("~/")).resolve() for row in rows}


def _unchecked(ids: list[str], record: Mapping[str, Any], today: str, answered: Callable[[str], bool]) -> list[str]:
    found = []
    for ident in ids:
        item = record.get(ident)
        if (
            item is None
            or item["result"] == "保留"
            and (
                (after := item.get("recheck_after")) is not None
                and after <= today
                or any(answered(name) for name in _WI_NAME.findall(item.get("reason", "")))
            )
        ):
            found.append(ident)
    return found


def _followup_message(repo: str, branch: str | None, ids: list[str]) -> str:
    branch_line = "" if branch is None else f"target_branch: {branch}\n"
    listed = "\n".join(f"- {ident}" for ident in ids)
    return (
        f"---\ntarget_repo: {repo}\n{branch_line}source: {wi_constants.PERIODIC_FOLLOWUP_SOURCE}\n"
        f"kind: feature\n---\n\n# {FOLLOWUP_TITLE}\n\n"
        "追従AWIの届かないこのプロジェクトにも、追従一覧の改善を漏れなく反映する。\n\n"
        "## 反映内容と反映先\n\n"
        "`~/.agents/skills/apply-followup-ledger/references/followup-procedure.md`に従い、次の項目の適用の要否を判定し、"
        f"当てはまる項目を適用して検証する。反映先は`{repo}`とする。\n\n{listed}\n\n"
        "一覧は`~/.agents/skills/apply-followup-ledger/references/`にある`followup-ledger-`で始まるファイルである。\n\n"
        "## 調査結果と判断根拠\n\n場所の間で共有する確認記録に、上の項目の判定がないか、再確認の時期を迎えた。\n\n"
        "## 完成条件\n\n上の全項目の判定が同手順の確認記録に保存され、適用した項目の検証が成功している。\n"
    )


def _share_followup_records(notes: pathlib.Path, legacy: pathlib.Path, report: _Report) -> set[str]:
    shared = notes / FOLLOWUP_RECORDS
    unreadable: set[str] = set()
    with wi_sync.DEFAULT_STORAGE.mutation(notes) as mutation:
        written: list[str] = []
        for path in sorted(legacy.glob("*.json")):
            target = shared / path.name
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
                record = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {**old, "items": {}}
                moved = {
                    ident: item
                    for ident, item in old["items"].items()
                    if ident not in record["items"] or item.get("checked_on", "") > record["items"][ident].get("checked_on", "")
                }
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                report.reasons.append(f"追従一覧の確認記録を読めない（{path}）: {type(error).__name__}: {error}")
                unreadable.add(path.name)
                continue
            if moved:
                record["items"].update(moved)
                shared.mkdir(parents=True, exist_ok=True)
                atomic_write(target, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
                written.append(target.relative_to(notes).as_posix())
        if written:
            mutation.commit(f"process-loop: 追従一覧の確認記録{len(written)}件を共有する", written)
    return unreadable


def _followup(context: Context) -> CommandResult:
    home = storage_locations.home()
    report = _Report()
    try:
        ledgers = [
            path
            for skill in _LEDGER_SKILLS
            for path in sorted((home / ".agents/skills" / skill / "references").glob("followup-ledger-*.md"))
        ]
        ids = [ident for path in ledgers for ident in _LEDGER_ID.findall(path.read_text(encoding="utf-8"))]
        siblings = _siblings(home)
        if not ids:
            raise ValueError("追従一覧の項目が見つからない")
    except (OSError, ValueError) as error:
        return CommandResult(True, f"追従一覧を読めない: {error}")
    unreadable = _share_followup_records(context.notes, home / ".local/state/dotfiles/followup-records", report)
    entries = snapshot.scan_entries(context.notes)
    if entries is None:
        return CommandResult(True, "WIの一覧を読めない")
    answers = {row.path.name for row in entries if row.kind == wi_constants.WI_TYPE_UWI and uwi_scan.is_uwi_answered(row.text)}
    open_states = (wi_constants.WI_STATE_INBOX, wi_constants.WI_STATE_PROCESSING)
    titled = re.compile(rf"^# {FOLLOWUP_TITLE}", re.MULTILINE)
    filed = {row.metadata.get("target_repo") for row in entries if row.state in open_states and titled.search(row.body)}
    today = datetime.datetime.fromtimestamp(context.now).astimezone().date().isoformat()
    for repo, item in publication_scope.repositories().items():
        if (
            item.get("edit") == "deny"
            or repo in filed
            or pathlib.Path(item["path"]).resolve() in siblings
            or not publication_scope.responsible(repo)
        ):
            continue
        try:
            path = record_path(context.notes, repo)
            if path.name in unreadable:
                continue
            record = read_record(path, repo)["items"]
            unchecked = _unchecked(ids, record, today, answers.__contains__)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            report.reasons.append(f"{repo}の確認記録を読めない: {type(error).__name__}: {error}")
            continue
        if unchecked:
            settings = config_repositories.branch_settings(item)
            branch = None if settings is None else settings.default_branch
            wi_add.add_entries(
                context.notes,
                messages=[_followup_message(repo, branch, unchecked)],
                target_repo=repo,
                source=wi_constants.PERIODIC_FOLLOWUP_SOURCE,
                now=context.at,
            )
    return report.result()


def _upstream(context: Context) -> CommandResult:
    entries = snapshot.scan_entries(context.notes)
    if entries is None:
        return CommandResult(True, "WIの一覧を読めない")
    woken, failures = upstream_releases.check(context.notes, context.directory, entries, context.at)
    report = _Report()
    if woken:
        report.reasons.append(
            f"上流の新しいバージョンが取り込めるようになり、着手できるWIが{len(woken)}件ある: {'、'.join(woken)}"
        )
    if failures:
        report.reasons.append(f"上流のバージョンを続けて読めない: {'、'.join(failures)}")
    return report.result()


def _dependency_update(context: Context) -> CommandResult:
    commands = dependency_update.read_commands()
    entries = snapshot.scan_entries(context.notes) if commands else None
    if entries is None:
        return CommandResult(False)
    targets = dependency_update.due(context.directory, commands, entries, context.now)
    ready: set[str] = set()
    if not targets or snapshot.scan_queue(context.notes, context.now, entries, actionable=ready) is None:
        return CommandResult(False)
    targets = dependency_update.with_work(targets, entries, ready)
    if not targets:
        return CommandResult(False)
    return dependency_update.run(
        context.directory,
        context.notes,
        targets[0],
        context.at,
        lambda args, timeout: _atk(context, args, timeout),
    )


def _session_review(_context: Context) -> CommandResult:
    try:
        notice = run_skill_batch_hook.start_periodic_batch()
    except filelock.Timeout, FileNotFoundError:
        # 動作中の振り返りが、記録を確定か片付けている間に読むと起きる。次の回で始められる。 pyfltr: allow-comment(判断の理由)
        return CommandResult(False, "振り返りの記録が更新中のため見送った")
    return CommandResult(notice is not None, notice or "")


COMMANDS: dict[str, Callable[[Context], CommandResult]] = {
    "dotfiles-update": _dotfiles_update,
    "alerts": _alerts,
    "publication": _publication,
    "queue": _queue_with_deadlines,
    "reviews": _reviews,
    "report": _report,
    "notices": _notices,
    "operations": _operations,
    "glatasks": _glatasks,
    "followup": _followup,
    "upstream": _upstream,
    "dependency-update": _dependency_update,
    "session-review": _session_review,
}


def execute(key: str, context: Context) -> CommandResult:
    try:
        return COMMANDS[key](context)
    except Exception as error:  # noqa: BLE001  # 失敗を結果として届けるため
        return CommandResult(True, f"コマンドが失敗した: {type(error).__name__}: {error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("key", choices=tuple(COMMANDS))
    parser.add_argument("--directory", type=pathlib.Path, required=True)
    parser.add_argument("--supervisor-id", required=True)
    parser.add_argument("--since", type=float, required=True)
    parser.add_argument("--result", type=pathlib.Path, required=True)
    args = parser.parse_args(argv)
    inherited_venv.strip_inherited_venv(os.environ)
    try:
        if scope := os.environ.get(service_distribution.SCOPE_ENV):
            children.pin_service_scope(scope)
        context = Context(args.directory, args.supervisor_id, args.since, time.time(), private_notes.default_private_notes())
        result = execute(args.key, context)
        result = dataclasses.replace(result, text=redact_secrets(result.text))
        atomic_write(args.result, json.dumps(dataclasses.asdict(result), ensure_ascii=False))
    except Exception:  # noqa: BLE001  # 未捕捉の例外の本文も伏せてからログへ出す
        print(redact_secrets(traceback.format_exc()), end="", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
