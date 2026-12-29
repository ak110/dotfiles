from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import commands, resume_waits, session_listing, shared_layout
from agent_toolkit._common import process_identity, session_activity, state_paths
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing.agents_server_commands_support import _human_environment, _write_root_sessions


@pytest.mark.usefixtures("session_environment")
def test_agents_list_shows_status_line_right_of_session_id(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _human_environment(monkeypatch)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])

    line = next(line for line in capsys.readouterr().out.splitlines() if "session-1" in line)
    assert line.startswith("└─ session-1  ")
    positions = [
        line.index(fragment)
        for fragment in ("session-1", "調査レーン (codex:model/medium:unknown)", "Bash: git status", " · idle(")
    ]
    assert positions == sorted(positions)
    assert re.search(r" · idle\(\d+s\)$", line.rstrip())


def test_human_tree_keeps_session_id_and_shortens_description_on_narrow_terminal() -> None:
    now = datetime.datetime(2026, 9, 13, 0, 5, tzinfo=datetime.UTC)
    session: session_listing.ListingRow = {
        "result_available": False,
        "session_id": "01a10606-6bb6-78e1-88cb-daaa70c15281",
        "status": "running",
        "label": "r01-add-wi",
        "engine": "codex",
        "model": "gpt-6-sol",
        "effort": "medium",
        "last_action": "Bash: " + "長い説明" * 20,
        "started_at": "2026-09-13T00:00:00+00:00",
    }

    output = commands._human_tree([("root-a", [session])], columns=100, now=now)

    line = output.splitlines()[1]
    assert "01a10606-6bb6-78e1-88cb-daaa70c15281" in line
    assert commands._display_width(line) <= 100
    assert "…" in line
    assert line.endswith("5m0s · running")


def test_human_tree_leaves_description_width_on_narrow_terminal() -> None:
    now = datetime.datetime(2026, 9, 13, 0, 30, tzinfo=datetime.UTC)
    parent_id = "272b7915-54c1-4060-8a76-230591c9e1bd"
    base: dict[str, Any] = {
        "status": "running",
        "engine": "claude",
        "model": "opus[1m]",
        "effort": "high",
        "last_action": "Bash: cd /home/user/project && uv run --frozen pyfltr run agent-toolkit/agent_toolkit",
        "started_at": "2026-09-13T00:11:26+00:00",
    }
    sessions: list[session_listing.ListingRow] = [
        {**base, "result_available": False, "session_id": parent_id, "label": "lane-01-exec"},
        {
            **base,
            "result_available": False,
            "session_id": "9ccd12ff-c38a-48fa-a762-8316adc49bd5",
            "label": "lane01-gA",
            "owner_status_file": f"{parent_id}.json",
        },
    ]

    lines = commands._human_tree([("root-a", sessions)], columns=100, now=now).splitlines()

    for line in lines[1:]:
        assert commands._display_width(line) <= 100
        description = line[line.index("Bash: ") : line.index("18m34s · running")].rstrip()
        assert commands._display_width(description) >= commands._MIN_DESCRIPTION_WIDTH


def test_human_tree_prefers_usage_limit_and_api_retry_over_progress() -> None:
    now = datetime.datetime(2026, 9, 13, 1, 0, tzinfo=datetime.UTC)
    base: dict[str, Any] = {
        "status": "running",
        "label": "lane",
        "engine": "claude",
        "model": "opus",
        "last_action": "Bash: 実行中",
    }
    sessions: list[session_listing.ListingRow] = [
        {
            **base,
            "result_available": False,
            "session_id": "limit",
            "started_at": "2026-09-13T00:00:00+00:00",
            **{
                "api_error": {
                    "type": resume_waits.USAGE_LIMIT_ERROR_TYPE,
                    "http_status": 429,
                    "first_at": "2026-09-13T00:30:00+00:00",
                    "count": 1,
                    "limit_type": "five_hour",
                    "resets_at": "2026-09-13T02:00:00+00:00",
                }
            },
        },
        {
            **base,
            "result_available": False,
            "session_id": "retry",
            "started_at": "2026-09-13T00:00:01+00:00",
            **{"api_error": {"type": "overloaded", "http_status": 529, "first_at": "2026-09-13T00:59:00+00:00", "count": 3}},
        },
        {
            **base,
            "result_available": False,
            "session_id": "normal",
            "started_at": "2026-09-13T00:00:02+00:00",
            "progress": "進捗",
        },
    ]

    lines = commands._human_tree([("root-a", sessions)], columns=200, now=now).splitlines()

    limit, retry, normal = (next(line for line in lines if session_id in line) for session_id in ("limit", "retry", "normal"))
    assert "利用上限の解除待ち five_hour" in limit
    assert limit.endswith("解除まで1h0m · 30m0s")
    assert "API再試行 overloaded" in retry
    assert retry.endswith("HTTP 529 · 1m0s · 3回")
    assert "Bash: 実行中" in normal
    assert normal.endswith("59m58s · running")


