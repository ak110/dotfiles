"""スーパーバイザーが期日に動かす定期の仕事のコマンド。  pyfltr: allow-comment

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

from agent_toolkit._atk import config_repositories, place, status_resources
from agent_toolkit._atk.loop import (
    boot_state,
    children,
    dotfiles_update,
    glatasks_request,
    merge_wait,
    neglect,
    publication_scope,
    publication_workers,
    report_history,
    snapshot,
    state_file,
)
from agent_toolkit._atk.loop.followup_records import FOLLOWUP_RECORDS, read_record, record_path
from agent_toolkit._atk.loop.supervisor_records import CommandResult
from agent_toolkit._atk.serve import entry_index
from agent_toolkit._atk.status_resources import WI_QUEUE_LOCAL_LOCK_DEFERRED
from agent_toolkit._atk.wi import add as wi_add
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import lease, listing_candidates, process_loop_alerts, uwi_scan
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import inherited_venv, json_lines, private_notes, service_distribution, storage_locations
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._git import command as git
lazy from agent_toolkit._atk import usage_control
lazy from agent_toolkit._atk.loop import lane_presence

_QUERY_SECONDS = 180.0
_ALERTS_SECONDS = 1200.0
_PUBLICATION_ISSUES = frozenset({"publication_pending"})
"""`atk status`の要対応のうち、`queue`でなく`publication`が確かめるもの。  pyfltr: allow-comment"""
_LANE_SUBJECT = ("lane", "repo", "delete_action", "reason", "integration_phase")
"""レーンの一覧のうち、片付けの判断を変えうる項目。  pyfltr: allow-comment"""
FOLLOWUP_TITLE = "追従一覧の未適用項目を適用する"
_LEDGER_SKILLS = ("apply-followup-ledger",)
_LEDGER_ID = re.compile(r"^- 項目ID: (\S+)", re.MULTILINE)
_UPDATE_OUTPUTS = 10
"""所要時間と警告を前の回と比べるために残す、`update-dotfiles`の出力の数。  pyfltr: allow-comment"""
_WI_NAME = re.compile(r"\d{8}-\d{6}-\d{3,}\.md")
_PROJECT_ROW = re.compile(r"^\| `(~/[^`]+)` \|", re.MULTILINE)
_PROJECT_LIST = re.compile(r"^#+ プロジェクト一覧|^- `(?:[A-Za-z]:\\|~/|/)", re.MULTILINE)
"""姉妹プロジェクトの記述がある印（表の見出しか、パスの箇条書き）。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Context:
    directory: pathlib.Path
    """スーパーバイザーの記録のディレクトリ（`process-loop/supervisor`）。  pyfltr: allow-comment"""
    supervisor_id: str
    since: float
    """前回の実施の時刻。  pyfltr: allow-comment"""
    now: float
    notes: pathlib.Path

    @property
    def at(self) -> datetime.datetime:
        return datetime.datetime.fromtimestamp(self.now, datetime.UTC)


@dataclasses.dataclass
class _Report:
    """照会の出力と、オーケストレーターへ渡す理由。理由がなければ渡さない。  pyfltr: allow-comment"""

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
    """実行した更新の出力を保存し、今回と前の回の所要時間とファイルを、読む担当へ渡す形で返す。  pyfltr: allow-comment"""
    directory = context.directory / "commands"
    directory.mkdir(parents=True, exist_ok=True)
    previous = sorted(directory.glob("dotfiles-output-*.txt"), reverse=True)
    stamp = context.at.astimezone()
    path = directory / f"dotfiles-output-{stamp:%Y%m%d-%H%M%S}.txt"
    head = (
        f"{stamp:%Y-%m-%d %H:%M} 所要{result.seconds:.0f}秒、終了{result.exit_code}、"
        f"版の照合{result.versions}、候補{(result.candidate or '')[:12]}"
    )
    atomic_write(path, f"{head}\n\n{result.output}\n\n## 保存ログ（update-dotfiles logs）\n{log}\n")
    for old in previous[_UPDATE_OUTPUTS - 1 :]:
        old.unlink(missing_ok=True)
    lines = [f"今回の出力: {path}", f"- {head}", "前の回の出力（新しい順）:"]
    for item in previous[: _UPDATE_OUTPUTS - 1]:
        with item.open(encoding="utf-8") as stream:
            lines.append(f"- {stream.readline().strip()}: {item}")
    return "\n".join(lines if previous else [*lines, "- なし"])


