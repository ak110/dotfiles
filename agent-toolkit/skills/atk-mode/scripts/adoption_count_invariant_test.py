from __future__ import annotations

import collections
import datetime
import os
import pathlib
from typing import Any

import pytest
from agent_toolkit._atk import review_quality_sources
from agent_toolkit._atk.loop import snapshot
from agent_toolkit._testing import git_repository as git
from cost_metrics import _new_week, _queue_metrics
from efficiency_metrics import metrics as efficiency
from weekly_metrics import work_items
from wi_stage_costs import processed_wis

_ORDINARY = "20261215-000000-001.md"
_HANDED_OFF = "20261215-000000-002.md"
_SOLO = "20261215-000000-003.md"
_ORIGIN = "20261215-000000-004.md"
_BUNDLE = "20261215-000000-005.md"
_CHECK = "20261215-000000-006.md"
_FOLLOWER = "20261215-000000-007.md"


@pytest.mark.usefixtures("leaf_git_commands")
def test_every_report_counts_the_same_adoptions(tmp_path: pathlib.Path) -> None:
    """通常・引き渡し・単発の実装を数え、期間の前に採用した元を持つ代表と、公開後の確認を数えない。  pyfltr: allow-comment"""
    until = datetime.datetime(2026, 12, 16, tzinfo=datetime.UTC)
    since = until - datetime.timedelta(hours=3)
    notes = git.init_repository(tmp_path / "notes")
    (notes / "2026/12").mkdir(parents=True)
    for minutes, name, extra in (
        (-60, _ORIGIN, f"depends_on:\n- {_BUNDLE}"),
        (10, _ORDINARY, ""),
        (20, _HANDED_OFF, "source: process-loop\nmerge_branch: handoff/lane-01"),
        (30, _SOLO, "source: implement\nmerge_branch: fix/solo"),
        (40, _BUNDLE, "source: implement\nmerge_branch: fix/bundle"),
        (50, _CHECK, f"observes: {_ORDINARY}"),
        (60, _FOLLOWER, f"depends_on:\n- {_SOLO}\n- {_HANDED_OFF}"),
    ):
        at = (since + datetime.timedelta(minutes=minutes)).isoformat()
        (notes / "2026/12" / name).write_text(
            f"---\ntarget_repo: github.com/example/repo\ntype: awi\nstate: adopted\nkind: bug\nadopted_at: '{at}'\n{extra}\n"
            f"---\n# 件名\n\n## 処理結果\n\n- 採否: adopted\n- 処理日時: {at}\n",
            encoding="utf-8",
        )
        env = {**os.environ, "GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at}
        git.commit_all(notes, f"chore: process {name} (adopted)", env=env)

    expected = {_ORDINARY, _HANDED_OFF, _SOLO, _FOLLOWER}
    assert review_quality_sources.adoptions(notes, since, until) == expected
    window = snapshot.regular_adoptions(notes, until.timestamp())
    assert window is not None and (window["adopted_regular"], window["adopted"]) == (len(expected), 6)

    processed = processed_wis(notes, since, until)
    assert {wi["name"] for wi in processed if wi["counted"] and since <= wi["at"] < until} == expected
    assert next(wi for wi in processed if wi["name"] == _BUNDLE)["merge"], "取り込みの費用を分けるために残す"

    weeks: dict[str, dict[str, Any]] = collections.defaultdict(lambda: _new_week(""))
    _queue_metrics(notes, weeks, since, until)
    assert {
        "週次": work_items(notes, (since - datetime.timedelta(hours=3), since, until))[1]["採用AWI"],
        "効率": efficiency(notes, tmp_path / "missing", since, until)["adopted"]["bug"],
        "費用": sum(week["adopted_awi_count"] for week in weeks.values()),
    } == dict.fromkeys(("週次", "効率", "費用"), len(expected))
