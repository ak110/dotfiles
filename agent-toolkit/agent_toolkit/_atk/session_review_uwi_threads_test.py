from __future__ import annotations

import datetime
import json
import pathlib

from agent_toolkit._atk import session_review_uwi_threads
from agent_toolkit._atk.wi import uwi_thread


def _write_uwi(
    notes: pathlib.Path,
    filename: str,
    *,
    submitter: str,
    posts: tuple[uwi_thread.Post, ...],
    adopted_at: str | None = None,
) -> None:
    path = notes / "2026" / "12" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    thread = uwi_thread.Thread(title=f"題名-{filename}", posts=posts)
    extra = f"adopted_at: '{adopted_at}'\n" if adopted_at else ""
    front = (
        f"---\ntype: uwi\nstate: adopted\ntarget_repo: github.com/example/repo\nsubmitter_session: {submitter}\n{extra}---\n"
    )
    path.write_text(front + thread.render(), encoding="utf-8")


def test_collect_selects_multi_session_and_multi_round_uwi_threads_in_window(tmp_path: pathlib.Path) -> None:
    notes = tmp_path / "notes"
    choice = (uwi_thread.Choice("進める"),)
    _write_uwi(
        notes,
        "20261227-100000-001.md",
        submitter="sess-a",
        posts=(
            uwi_thread.Post(
                id="p1", author="agent", kind="question", at="2026-12-26T10:00:00+09:00", question="Q1", choices=choice
            ),
            uwi_thread.Post(id="p2", author="user", kind="answer", at="2026-12-27T10:00:00+09:00", body="A1"),
        ),
    )
    _write_uwi(
        notes,
        "20261227-100000-002.md",
        submitter="sess-b",
        posts=(
            uwi_thread.Post(
                id="q1", author="agent", kind="question", at="2026-12-27T09:00:00+09:00", question="Q2-1", choices=choice
            ),
            uwi_thread.Post(id="q2", author="user", kind="answer", at="2026-12-27T09:05:00+09:00", body="A2-1"),
            uwi_thread.Post(id="q3", author="agent", kind="reply", at="2026-12-27T09:10:00+09:00", body="R2"),
            uwi_thread.Post(id="q4", author="user", kind="answer", at="2026-12-27T09:15:00+09:00", body="A2-2"),
        ),
    )
    _write_uwi(
        notes,
        "20261227-100000-003.md",
        submitter="sess-c",
        posts=(
            uwi_thread.Post(
                id="s1", author="agent", kind="question", at="2026-12-27T09:00:00+09:00", question="Q3", choices=choice
            ),
            uwi_thread.Post(id="s2", author="user", kind="answer", at="2026-12-27T09:05:00+09:00", body="A3"),
        ),
    )
    _write_uwi(
        notes,
        "20261201-100000-004.md",
        submitter="sess-d",
        posts=(
            uwi_thread.Post(
                id="o1", author="agent", kind="question", at="2026-12-01T09:00:00+09:00", question="Q4", choices=choice
            ),
            uwi_thread.Post(id="o2", author="user", kind="answer", at="2026-12-01T09:05:00+09:00", body="A4-1"),
            uwi_thread.Post(id="o3", author="user", kind="answer", at="2026-12-01T09:10:00+09:00", body="A4-2"),
        ),
        adopted_at="2026-12-01T09:20:00+09:00",
    )

    bundle = tmp_path / "work" / "bundle"
    bundle.mkdir(parents=True)
    (bundle / "candidates.jsonl").write_text(json.dumps({"wi_file": "20261227-100000-001.md"}) + "\n", encoding="utf-8")
    prepared = [{"session_id": "sess-reply", "candidates_path": str(tmp_path / "work" / "candidates.md")}]

    since = datetime.datetime(2026, 12, 20, 0, 0, tzinfo=datetime.UTC)
    until = datetime.datetime(2026, 12, 28, 0, 0, tzinfo=datetime.UTC)
    items = session_review_uwi_threads.collect(notes, since=since, until=until, prepared=prepared)

    assert [item["wi_file"] for item in items] == ["20261227-100000-001.md", "20261227-100000-002.md"]
    assert items[0]["sessions"] == ["sess-a", "sess-reply"]
    assert "Q1" in items[0]["transcript"] and "A1" in items[0]["transcript"]
    assert items[1]["rounds"] == 2
    assert "A2-1" in items[1]["transcript"] and "R2" in items[1]["transcript"] and "A2-2" in items[1]["transcript"]