def _dotfiles_update(context: Context) -> CommandResult:
    repo = storage_locations.home() / "dotfiles"
    if not (repo / ".git").exists():
        return CommandResult(False)
    mismatch = context.directory / "commands" / "dotfiles-mismatch"
    # 更新が成功しても稼働版が一致しない候補は、更新とサービスの再起動を繰り返さない。  # pyfltr: allow-comment
    attempted = set(mismatch.read_text(encoding="utf-8").split()) if mismatch.exists() else set()
    matched = context.directory / "commands" / "dotfiles-matched"
    applied = matched.read_text(encoding="utf-8").strip() if matched.exists() else None
    result = dotfiles_update.apply_update(repo, attempted=attempted, applied=applied)
    if result.candidate and result.candidate != applied and (result.status == "up_to_date" or result.versions == "match"):
        atomic_write(matched, result.candidate)
    if result.status == "updated" and result.versions != "match" and result.candidate:
        atomic_write(mismatch, result.candidate)
    text = f"状態: {result.status}、候補: {result.candidate or 'なし'}、理由: {result.reason}"
    if result.seconds is not None:
        return CommandResult(True, f"{text}\n\n{_save_update_output(context, result, dotfiles_update.saved_log(repo))}")
    return CommandResult(result.status == "failed" or result.selection == "error", text)


def _alerts(context: Context) -> CommandResult:
    args = ["wi", "check-alerts", "--configured-repos"]
    result = _atk(context, args, _ALERTS_SECONDS)
    report = _Report(outputs=[_output(result)])
    submitted = process_loop_alerts.submitted_ci_failures(result.stdout)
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


def _git_text(worktree: pathlib.Path, *args: str) -> str | None:
    result = git.run(list(args), cwd=worktree, capture_output=True, text=True, timeout=_QUERY_SECONDS)
    return result.stdout.strip() if result.returncode == 0 else None


def _published_refs() -> dict[str, tuple[pathlib.Path, str]]:
    """この場所が公開を担当するリポジトリの、`<リポジトリ>:<系統>`ごとの作業ツリーと系統のブランチ。  pyfltr: allow-comment

    公開担当が別の場所のリポジトリは、その場所が未公開の変更と公開を確かめる。
    """
    refs = {}
    for repo, item in publication_scope.repositories().items():
        if not publication_scope.responsible(repo):
            continue
        worktree = pathlib.Path(item["path"])
        settings = config_repositories.branch_settings(item)
        branches = settings.branches if settings is not None else [_git_text(worktree, "branch", "--show-current")]
        refs.update({f"{repo}:{branch}": (worktree, branch) for branch in branches if branch})
    return refs


