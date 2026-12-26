from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess
import types
from typing import NoReturn

import pytest

from agent_toolkit._atk import lane_records, place
from agent_toolkit._atk.loop import (
    children,
    claude_guard,
    host_status,
    judgment,
    orchestrator_status,
    repository_counts,
    throughput,
)
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.wi import lease


def test_judgment_changes_only_its_own_file(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = '{"orchestrator": "current", "supervisor_id": "owner"}'
    (tmp_path / "state.json").write_text(original, encoding="utf-8")
    (tmp_path / "judgment.json").write_text('{"action": {"text": "対応", "at": 1}}', encoding="utf-8")
    monkeypatch.setattr(judgment, "lanes", lambda: frozenset({"lane-1"}))
    with pytest.raises(ValueError, match="現在のオーケストレーター"):
        judgment.update_lane_reason(tmp_path, "old", "対象が重なる")
    judgment.update_lane_reason(tmp_path, "current", "対象が重なる")
    record = json.loads((tmp_path / "judgment.json").read_text(encoding="utf-8"))
    assert record["lane_reason"]["lanes"] == ["lane-1"]
    assert record["lane_reason"]["text"] == "対象が重なる"
    assert "action" not in record
    judgment.update_lane_reason(tmp_path, "current", "")
    assert "lane_reason" not in json.loads((tmp_path / "judgment.json").read_text(encoding="utf-8"))
    assert (tmp_path / "state.json").read_text(encoding="utf-8") == original


def test_judgment_cli_rejects_the_removed_fields() -> None:
    parser = argparse.ArgumentParser(exit_on_error=False)
    loop_cli.build_judgment_parser(parser)
    with pytest.raises(argparse.ArgumentError, match="invalid choice: 'action'"):
        parser.parse_args(["action", "--text", "x"])
    assert "action" not in parser.format_help()
    assert parser.parse_args(["lane-reason", "--clear"]).field == "lane-reason"
    with pytest.raises(argparse.ArgumentError, match="invalid choice: 'directive'"):
        parser.parse_args(["directive", "--text", "x"])


def test_judgment_lanes_reads_registrations_without_owner() -> None:
    directory = lane_records.lanes_root() / "repo-key"
    directory.mkdir(parents=True)
    ready = {"lane": "lane-20261207-000000-001", "ready": True, "created_at": "t1"}
    finalized = {**ready, "lane": "lane-20261207-000000-002", "integration": {"phase": "finalized"}}
    (directory / "lane-20261207-000000-001.json").write_text(json.dumps(ready), encoding="utf-8")
    (directory / "lane-20261207-000000-002.json").write_text(json.dumps(finalized), encoding="utf-8")
    assert judgment.lanes() == frozenset({f"{directory / 'lane-20261207-000000-001.json'}:t1"})


def test_history_uses_git_timestamps(tmp_path: pathlib.Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "GIT_COMMITTER_DATE": "@1796562000 +0000", "GIT_AUTHOR_DATE": "@1796562000 +0000"},
        ).stdout.strip()

    git("init")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.test")
    name = "20261206-174600-002.md"
    item = tmp_path / "2026" / "12" / name
    item.parent.mkdir(parents=True)
    item.write_text("# WI\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "chore: add wi item")
    item.write_text("---\ntype: awi\nstate: adopted\n---\n# 採用\n", encoding="utf-8")
    git("commit", "-am", f"chore: process {name} (adopted)")
    at = int(git("show", "-s", "--format=%ct", "HEAD"))
    assert throughput.read_history(tmp_path, at) == throughput.History({name: at}, {name: at}, kinds={name: None})  # noqa: SLF001


def test_collect_returns_only_the_items_the_remote_screen_reads(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dated = tmp_path / "2026" / "12"
    dated.mkdir(parents=True)
    for index, state in enumerate(("inbox", "processing", "hold"), 1):
        (dated / f"20261206-170000-00{index}.md").write_text(
            f"---\ntype: awi\nstate: {state}\ntarget_repo: github.com/example/repo\nmerge_branch: fix/test\n---\n# 件名\n",
            encoding="utf-8",
        )

    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("集計は会話を操作しない")

    monkeypatch.setattr(children, "atk", unexpected)
    observations = host_status.collect(tmp_path, tmp_path, 18000)
    assert set(observations) == {"at", "windows", "orchestrator_status", "actions", "drain", "publishes"}
    assert observations["windows"] == [{"adopted_regular": None}], "未コミットのWIは採用の履歴を読めない"
    assert set(observations["actions"]) == {"スーパーバイザーの停止"}


def test_judgment_distinguishes_missing_cleared_and_unreadable(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "judgment.json"
    assert judgment.read_judgment(path) == {}
    path.write_text("{}", encoding="utf-8")
    assert judgment.read_judgment(path) == {}
    path.write_text('{"action":{"text":"対応"}}', encoding="utf-8")
    assert judgment.read_judgment(path) == {}
    path.write_text('{"lane_reason":{"text":"対応"}}', encoding="utf-8")
    assert judgment.read_judgment(path) is None
    path.unlink()
    path.mkdir()
    assert judgment.read_judgment(path) is None


def test_repositories_are_unknown_when_the_queue_cannot_be_read(tmp_path: pathlib.Path) -> None:
    def unreadable() -> NoReturn:
        raise OSError("読めない")

    assert repository_counts.repositories(tmp_path, unreadable, 18000) is None


def test_unreadable_item_is_named_when_repositories_cannot_be_counted(tmp_path: pathlib.Path) -> None:
    warning = {"path": "/notes/broken.md", "reason": "UTF-8として読み取れません"}
    with pytest.raises(ValueError, match="/notes/broken.md: UTF-8として読み取れません"):
        repository_counts.read(tmp_path, lambda: ([], [warning]), 18000)


def test_repositories_are_unknown_when_a_repository_setting_cannot_be_read(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._atk import config_settings  # noqa: PLC0415

    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {"github.com/example/project": {}})
    assert repository_counts.repositories(tmp_path, lambda: ([], []), 18000) is None


def test_throughput_counts_regular_adoptions_in_the_window_and_status_prints_them(
    tmp_path: pathlib.Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    now = 1796562000
    dated = tmp_path / "2026" / "12"
    dated.mkdir(parents=True)

    def git(*args: str, at: int = now) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            capture_output=True,
            check=True,
            env={**os.environ, "GIT_COMMITTER_DATE": f"@{at} +0000", "GIT_AUTHOR_DATE": f"@{at} +0000"},
        )

    git("init")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.test")

    def adopt(name: str, at: int, *, extra: str = "", kind: str = "") -> None:
        extra += f"kind: {kind}\n" if kind else ""
        (dated / name).write_text(
            f"---\ntype: awi\nstate: adopted\ntarget_repo: github.com/example/repo\n{extra}---\n# 件名\n", encoding="utf-8"
        )
        git("add", ".", at=at)
        git("commit", "-m", f"chore: process {name} (adopted)", at=at)

    bundle = "source: implement\nmerge_branch: feat/x\n"
    adopt("20261207-000000-001.md", now - 4 * 3600, extra="depends_on: [20261207-020000-001.md, 20261207-020000-002.md]\n")
    for index, kind in enumerate(("feature", "bug", ""), 1):
        adopt(f"20261207-010000-00{index}.md", now - 3600 * index + 60, kind=kind)
    adopt("20261207-020000-001.md", now - 600, extra=bundle, kind="bug")
    adopt("20261207-020000-002.md", now - 7200, extra=bundle)
    (dated / "20261207-030000-001.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/repo\n---\n# 件名\n", encoding="utf-8"
    )

    counts = throughput.throughput(tmp_path, now)
    assert counts["windows"][1] == {"adopted": 5, "adopted_regular": 3, "kinds": {"要望": 1, "不具合": 1, "種別なし": 1}}
    assert counts["windows"][0] == {"adopted": 1, "adopted_regular": 0, "kinds": {"要望": 0, "不具合": 0, "種別なし": 0}}

    loop_cli.print_throughput(tmp_path, now)
    assert (
        "採用: 直近3時間 3件、直近30分 0件（直近3時間の内訳は要望1・不具合1・種別なし1、束ねた代表と公開後の確認を含めると5件）"
    ) in capsys.readouterr().out

    unreadable = tmp_path_factory.mktemp("unreadable-notes")
    loop_cli.print_throughput(unreadable, now)
    assert "直近3時間 未確認、直近30分 未確認" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("guard", "kind", "stale", "pressed"),
    [
        ("週の利用枠の保護（理由 閾値）", "sufficient", False, True),
        (False, "exhausted", False, True),
        (False, "reached", False, True),
        (False, "sufficient", False, False),
        (None, "exhausted", True, False),
        (None, "missing", False, False),
    ],
)
def test_quota_is_pressed_when_starts_stop_or_it_will_run_out(
    monkeypatch: pytest.MonkeyPatch, guard: str | bool | None, kind: str, stale: bool, pressed: bool
) -> None:
    monkeypatch.setattr(claude_guard, "claude_guard_state", lambda _now: guard)
    monkeypatch.setattr(claude_guard.claude_quota_guard, "observed", lambda *, now: ({}, types.SimpleNamespace(kind=kind)))
    monkeypatch.setattr(claude_guard.claude_quota_guard, "stale", lambda _window, *, now: stale)
    assert claude_guard.claude_quota_pressed(0.0) is pressed


@pytest.mark.parametrize(
    ("turn", "api_error", "expected", "line"),
    [
        ("running", None, "動作中", "ターンを実行中"),
        (
            "running",
            {"type": "usage_limit", "limit_type": "5h", "resets_at": "2026-12-21T12:00:00+00:00"},
            "解除待ち ",
            "利用上限の解除待ち",
        ),
        ("running", {"type": "usage_limit", "limit_type": "5h"}, "解除待ち", "解除予定は不明"),
        ("pending", {"type": "usage_limit", "resets_at": "2026-12-21T12:00:00+00:00"}, "動作中", "ターンを実行中"),
        ("pending", None, "動作中", "ターンを実行中"),
        ("starting", None, "動作中", "ターンを実行中"),
        ("completed", None, "待機中", "ターンの区切り"),
        (None, None, "待機中", "登録に無い"),
        ("failed", None, "停止", "セッションの状態: failed"),
        ("interrupted", None, "停止", "セッションの状態: interrupted"),
        ("stopped", None, "停止", "セッションの状態: stopped"),
        ("other", None, "停止", "セッションの状態: other"),
        ("照会できない", None, None, "状態を照会できない"),
    ],
)
def test_orchestrator_display_matches_cli(monkeypatch, turn, api_error, expected, line):
    from types import SimpleNamespace

    from agent_toolkit._common import display_time

    state = {"supervisor_id": "owner", "orchestrator": "current"}
    entry = {"status": turn, **({"api_error": api_error} if api_error is not None else {})}
    snapshot = SimpleNamespace(failures=turn == "照会できない", sessions={} if turn is None else {"current": entry})
    monkeypatch.setattr(orchestrator_status.status_reader, "load_root", lambda _owner, *, agents: snapshot)
    cli_status, cli_entry = orchestrator_status.session_state(state)
    cli_wait = None if cli_entry is None else orchestrator_status.usage_wait(cli_entry)
    cli_line = loop_cli.orchestrator_line(state, cli_status, cli_wait)
    assert line in cli_line
    expected_display = (
        f"解除待ち {display_time.format_display_iso(api_error['resets_at'])}"
        if expected == "解除待ち " and api_error is not None
        else expected
    )
    assert orchestrator_status.orchestrator_display(state, True) == expected_display
    if expected == "解除待ち " and api_error is not None:
        assert display_time.format_display_iso(api_error["resets_at"]) in cli_line
    assert orchestrator_status.orchestrator_display(state, False) == "停止"
    assert orchestrator_status.orchestrator_display(None, True) is None
    assert orchestrator_status.orchestrator_display(state | {"pending_handoff": {}}, True) == "起動待ち"
    for key in ("failure_pause_until",):
        waiting = state | {key: 1796562000}
        label = orchestrator_status.orchestrator_display(waiting, True)
        assert label is not None
        assert label.startswith("起動待ち") and label.removeprefix("起動待ち ").strip() in loop_cli.orchestrator_line(
            waiting, turn, cli_wait
        )


@pytest.mark.parametrize(
    ("host", "kind", "elsewhere", "process_loop"),
    [
        ("here", "delegate", False, True),
        ("here", "process_loop", False, True),
        ("here", "conversation", False, False),
        ("far", "delegate", True, True),
        ("far", "process_loop", True, True),
        ("far", "conversation", True, False),
    ],
)
def test_owner_tells_the_place_and_the_process_loop_separately(
    monkeypatch: pytest.MonkeyPatch, host: str, kind: str, elsewhere: bool, process_loop: bool
) -> None:
    monkeypatch.setattr(place, "current", lambda: place.Place("here"))
    owner = {lease.KEY: _owner(host, kind)}
    assert lease.held_elsewhere(owner) is elsewhere
    assert lease.held_by_process_loop(owner) is process_loop
    assert not lease.held_elsewhere({}) and not lease.held_by_process_loop({})


def _owner(host: str, kind: str) -> dict[str, object]:
    acquired = datetime.datetime(2026, 12, 21, tzinfo=datetime.UTC)
    return dict(lease.Owner("a" * 16, host, lease.Kind(kind), "session", None, acquired).to_frontmatter())
