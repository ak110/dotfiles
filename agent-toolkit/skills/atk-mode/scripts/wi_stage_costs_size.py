"""採用した変更の大きさと、大きさ別の不備の率を週ごとに並べる。

変更が大きいほど不備が付きやすく、大きな変更が多い週の率の悪化を、作業の質の低下と取り違えるためである。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import datetime
import pathlib
import re
import subprocess
from typing import Any

from agent_toolkit._atk import config_settings
from agent_toolkit._git import command as git_command
from wi_stage_costs_daily import start_of
from wi_stage_costs_quality import TRACKED_DAYS, defect_rates, ordinary_adoptions, read_defects

LARGE_LINES = 600
"""2026年11月末からの4週で、これを超える変更の不備の率は29%、ほかは10〜12%だった。 pyfltr: allow-comment(判断の理由)"""
_LEAD = datetime.timedelta(days=30)
"""採用より先に作られたコミットもさかのぼって読む長さ。 pyfltr: allow-comment(判断の理由)"""
_BRANCHES = ("refs/remotes/origin/develop", "refs/remotes/origin/master", "refs/remotes/origin/main")
_UNCOUNTED = re.compile(r"\.(md|txt|snap)$|lock|CHANGELOG|plugin\.json$|marketplace\.json$")
"""文書と生成物。 pyfltr: allow-comment(判断の理由)"""
_WI = re.compile(r"\d{8}-\d{6}-\d{3}\.md")


def _repositories() -> list[pathlib.Path]:
    settings = config_settings.repository_settings(check_paths=False, read_only=True)
    return [path for item in settings.values() if item.get("path") and (path := pathlib.Path(item["path"])).is_dir()]


def _git(repository: pathlib.Path, *arguments: str) -> str:
    return git_command.run(["-C", str(repository), *arguments], capture_output=True, text=True, check=True).stdout


def changed_lines(repositories: list[pathlib.Path], since: datetime.datetime) -> dict[str, float]:
    """コードと試験の増減の行数。複数のWIのコミットは等分する。 pyfltr: allow-comment(判断の理由)"""
    lines: dict[str, float] = {}
    for repository in repositories:
        refs = _git(repository, "for-each-ref", "--format=%(refname)", *_BRANCHES).split()
        if not refs:
            continue
        output = _git(
            repository,
            "log",
            *refs,
            "--no-merges",
            "--numstat",
            "--since",
            since.isoformat(),
            "--format=%x01%(trailers:key=WI,valueonly,separator=%x2C)%x02",
        )
        for commit in output.split("\x01")[1:]:
            trailer, _, stat = commit.partition("\x02")
            names = _WI.findall(trailer)
            rows = [row for line in stat.splitlines() if len(row := line.split("\t")) == 3]
            changed = sum(int(row[0]) + int(row[1]) for row in rows if row[0] != "-" and not _UNCOUNTED.search(row[2]))
            for name in names:
                lines[name] = lines.get(name, 0) + changed / len(names)
    return lines


def size_rows(
    wi_dir: pathlib.Path,
    processed: list[dict[str, Any]],
    periods: list[tuple[str, list[datetime.date]]],
    now: datetime.datetime | None = None,
) -> list[str]:
    now = now or datetime.datetime.now(datetime.UTC)
    first = min(day for _, days in periods for day in days)
    try:
        sizes = changed_lines(_repositories(), start_of(first) - _LEAD)
        defects = read_defects(wi_dir, first)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return ["", f"変更の大きさか不備の記録を読めない: {error}"]
    span = TRACKED_DAYS[0]
    lines = [
        "",
        f"| 期間 | 平日の通常の採用（大きさが分かる分） | {LARGE_LINES}行超 "
        f"| {LARGE_LINES}行超で{span}日以内に不備 | {LARGE_LINES}行以下で{span}日以内に不備 | 大きさ不明の採用 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, days in periods:
        adopted = ordinary_adoptions(wi_dir, processed, days)
        known = {name: at for name, at in adopted.items() if name in sizes}
        large = {name: at for name, at in known.items() if sizes[name] > LARGE_LINES}
        small = {name: at for name, at in known.items() if name not in large}
        share = f"（{len(large) / len(known):.1%}）" if known else ""
        rates = [defect_rates(group, defects, days, now) for group in (large, small)]
        cells = [
            f"{len(known)}",
            f"{len(large)}{share}",
            *("不明" if rate is None else rate[0][0] for rate in rates),
            f"{len(adopted) - len(known)}",
        ]
        lines.append(f"| {label} | {' | '.join(cells)} |")
    lines += [
        "",
        "大きさは、統合先のブランチにある`WI:`の行付きのコミットの、文書と生成物を除く増減の行数である。",
    ]
    return lines
