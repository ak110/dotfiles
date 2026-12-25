# PYTHON_ARGCOMPLETE_OK

import argparse
import datetime
import os
import random
import subprocess
import sys
from collections.abc import Container

lazy import holidays

from pytools._internal.cli import enable_completion


def main() -> None:
    now = datetime.datetime.now()
    parser = argparse.ArgumentParser(
        description="Justify git commits",
        usage=f"git-justify origin/develop develop '{now:%Y-%m-%d} 09:00:00' '{now:%Y-%m-%d %H:%M:%S}'",
    )
    parser.add_argument("start_commit", help="Start commit")
    parser.add_argument("end_commit", help="End commit")
    parser.add_argument("start_date", help="Start date (%%Y-%%m-%%d %%H:%%M:%%S)")
    parser.add_argument("end_date", help="End date (%%Y-%%m-%%d %%H:%%M:%%S)")
    parser.add_argument("--no-business", action="store_true", help="Ignore business time")
    enable_completion(parser)
    args = parser.parse_args()
    start_commit = args.start_commit
    end_commit = args.end_commit
    start_date = datetime.datetime.strptime(args.start_date, "%Y-%m-%d %H:%M:%S")
    end_date = datetime.datetime.strptime(args.end_date, "%Y-%m-%d %H:%M:%S")
    if start_date > end_date:
        parser.error("Start date must be earlier than end date")

    commits = _get_commits(start_commit, end_commit)
    if len(commits) == 0:
        print("No commits to justify.")
        sys.exit(0)
    dates = _adjust_dates(start_date, end_date, len(commits), args.no_business)

    for commit, date in zip(commits, dates, strict=True):
        print(f"Set {commit[:7]} to {date:%Y-%m-%d %H:%M:%S}")

    if input("Do you want to continue? [y/N]: ").lower() != "y":
        sys.exit(0)

    for commit, date in zip(commits, dates, strict=True):
        _set_commit_date(commit, date, branch=f"{start_commit}..{end_commit}")
    sys.exit(0)


def _get_commits(start_commit: str, end_commit: str) -> list[str]:
    commits = subprocess.check_output(["git", "rev-list", "--ancestry-path", f"{start_commit}..{end_commit}"]).decode().split()
    return commits


def _periods(date: datetime.date, days_off: Container[datetime.date]) -> list[tuple[datetime.datetime, datetime.datetime]]:
    if date.weekday() >= 5 or date in days_off:
        return []
    return [
        (datetime.datetime.combine(date, start), datetime.datetime.combine(date, end))
        for start, end in [
            (datetime.time(9), datetime.time(12)),
            (datetime.time(12, 45), datetime.time(18)),
        ]
    ]


def _business_span(start: datetime.datetime, end: datetime.datetime, days_off: Container[datetime.date]) -> datetime.timedelta:
    span = datetime.timedelta()
    for days in range((end.date() - start.date()).days + 1):
        for period_start, period_end in _periods(start.date() + datetime.timedelta(days=days), days_off):
            span += max(min(period_end, end) - max(period_start, start), datetime.timedelta())
    return span


def _go_back(end: datetime.datetime, span: datetime.timedelta, days_off: Container[datetime.date]) -> datetime.datetime:
    date = end.date()
    while True:
        for period_start, period_end in reversed(_periods(date, days_off)):
            if period_start >= end:
                continue
            latest = min(period_end, end)
            if latest - period_start >= span:
                return latest - span
            span -= latest - period_start
        date -= datetime.timedelta(days=1)


def _adjust_dates(
    start_date: datetime.datetime,
    end_date: datetime.datetime,
    num_commits: int,
    no_business: bool,
) -> list[datetime.datetime]:
    if num_commits == 0:
        return []
    days_off = None if no_business else holidays.country_holidays("JP")
    span = end_date - start_date if days_off is None else _business_span(start_date, end_date, days_off)
    interval_sec = span.total_seconds() / num_commits
    rand_range = int(interval_sec / 2)
    dates: list[datetime.datetime] = []
    for i in range(num_commits):
        jitter_sec = random.randrange(rand_range) if rand_range > 0 else 0
        offset_sec = int(i * interval_sec + jitter_sec)
        offset = datetime.timedelta(seconds=offset_sec)
        dates.append(end_date - offset if days_off is None else _go_back(end_date, offset, days_off))
    return dates


def _set_commit_date(commit_hash: str, new_date: datetime.datetime, branch: str) -> None:
    formatted_date = new_date.strftime("%Y-%m-%d %H:%M:%S")
    command = [
        "git",
        "filter-branch",
        "--force",
        "--env-filter",
        f'if [ "$GIT_COMMIT" = "{commit_hash}" ]; then '
        f'export GIT_AUTHOR_DATE="{formatted_date}"; '
        f'export GIT_COMMITTER_DATE="{formatted_date}"; '
        f"fi",
        "--",
        f"{branch}",
    ]
    subprocess.run(
        command,
        check=True,
        env=os.environ.copy() | {"FILTER_BRANCH_SQUELCH_WARNING": "1"},
    )


if __name__ == "__main__":
    main()
