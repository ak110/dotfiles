from __future__ import annotations

import datetime
import json
import pathlib
import time
import types
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import periodic_commands, report_history, selection, snapshot
from agent_toolkit._atk.loop.periodic_commands_test import (  # noqa: F401
    NOW,
    REPO,
    SINCE,
    _Atk,
    _atk,
    _context,
    _worktree,
)
from agent_toolkit._atk.loop.periodic_publication_test import _publication
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi.alerts_test import _prepare_alert_submission, _saved_awis_by_heading
from agent_toolkit._common import display_time, storage_locations
from agent_toolkit._testing.process_loop_snapshot_support import git, write_wi


@pytest.fixture(name="reported")
def _reported(context: periodic_commands.Context, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    rows = [
        {"session": "orch", "at": int(SINCE), "text": "報告", "next_release": None},
        {"session": "orch", "at": int(SINCE) - 100, "text": "さらに前の内容", "next_release": None},
    ]
    (context.directory / report_history.NAME).write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setattr(snapshot, "history", lambda *_args: ({}, {"old.md": SINCE - 10}))
    monkeypatch.setattr(lease, "statuses", lambda *_args, **_kwargs: {})
    return worktree


def test_report_only_records_the_check_when_nothing_happened(
    context: periodic_commands.Context, reported: pathlib.Path
) -> None:
    del reported
    assert not periodic_commands.execute("report", context).handoff
    row = report_history.read(context.directory)[0]
    assert (row["at"], row["checked_at"], row["text"]) == (int(SINCE), int(NOW), "報告")


def _adopted(_ctx: periodic_commands.Context, _tree: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snapshot, "history", lambda *_args: ({}, {"new.md": SINCE + 10}))


def _taken(
    _ctx: periodic_commands.Context,
    _tree: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder = types.SimpleNamespace(
        acquired=datetime.datetime.fromtimestamp(SINCE + 10, datetime.UTC),
        place=place.current(),
    )
    monkeypatch.setattr(lease, "statuses", lambda *_args, **_kwargs: {"new.md": (holder, None)})


def _pushed(_ctx: periodic_commands.Context, worktree: pathlib.Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    git(worktree, "commit", "--allow-empty", "-m", "second")
    git(worktree, "push", env={"GIT_COMMITTER_DATE": f"@{int(SINCE) + 10}"})


def _stopped(context: periodic_commands.Context, _tree: pathlib.Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    (context.directory / "state.json").write_text(json.dumps({"failures": [SINCE + 10]}), encoding="utf-8")


@pytest.mark.parametrize(("kind", "change"), [("採用", _adopted), ("公開", _pushed), ("停止", _stopped)])
def test_report_is_handed_over_after_a_change(
    context: periodic_commands.Context,
    reported: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    change: Callable[[periodic_commands.Context, pathlib.Path, pytest.MonkeyPatch], None],
) -> None:
    change(context, reported, monkeypatch)
    result = periodic_commands.execute("report", context)
    assert result.handoff and kind in result.text.splitlines()[0]
    at = display_time.format_display_time(datetime.datetime.fromtimestamp(int(SINCE), datetime.UTC))
    assert at in result.text and result.text.endswith("\n報告") and "さらに前の内容" not in result.text
    assert "checked_at" not in report_history.read(context.directory)[0]


def test_first_report_is_requested_without_a_previous_one(context: periodic_commands.Context) -> None:
    result = periodic_commands.execute("report", context)
    assert (result.handoff, result.text) == (True, "前回の点検報告がない。")


def test_report_is_not_handed_over_for_starts_alone(
    context: periodic_commands.Context, reported: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _taken(context, reported, monkeypatch)
    assert not periodic_commands.execute("report", context).handoff


def _elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publication_scope, "publishing_place", lambda: False)
    monkeypatch.setattr(publication_scope, "responsible", lambda _repo: False)


@pytest.mark.parametrize("stopped", [False, True])
def test_another_place_reports_only_its_own_stops(
    context: periodic_commands.Context, reported: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stopped: bool
) -> None:
    _elsewhere(monkeypatch)
    _adopted(context, reported, monkeypatch)
    _pushed(context, reported, monkeypatch)
    if stopped:
        _stopped(context, reported, monkeypatch)
    result = periodic_commands.execute("report", context)
    assert result.handoff is stopped and ("停止" in result.text) is stopped


def test_another_place_leaves_unpublished_commits_to_the_publisher(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(worktree, "commit", "--allow-empty", "-m", "second")
    _publication(atk)
    _elsewhere(monkeypatch)
    assert not periodic_commands.execute("publication", context).handoff


def test_report_is_handed_over_without_a_previous_one(context: periodic_commands.Context) -> None:
    assert periodic_commands.execute("report", context).handoff


@pytest.fixture(name="ledger")
def _ledger(
    tmp_path: pathlib.Path, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch, context: periodic_commands.Context
) -> pathlib.Path:
    del worktree
    monkeypatch.setenv("AI_AGENT", "1")
    _prepare_alert_submission(monkeypatch, context.notes)
    home = tmp_path / "home"
    ledgers = home / ".agents/skills/apply-followup-ledger/references"
    ledgers.mkdir(parents=True)
    (ledgers / "followup-ledger-a.md").write_text("- 項目ID: one\n- 項目ID: two\n", encoding="utf-8")
    rules = home / ".agents/rules"
    rules.mkdir(parents=True)
    (rules / "myprojects.md").write_text("| `~/other` | 説明 |\n", encoding="utf-8")
    monkeypatch.setattr(storage_locations, "home", lambda: home)
    return home


def _followup_record(home: pathlib.Path, items: Any) -> None:
    path = home / ".local/state/dotfiles/followup-records/github.com_example_app.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"items": items}), encoding="utf-8")


def _filed(notes: pathlib.Path) -> list[str]:
    return [text for heading, text in _saved_awis_by_heading(notes).items() if periodic_commands.FOLLOWUP_TITLE in heading]


def test_followup_files_the_unchecked_items_once_without_a_handoff(
    context: periodic_commands.Context, ledger: pathlib.Path
) -> None:
    _followup_record(ledger, {"one": {"result": "適用済み"}})
    assert not periodic_commands.execute("followup", context).handoff
    (text,) = _filed(context.notes)
    shared = context.notes / periodic_commands.FOLLOWUP_RECORDS / "github.com_example_app.json"
    assert json.loads(shared.read_text(encoding="utf-8"))["items"] == {"one": {"result": "適用済み"}}
    assert f"target_repo: {REPO}" in text and "- two\n" in text and "- one\n" not in text
    assert not periodic_commands.execute("followup", context).handoff
    assert _filed(context.notes) == [text], "同じ表題のAWIが終わるまで重ねて起票しない"


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="時刻帯の変更はtime.tzsetがある環境だけを対象にする")
@pytest.mark.usefixtures("ledger", "local_time_jst")
def test_followup_is_filed_under_the_local_time(context: periodic_commands.Context) -> None:
    assert not periodic_commands.execute("followup", context).handoff
    (path,) = context.notes.glob("2026/12/*.md")
    assert path.name.startswith("20261218-090000-")
    assert selection._days(path.name, context.at) == "0.0日"


def test_another_place_does_not_file_the_followup_of_a_repository_it_does_not_publish(
    context: periodic_commands.Context, ledger: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _followup_record(ledger, {"one": {"result": "適用済み"}})
    _elsewhere(monkeypatch)
    assert not periodic_commands.execute("followup", context).handoff
    assert not _filed(context.notes)


@pytest.mark.parametrize(
    ("held", "filed"),
    [
        ({"recheck_after": "2000-01-01"}, True),
        ({"recheck_after": "2999-01-01"}, False),
        ({"reason": "20261201-000000-001.mdの回答を待つ"}, True),
        ({"reason": "20261201-000000-002.mdの回答を待つ"}, False),
    ],
    ids=["due", "waiting", "answered", "unanswered"],
)
def test_followup_reopens_a_held_item_when_its_condition_is_met(
    context: periodic_commands.Context, ledger: pathlib.Path, held: dict[str, str], filed: bool
) -> None:
    for number, answer in (("001", "## 回答\n\nはい"), ("002", "## 回答")):
        write_wi(
            context.notes / f"2026/12/20261201-000000-{number}.md",
            frontmatter=f"target_repo: {REPO}\ntype: uwi\nstate: adopted\nquestion_type: pre_approval",
            body=f"# 質問\n\n{answer}",
        )
    _followup_record(ledger, {"one": {"result": "適用済み"}, "two": {"result": "保留", **held}})
    assert not periodic_commands.execute("followup", context).handoff
    assert bool(_filed(context.notes)) is filed


def test_followup_uses_the_records_shared_by_another_place(
    context: periodic_commands.Context, ledger: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = context.notes / periodic_commands.FOLLOWUP_RECORDS / "github.com_example_app.json"
    shared.parent.mkdir(parents=True)
    newer, older = {"result": "適用済み", "checked_on": "2026-12-02"}, {"result": "保留", "checked_on": "2026-12-01"}
    shared.write_text(json.dumps({"project": REPO, "items": {"one": older, "two": newer}}), encoding="utf-8")
    committed: list[str] = []
    monkeypatch.setattr(wi_sync.Mutation, "commit", lambda _self, _message, paths: committed.extend(paths))
    _followup_record(ledger, {"one": newer, "two": older, "three": older})
    legacy = ledger / ".local/state/dotfiles/followup-records/github.com_example_app.json"
    before = legacy.read_bytes()
    assert not periodic_commands.execute("followup", context).handoff
    record = json.loads(shared.read_text(encoding="utf-8"))
    assert record == {"project": REPO, "items": {"one": newer, "two": newer, "three": older}}
    assert legacy.read_bytes() == before and not _filed(context.notes)
    assert committed == [f"{periodic_commands.FOLLOWUP_RECORDS}/github.com_example_app.json"]
    periodic_commands.execute("followup", context)
    assert len(committed) == 1, "移し終えた記録は再び書かない"


def test_followup_hands_over_only_unreadable_sources(context: periodic_commands.Context, ledger: pathlib.Path) -> None:
    _followup_record(ledger, "壊れた記録")
    result = periodic_commands.execute("followup", context)
    assert result.handoff and "確認記録を読めない" in result.text and not _filed(context.notes)
    (ledger / ".agents/rules/myprojects.md").unlink()
    result = periodic_commands.execute("followup", context)
    assert result.handoff and "追従一覧を読めない" in result.text and not _filed(context.notes)


def test_followup_continues_where_no_sibling_project_is_listed(
    context: periodic_commands.Context, ledger: pathlib.Path
) -> None:
    (ledger / ".agents/rules/myprojects.md").write_text("# myprojects.md\n\n説明だけを置く。\n", encoding="utf-8")
    result = periodic_commands.execute("followup", context)
    assert not result.handoff and _filed(context.notes)


@pytest.mark.parametrize(
    "listed",
    ["- `D:\\VC\\_Develop\\gv`\n", "### プロジェクト一覧\n\n| 名前 |\n| --- |\n| gv |\n"],
    ids=["bullets", "unread-table"],
)
def test_followup_hands_over_when_listed_siblings_have_no_readable_checkout(
    context: periodic_commands.Context, ledger: pathlib.Path, listed: str
) -> None:
    (ledger / ".agents/rules/myprojects.md").write_text(f"# myprojects.md\n\n{listed}", encoding="utf-8")
    result = periodic_commands.execute("followup", context)
    assert result.handoff and "追従一覧を読めない" in result.text and not _filed(context.notes)