def unpublished_refs() -> tuple[list[tuple[str, str]], dict[str, bool]]:
    """この場所が公開を担当する系統の、未pushのcommitがある系統と件数、および照会できない系統とupstreamの設定の有無。

    pyfltr: allow-comment
    """
    ahead_refs: list[tuple[str, str]] = []
    unknown: dict[str, bool] = {}
    for name, (worktree, branch) in _published_refs().items():
        if _git_text(worktree, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is None:
            continue
        ahead = _git_text(worktree, "rev-list", "--count", f"{branch}@{{upstream}}..{branch}")
        if ahead is None:
            unknown[name] = _git_text(worktree, "config", "--get", f"branch.{branch}.merge") is not None
        elif ahead != "0":
            ahead_refs.append((name, ahead))
    return ahead_refs, unknown


def _publication(context: Context) -> CommandResult:
    report = _Report()
    publishers = _running_publishers(context, report)
    ahead_refs, unknown = unpublished_refs()
    report.reasons += [f"{name}の未公開の変更を照会できない" for name in unknown]
    failed = bool(report.reasons)
    published = _published_refs()
    refs = {name: published[name] for name, _ in ahead_refs if not publication_workers.covers(publishers, published[name][0])}
    unpublished = [f"{name} {ahead}件" for name, ahead in ahead_refs if name in refs]
    if unpublished:
        report.reasons.append(f"未公開の変更があるのに公開の担当がいない: {'、'.join(unpublished)}")
    records = boot_state.publication_records(context.directory.parent)
    unfinished = [path for path in records if not publication_workers.holds(publishers, path)]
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
    # 公開の記録の本文は、オーケストレーターが判断を書き足すたびに変わるため、比べる対象に入れない。  # pyfltr: allow-comment
    subject = {
        "publishers": sorted(str(publisher.cwd) for publisher in publishers),
        "unpublished": sorted(unpublished),
        # 点検の間に公開が済んで同じ件数の別の変更が入っても、変化と分かるようにする。  # pyfltr: allow-comment
        "heads": {name: _git_text(worktree, "rev-parse", f"refs/heads/{branch}") for name, (worktree, branch) in refs.items()},
        "unfinished": sorted(map(str, unfinished)),
        "lanes": sorted([str(row.get(name)) for name in _LANE_SUBJECT] for row in left),
    }
    return dataclasses.replace(result, subject=json.dumps(subject, ensure_ascii=False))


def _cooldowns(entries: list[entry_index.IndexedEntry], context: Context) -> tuple[list[str], list[str]]:
    """前回の実施の後に期限を迎えた項目と、根拠も再確認の回数もない冷却期限の項目。  pyfltr: allow-comment"""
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
            expired.append(row.path.name)
        elif until > context.now and not any(
            row.metadata.get(key) for key in (wi_constants.WI_COOLDOWN_REASON_KEY, wi_constants.WI_COOLDOWN_RECHECK_KEY)
        ):
            unfounded.append(row.path.name)
    return expired, unfounded


def _review_audits(context: Context, report: _Report) -> None:
    for repo in publication_scope.repositories():
        if not publication_scope.responsible(repo):
            continue
        host, _, name = repo.partition("/")
        if host != "github.com":
            continue
        args = ["review-audit", "pending", f"--repo={name}"]
        result = _atk(context, args)
        if result.returncode:
            report.reasons.append(_failure(args, result))
        elif count := sum(children.json_output(result)["counts"].values()):
            report.reasons.append(f"{name}のCopilotとDependabotの報告が{count}件ある")
            report.outputs.append(_output(result))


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


def _allocation_review_issue(report: _Report) -> None:
    """見直しが2回以上続けて失敗した時（3回で止まる前を含む）に、原因をオーケストレーターへ届ける。  pyfltr: allow-comment"""
    try:
        automatic = usage_control.projection()["automatic_review"]
    except ValueError, OSError:
        return
    if (automatic["failures"] >= 2 or automatic["stopped"]) and (notice := usage_control.review_notice(before_stop=True)):
        report.reasons.append("期間配分の見直しが続けて失敗している")
        report.outputs.append(notice)


def _count_adoptions(context: Context, counts: dict[str, int | None], *, revision: str = "HEAD") -> int | None:
    """直近3時間の採用件数と内訳を、参考値として伝言へ渡す。  pyfltr: allow-comment"""
    window = snapshot.regular_adoptions(context.notes, context.now, revision=revision)
    counts["処理量"] = None if window is None else window["adopted_regular"]
    if window is not None:
        counts.update(window["kinds"] or {})
        counts["観測時刻"] = int(context.now)
    return counts["処理量"]


def _queue(context: Context) -> CommandResult:
    report = _Report()
    _allocation_review_issue(report)
    counts: dict[str, int | None] = {}
    args = ["wi", "reconcile-remote"]
    if (remote := _atk(context, args, _ALERTS_SECONDS)).returncode:
        report.reasons.append(_failure(args, remote))
    args = ["status", "--pull", "--json"]
    status = _atk(context, args)
    local_reference = None
    if status.returncode:
        _queue_status_failure(report, args, status)
    else:
        observed = children.json_output(status)
        repositories = observed.get("repositories", [])
        for row in repositories:
            suffix = f":{row['target']}" if len(repositories) > 1 else ""
            lanes = row.get("lanes") or {}
            counts["使用中" + suffix] = lanes.get("used")
            counts["上限" + suffix] = lanes.get("limit")
            counts["未割当" + suffix] = (row.get("divisions") or {}).get(listing_candidates.UNASSIGNED)
        freshness = observed.get("freshness") or {}
        if freshness.get("wi_queue") == WI_QUEUE_LOCAL_LOCK_DEFERRED:
            local_reference = {
                "wi_queue_revision": freshness.get("wi_queue_revision"),
                "wi_fetch_at": freshness.get("wi_fetch_at"),
                "wi_queue_lock": freshness.get("wi_queue_lock"),
                "repositories": [
                    {"target": row["target"], "local_ready_inbox": row.get("local_ready_inbox", [])}
                    for row in observed["repositories"]
                ],
            }
        attention = [row for row in observed["attention"] if row["kind"] not in _PUBLICATION_ISSUES]
        counts["要対応"] = len(attention)
        counts["観測期限"] = sum(row["kind"] == "observation_deadline" for row in attention)
        # 委譲の記録の不足はオーケストレーターの操作で解けず、担当の有無はレーンの登録で判定済み。  # pyfltr: allow-comment
        unconfirmed = [row for row in observed["unconfirmed"] if row.get("source") != "sessions"]
        for label, rows in (("要対応", attention), ("未確認", unconfirmed)):
            if rows:
                report.reasons.append(f"atk statusの{label}が{len(rows)}件ある")
                report.outputs += [json.dumps(row, ensure_ascii=False) for row in rows]
    if local_reference is not None:
        revision = local_reference["wi_queue_revision"]
        actual = counts["処理量"] = None
        if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
            actual = _count_adoptions(context, counts, revision=revision)
        shown = "未確認" if actual is None else f"{actual}件"
        report.outputs.append(f"3時間の非マージ採用 {shown}")
        state = state_file.read(context.directory)
        report.outputs.append(merge_wait.previous_line(None if state is None else state.get("merge_wait"), context.now))
        report.outputs.append("WIキューの参考値（ローカル確定記録）: " + json.dumps(local_reference, ensure_ascii=False))
        return dataclasses.replace(report.result(), queue_counts=counts)
    entries = snapshot.scan_entries(context.notes)
    ready: set[str] = set()
    queue = snapshot.scan_queue(context.notes, context.now, entries, actionable=ready)
    rows, incomplete = lane_presence.resources()
    report.reasons.extend(lane_presence.from_queue(entries, ready, unknown=queue is None or incomplete, rows=rows)[1])
    observed_at = time.time()
    if entries is None or queue is None or queue["unassigned"] is None:
        report.reasons.append("キューかレーンの登録を読めない")
        return dataclasses.replace(report.result(), queue_counts=counts)
    if answered := queue["unassigned"]["回答済みUWI"]["count"]:
        report.reasons.append(f"未割当の回答済みUWIが{answered}件ある")
    if high := lane_presence.unattended(entries, queue["high"], rows):
        report.reasons.append(f"着手できるのに担当が動いていないpriority: highのWIが{len(high)}件ある: {'、'.join(high)}")
    for label, names in zip(("期限を迎えた項目", "根拠のない冷却期限"), _cooldowns(entries, context), strict=True):
        if names:
            report.reasons.append(f"{label}が{len(names)}件ある: {'、'.join(names)}")
    for kind in ("通常", "マージ用"):
        counts[f"未割当{kind}"] = queue["unassigned"].get(kind, {}).get("count")
    _count_adoptions(context, counts)
    startable = (listing_candidates.UNASSIGNED, listing_candidates.TOGETHER)
    if not any(row["divisions"][name] for row in queue["repositories"] or [] for name in startable):
        _review_audits(context, report)
    confirmed = not (status.returncode or remote.returncode)
    observed = queue.get("merge_wait_entries") if confirmed else None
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
    if report.reasons:
        merge_line = snapshot.merge_wait_line(queue, state, observed_at, observed=observed is not None)
        report.outputs += snapshot.queue_lines(context.directory, queue, entries, merge_line)
    result = dataclasses.replace(report.result(urgent=bool(high)), queue_counts=counts, neglect=idle)
    return dataclasses.replace(result, merge_wait={"at": observed_at, "entries": observed}) if observed is not None else result


def _happened(context: Context, since: float) -> str | None:
    """`since`の後に、採用・公開・着手・停止のどれかがあればその種類。確かめられなければその旨。

    採用と公開は全部の場所の分を公開担当の場所だけが数え、着手と停止はこの場所の分だけを数える。  pyfltr: allow-comment
    """
    if publication_scope.publishing_place():
        history = snapshot.history(context.notes, context.now)
        if history is None:
            return "採用の履歴を読めない"
        if any(stamp > since for stamp in history[1].values()):
            return "採用"
    here = place.current()
    holders = lease.statuses(context.notes, now=context.at, observer=lease.observer()).values()
    if any(holder.acquired.timestamp() > since and holder.place.same(here) for holder, _ in holders):
        return "着手"
    for worktree, branch in _published_refs().values():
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
    since = max(previous[0]["at"], previous[0].get("checked_at") or 0)
    if happened := _happened(context, since):
        return CommandResult(True, f"前回の報告の後の変化: {happened}")
    report_history.touch(context.directory, int(context.now))
    return CommandResult(False)


def _operations(context: Context) -> CommandResult:
    args = ["ops", "check"]
    result = _atk(context, args)
    report = _Report(outputs=[_output(result)])
    if result.returncode:
        report.reasons.append("観測元の照会に失敗した")
    try:
        rows = json.loads(result.stdout)
    except ValueError:
        rows = []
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
    """追従AWIが別に届く姉妹プロジェクトの作業ツリー。  pyfltr: allow-comment

    姉妹プロジェクトの記述がないホストでは空とし、記述があるのに作業ツリーを読めなければ例外にする。
    """
    text = (home / ".claude/rules/myprojects.md").read_text(encoding="utf-8")
    rows = _PROJECT_ROW.findall(text)
    if not rows and _PROJECT_LIST.search(text):
        raise ValueError("myprojects.mdの姉妹プロジェクトの作業ツリーを読めず、姉妹プロジェクトを除けない")
    return {(home / row.removeprefix("~/")).resolve() for row in rows}


def _unchecked(ids: list[str], record: Mapping[str, Any], today: str, answered: Callable[[str], bool]) -> list[str]:
    """未記録の項目と、保留の再確認日を過ぎたか質問のUWIに回答があった項目。  pyfltr: allow-comment"""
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
        "`~/.claude/skills/apply-followup-ledger/references/followup-procedure.md`に従い、次の項目の適用の要否を判定し、"
        f"当てはまる項目を適用して検証する。反映先は`{repo}`とする。\n\n{listed}\n\n"
        "一覧は`~/.claude/skills/apply-followup-ledger/references/`にある`followup-ledger-`で始まるファイルである。\n\n"
        "## 調査結果と判断根拠\n\n場所の間で共有する確認記録に、上の項目の判定がないか、再確認の時期を迎えた。\n\n"
        "## 完成条件\n\n上の全項目の判定が同手順の確認記録に保存され、適用した項目の検証が成功している。\n"
    )