@pytest.mark.parametrize("columns", [80, 90, 120])
def test_every_width_shows_the_name_and_the_usage(columns: int) -> None:
    now = datetime.datetime(2026, 9, 13, 1, tzinfo=datetime.UTC)
    base = {"started_at": "2026-09-13T00:00:00+00:00", "result_available": False, "context_tokens": 153_500}
    parent = "a2-11111111-1111-4111-8111-111111111111"
    error = {"type": "overloaded", "http_status": 529, "first_at": "2026-09-13T00:59:00+00:00", "count": 3}
    rows: list[Any] = [
        {**base, "session_id": parent, "label": "lane-52-exec", "status": "running", "context_window": 1_000_000},
        {**base, "session_id": parent[:-1] + "2", "label": "lane-52-review", "status": "running", "host_session_id": parent}
        | {"context_window": 1_000_000, "progress": "差分を読む"},
        {**base, "session_id": parent[:-1] + "3", "label": "lane-53-exec", "status": "completed", "context_window": 1_000_000}
        | {"last_action": session_listing.RELEASED_ACTION, "released": {"at": None}},
        {**base, "session_id": parent[:-1] + "4", "label": "lane-54-exec", "status": "running", "context_window": 1_000_000}
        | {"api_error": error},
    ]
    tree = commands._human_tree([("root-a", rows)], columns=columns, now=now)
    assert all(commands._display_width(line) <= columns for line in tree.splitlines())
    assert tree.count("1h0m · 153.5k/15% · running") == 2 and tree.count("153.5k/15%") == 4
    assert all(name in tree for name in ("lane-52-exe", "lane-52-rev", "lane-53-exe", "lane-54-exe"))


def test_human_tree_reports_empty_list() -> None:
    now = datetime.datetime(2026, 9, 13, tzinfo=datetime.UTC)

    assert commands._human_tree([], columns=80, now=now) == "セッションはありません"


@pytest.mark.parametrize("include_terminated", [False, True])
def test_agents_list_watch_redraws_until_interrupted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    include_terminated: bool,
) -> None:
    _human_environment(monkeypatch)
    for key in ("CLAUDE_CODE_SESSION_ID", "AGENT_TOOLKIT_OWNER_SESSION", "CODEX_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    identity = process_identity.ProcessIdentity.of(os.getpid())
    assert identity is not None
    session_activity.record_activity(
        {"session_id": "root-a", "hook_event_name": "SessionStart"},
        process=session_activity.HostProcess("claude", identity),
        state_root=tmp_path,
    )
    timestamps = {"started_at": "2026-09-30T00:00:00+00:00", "updated_at": "2026-09-30T00:00:00+00:00"}
    first = {"session_id": "session-first", "status": "running", **timestamps}
    done = {"session_id": "session-done", "status": "completed", **timestamps}
    _write_root_sessions(tmp_path, "root-a", [first, done])
    monkeypatch.setattr(commands.sys.stdout, "isatty", lambda: True)
    intervals: list[float] = []

    def fake_sleep(seconds: float) -> None:
        intervals.append(seconds)
        if len(intervals) == 1:
            added = {"session_id": "session-added", "status": "running", **timestamps}
            path = shared_layout.status_directory("root-a", tmp_path) / "root.json"
            path.write_text(json.dumps({"version": 1, "sessions": [first, done, added]}), encoding="utf-8")
            return
        raise KeyboardInterrupt

    monkeypatch.setattr(commands.time, "sleep", fake_sleep)
    argv = ["agents", "list", "--watch", *(["--include-terminated"] if include_terminated else [])]

    with pytest.raises(SystemExit, match="0"):
        atk.main(argv)

    frames = capsys.readouterr().out.split(commands._CLEAR_SCREEN)[1:]
    assert intervals == [2.0, 2.0]
    assert len(frames) == 2
    assert "session-added" not in frames[0]
    assert "session-added" in frames[1]
    assert all("Ctrl-Cで終了" in frame for frame in frames)
    assert all(("session-done" in frame) is include_terminated for frame in frames)


@pytest.mark.parametrize("agent_environment", [True, False])
def test_agents_list_watch_rejects_agent_environment_and_non_terminal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent_environment: bool,
) -> None:
    _human_environment(monkeypatch)
    if agent_environment:
        monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(commands.sys.stdout, "isatty", lambda: False)

    def fail_sleep(_seconds: float) -> None:
        raise AssertionError("継続表示を開始した")

    monkeypatch.setattr(commands.time, "sleep", fail_sleep)

    with pytest.raises(SystemExit, match="2"):
        atk.main(["agents", "list", "--watch"])

    captured = capsys.readouterr()
    assert captured.out == ""
    assert ("エージェント環境では使えない" in captured.err) is agent_environment
    assert ("端末へ出力する場合だけ使える" in captured.err) is not agent_environment
    assert "--watchを外した`atk agents list`" in captured.err
    assert NEXT_ACTION_PREFIX in captured.err
