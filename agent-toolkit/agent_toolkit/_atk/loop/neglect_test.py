from __future__ import annotations

import datetime
import json
import pathlib
from collections.abc import Sequence

import pytest

from agent_toolkit._atk import config_usage_view, place
from agent_toolkit._atk.loop import neglect, snapshot
from agent_toolkit._atk.loop_state import publication_scope, state_file
from agent_toolkit._atk.wi import assignments, lease
from agent_toolkit._testing.process_loop_snapshot_support import configure_repository, git, write_wi
from agent_toolkit._testing.wi_entry_files import with_observation

_A = "20261217-090000-001.md"
_HALF = 1800.0


def _run(states: Sequence[bool | None], *, names: list[list[str]] | None = None, step: float = _HALF) -> neglect.Summary:
    history = None
    for index, startable in enumerate(states):
        present = [_A] if names is None else names[index]
        history = neglect.advance(history, {"at": 100 + index * step, "startable": startable, "names": present})
    assert history is not None
    return neglect.summarize(json.loads(json.dumps(history)))


def test_a_wi_is_neglected_only_after_six_startable_hours() -> None:
    assert _run([True] * 12).neglected == ()
    assert _run([True] * 13).neglected == ((_A, 6 * 3600),)


def test_time_starts_over_when_a_worker_appears() -> None:
    assert _run([True] * 14, names=[[_A]] * 10 + [[]] + [[_A]] * 3).neglected == ()


def test_quota_waits_are_shown_apart_and_count_from_the_release() -> None:
    waiting = _run([False] * 20)
    assert waiting.neglected == () and (waiting.waiting, waiting.longest_wait) == (1, 19 * 1800)
    assert neglect.line(waiting) == "6時間以上放置されたWI: 0件、枠待ち 1件、最長 9.5時間"
    assert _run([False] * 20 + [True] * 12).neglected == ()
    released = _run([False] * 20 + [True] * 13)
    assert released.neglected == ((_A, 6 * 3600),) and released.waiting == 0
    assert neglect.line(released) == f"6時間以上放置されたWI: 1件（{_A}（6.0時間））"


def test_unknown_and_unobserved_periods_are_not_counted() -> None:
    unknown = _run([None] * 20)
    assert unknown.neglected == () and unknown.waiting == 0 and "判定できず" in neglect.line(unknown)
    assert _run([True] * 13, step=2 * 3600).neglected == (), "停止していた間は始められたとは言えない"
    past = neglect.advance(None, {"at": 100, "startable": True, "names": [_A]})
    assert neglect.advance(past, {"at": 50, "startable": True, "names": [_A]})["entries"][_A]["idle"] == 0
    assert neglect.line(None) == "6時間以上放置されたWI: 未確認"


def test_json_view_keeps_the_summary() -> None:
    for states in ([True] * 13, [False] * 3):
        summary = _run(states)
        assert neglect.from_json(neglect.as_json(summary)) == summary
    assert neglect.from_json(neglect.as_json(None)) is None


def _owner(host: str, kind: str) -> str:
    acquired = datetime.datetime(2026, 12, 7, tzinfo=datetime.UTC)
    return f"{lease.KEY}: {json.dumps(lease.Owner('a' * 16, host, lease.Kind(kind), 'gone', None, acquired).to_frontmatter())}"


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    configure_repository(tmp_path, monkeypatch)
    monkeypatch.setattr(assignments, "lane_wis", dict)
    monkeypatch.setattr(config_usage_view, "startable", lambda _stage: True)
    notes = tmp_path / "private-notes"
    rows = {
        "waiting": "state: inbox",
        "low": "state: inbox\npriority: low",
        "held": "state: hold",
        "cooling": "state: inbox\ncooldown_until: '2027-12-01T00:00:00+00:00'",
        "merge": "state: inbox\nmerge_branch: feat/x",
        "blocked": "state: inbox\ndepends_on: [20261207-010000-003.md]",
        "circe-stopped": f"state: processing\n{_owner('circe', 'process_loop')}",
        "euryale-stopped": f"state: processing\n{_owner('euryale', 'delegate')}",
        "conversation": f"state: processing\n{_owner('euryale', 'conversation')}",
        "observing": f"state: processing\n{_owner('euryale', 'process_loop')}",
    }
    for index, (label, tail) in enumerate(rows.items(), 1):
        path = notes / "2026" / "12" / f"20261207-010000-{index:03}.md"
        write_wi(path, frontmatter=f"target_repo: github.com/ak110/dotfiles\ntype: awi\n{tail}", body=f"# {label}")
        if label == "observing":
            path.write_text(with_observation(path.read_text(encoding="utf-8")), encoding="utf-8")
    git(notes, "init", "-b", "main")
    git(notes, "add", ".")
    git(notes, "commit", "-m", "chore: start")
    return notes


@pytest.mark.parametrize(
    ("host", "publisher", "expected"),
    [("circe", True, {"waiting", "circe-stopped"}), ("euryale", False, {"euryale-stopped"})],
)
def test_each_place_reports_its_own_unattended_work_once(
    notes: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    publisher: bool,
    expected: set[str],
) -> None:
    """未着手は公開担当の場所が、処理中は持つ場所が数え、同じWIを両方から知らせない。  pyfltr: allow-comment"""
    now = 1_796_640_000.0
    monkeypatch.setattr(place, "current", lambda: place.Place(host))
    monkeypatch.setattr(publication_scope, "responsible", lambda _repo: publisher)
    directory = tmp_path / "supervisor"
    directory.mkdir()
    entries = snapshot.scan_entries(notes)
    queue = snapshot.scan_queue(notes, now, entries)
    observation = snapshot.observe_neglect(directory, entries, queue, [], now)
    assert entries is not None and observation is not None
    titles = {row.path.name: row.path.read_text(encoding="utf-8").rsplit("# ", 1)[1].split()[0] for row in entries}
    assert {titles[name] for name in observation["names"]} == expected

    history = {"at": now - 1800, "startable": True, "entries": {n: {"idle": 20_000.0, "quota": 0.0} for n in titles}}
    (directory / state_file.NAME).write_text(json.dumps({"neglect": history}), encoding="utf-8")
    text = snapshot.format_text(snapshot.collect(directory, notes, now=now))
    assert f"6時間以上放置されたWI: {len(expected)}件（" in text and "目標" not in text