def _share_followup_records(notes: pathlib.Path, legacy: pathlib.Path, report: _Report) -> set[str]:
    """共有の受付と同じprivate-notesを取得し、手元の旧い確認記録にだけある項目と確認日が新しい項目を共有の記録へ移す。

    手元の旧い記録は変えない。読めない記録は共有の記録へ混ぜず、理由を示してファイル名を返す。  pyfltr: allow-comment
    """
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
            for path in sorted((home / ".claude/skills" / skill / "references").glob("followup-ledger-*.md"))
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


COMMANDS: dict[str, Callable[[Context], CommandResult]] = {
    "dotfiles-update": _dotfiles_update,
    "alerts": _alerts,
    "publication": _publication,
    "queue": _queue,
    "report": _report,
    "operations": _operations,
    "glatasks": _glatasks,
    "followup": _followup,
}


def execute(key: str, context: Context) -> CommandResult:
    """仕事を終わりまで進める。想定外の失敗も、オーケストレーターへ渡す結果にする。  pyfltr: allow-comment"""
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
    # 起動のために足した配布rootの`PYTHONPATH`を戻し、更新などの子に今の版を読ませない。  # pyfltr: allow-comment
    inherited_venv.strip_inherited_venv(os.environ)
    # 結果と標準エラーは`commands/`のファイルへそのまま残るため、外部の出力が含む秘匿値をここで伏せる。  # pyfltr: allow-comment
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
