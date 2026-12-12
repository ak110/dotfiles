"""変更を書いたモデルごとに、commitの追加行と、その後のfixに書き換えられた割合を数える。  pyfltr: allow-comment

週次のメタ分析でモデル・effortの選び直しと、要求外の追加の点検の効果を判断する材料にする読み取り専用の集計であり、
閾値の判定や警告は持たない。commitの識別子と本文は出力せず、件数と割合だけを返す。
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import dataclasses
import datetime
import json
import pathlib
import re
import statistics
import sys
from typing import Any

from agent_toolkit._common import background_priority
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._git import command as _git_command

DEFAULT_PATHS = ("agent-toolkit", "agent-basics")
NO_TRAILER = "記録なし"
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? ")
_BLAME_HEADER = re.compile(r"^([0-9a-f]{40}) \d+ \d+", re.MULTILINE)
_FIELD = "\x1f"
_RECORD = "\x1e"
# git blameはfixごとに独立しており、プロセスの起動待ちが大半を占めるため並行させる。  # pyfltr: allow-comment
_WORKERS = 8


@dataclasses.dataclass(frozen=True)
class _Commit:
    oid: str
    time: int
    subject: str
    model: str


def _git(repository: pathlib.Path, *arguments: str) -> str:
    completed = _git_command.run(["-C", str(repository), *arguments], capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or f"git {arguments[0]} exit {completed.returncode}")
    return completed.stdout


def model_name(trailers: str) -> str:
    first = trailers.split(";")[0].strip()
    if not first:
        return NO_TRAILER
    name = first.split("<", 1)[0].split(" / ", 1)[0].strip()
    return name or NO_TRAILER


def _commits(repository: pathlib.Path, since: int, until: int, paths: list[str]) -> list[_Commit]:
    output = _git(
        repository,
        "log",
        "--no-merges",
        f"--since=@{since}",
        f"--until=@{until}",
        f"--format=%H{_FIELD}%ct{_FIELD}%s{_FIELD}%(trailers:key=Co-Authored-By,valueonly,separator=;){_RECORD}",
        "HEAD",
        "--",
        *paths,
    )
    commits = []
    for record in output.split(_RECORD):
        fields = record.strip("\n").split(_FIELD)
        if len(fields) < 4:
            continue
        oid, time, subject, trailers = fields[:4]
        commits.append(_Commit(oid, int(time), subject, model_name(trailers)))
    return commits


def _added_lines(repository: pathlib.Path, commit: _Commit, paths: list[str]) -> int:
    output = _git(repository, "show", "--numstat", "--format=", commit.oid, "--", *paths)
    return sum(int(line.split()[0]) for line in output.splitlines() if line.split() and line.split()[0].isdigit())


def _rewritten_authors(repository: pathlib.Path, fix: _Commit, paths: list[str]) -> set[str]:
    diff = _git(
        repository,
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-renames",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "-U0",
        f"{fix.oid}^",
        fix.oid,
        "--",
        *paths,
    )
    ranges: dict[str, list[str]] = collections.defaultdict(list)
    current: str | None = None
    for line in diff.splitlines():
        if line.startswith("--- "):
            current = line[6:] if line.startswith("--- a/") else None
            continue
        match = _HUNK.match(line)
        if match is None or current is None:
            continue
        start = int(match.group(1))
        count = int(match.group(2) or 1)
        if count > 0:
            ranges[current].extend(("-L", f"{start},{start + count - 1}"))
    authors: set[str] = set()
    for path, options in ranges.items():
        blame = _git(repository, "blame", "--porcelain", *options, f"{fix.oid}^", "--", path)
        authors.update(_BLAME_HEADER.findall(blame))
    return authors


def collect(
    repository: pathlib.Path,
    since: datetime.datetime,
    until: datetime.datetime,
    *,
    paths: list[str],
    window: datetime.timedelta,
    min_age: datetime.timedelta,
    now: datetime.datetime,
) -> dict[str, Any]:
    since_ts = int(since.timestamp())
    until_ts = int(until.timestamp())
    window_s = int(window.total_seconds())
    min_age_s = int(min_age.total_seconds())
    observed_limit = int(now.timestamp()) - window_s
    population = _commits(repository, since_ts, until_ts, paths)
    observed = {commit.oid: commit for commit in population if commit.time <= observed_limit}
    unobserved = len(population) - len(observed)
    fixes = [
        commit
        for commit in _commits(repository, since_ts, min(until_ts + window_s, int(now.timestamp())), paths)
        if commit.subject.startswith("fix")
    ]
    rewritten: set[str] = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=_WORKERS) as executor:
        blamed = list(executor.map(lambda fix: (fix, _rewritten_authors(repository, fix, paths)), fixes))
    for fix, authors in blamed:
        for oid in authors:
            target = observed.get(oid)
            if target is not None and min_age_s <= fix.time - target.time <= window_s:
                rewritten.add(oid)
    by_model: dict[str, list[_Commit]] = collections.defaultdict(list)
    for commit in observed.values():
        by_model[commit.model].append(commit)
    models = []
    for model, commits in sorted(by_model.items(), key=lambda item: (-len(item[1]), item[0])):
        reworked = sum(commit.oid in rewritten for commit in commits)
        models.append(
            {
                "model": model,
                "commits": len(commits),
                "median_added_lines": statistics.median(_added_lines(repository, commit, paths) for commit in commits),
                "reworked_commits": reworked,
                "rework_ratio": round(reworked / len(commits), 3),
            }
        )
    return {
        "since": since.astimezone().isoformat(),
        "until": until.astimezone().isoformat(),
        "paths": paths,
        "window_days": window.total_seconds() / 86400,
        "min_age_hours": min_age.total_seconds() / 3600,
        "commits": len(observed),
        "excluded_unobserved_commits": unobserved,
        "fix_commits_examined": len(fixes),
        "models": models,
    }


def _parse_time(value: str) -> datetime.datetime:
    parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "期間内の非merge commitを、最初のCo-Authored-By trailerのモデル別に数え、"
            "追加行の中央値と、観測期間内にfixで書き換えられたcommitの割合をJSONで標準出力へ書く。"
            "観測期間を経ていないcommitは数えず、件数だけを示す。"
        )
    )
    parser.add_argument(
        "--repo",
        type=pathlib.Path,
        metavar="DIR",
        default=pathlib.Path.cwd(),
        help="対象リポジトリ（省略時は現在のディレクトリ）",
    )
    parser.add_argument("--since", required=True, help="期間の開始。ISO 8601。日付だけならローカル0時")
    parser.add_argument("--until", required=True, help="期間の終了。ISO 8601。日付だけならローカル0時")
    parser.add_argument(
        "--path", action="append", dest="paths", help="対象パス。複数指定可。省略時はagent-toolkitとagent-basics"
    )
    parser.add_argument("--window-days", type=float, default=7.0, help="fixによる書き換えを数える観測期間の日数（既定7）")
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=3.0,
        help="同じ作業内のレビュー対応を除くため、書かれてからこの時間未満の書き換えを数えない（既定3）",
    )
    args = parser.parse_args(argv)
    try:
        since = _parse_time(args.since)
        until = _parse_time(args.until)
    except ValueError as error:
        _next_action.report_failure(
            f"失敗: 日時を解釈できない: {error}", next_action="--sinceと--untilをISO 8601で指定して再実行する"
        )
        return 2
    if until <= since:
        _next_action.report_failure("失敗: --untilが--since以前である", next_action="期間の終了を開始より後にして再実行する")
        return 2
    try:
        result = collect(
            args.repo,
            since,
            until,
            paths=args.paths or list(DEFAULT_PATHS),
            window=datetime.timedelta(days=args.window_days),
            min_age=datetime.timedelta(hours=args.min_age_hours),
            now=datetime.datetime.now().astimezone(),
        )
    except RuntimeError as error:
        _next_action.report_failure(f"失敗: {error}", next_action="--repoが対象リポジトリを指していることを確かめて再実行する")
        return 1
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    background_priority.lower_for_direct_run(__file__)
    sys.exit(main())
