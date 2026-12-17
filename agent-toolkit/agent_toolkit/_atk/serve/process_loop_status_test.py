from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess
import types
from typing import Any

import pytest

from agent_toolkit._atk import config_resolution, lane_records
from agent_toolkit._atk.loop import children, judgment, supervisor_streaks
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.serve import process_loop_status as status
from agent_toolkit._atk.wi.constants import OBSERVATION_ONLY_RESUME_LINE, OBSERVATION_RESUME_HEADING
from agent_toolkit._testing import limit_policies


def test_uses_one_sample_per_bucket_and_only_exact_hour_old_backlog() -> None:
    calls: list[tuple[float, int | None]] = []

    def collect(at: float, previous: int | None) -> dict[str, Any]:
        calls.append((at, previous))
        return {"ready": len(calls)}

    cache = status.Samples(collect)
    assert cache.get(18000) is cache.get(19799)
    cache.get(19800)
    cache.get(21600)
    cache.get(27000)
    assert calls == [(18000, None), (19800, None), (21600, 1), (27000, None)]


def test_mid_bucket_restart_is_not_an_hour_old_sample() -> None:
    previous_values = []

    def collect(_at: float, previous: int | None) -> dict[str, Any]:
        previous_values.append(previous)
        return {"ready": 3}

    cache = status.Samples(collect)
    for now in (19740, 19800, 21600, 23400):
        cache.get(now)
    assert previous_values == [None, None, None, 3]


def test_judgment_changes_only_its_own_file(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = '{"orchestrator": "current", "supervisor_id": "owner"}'
    (tmp_path / "state.json").write_text(original, encoding="utf-8")
    # pyfltr: allow-comment 撤去前の打ち手（action）が残った記録も、次の書き込みで消える。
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


def test_judgment_cli_rejects_the_removed_action_field() -> None:
    """ユーザーへの連絡はUWIだけで行うため、打ち手（action）の記録はCLIが受け付けない。  pyfltr: allow-comment"""
    parser = argparse.ArgumentParser(exit_on_error=False)
    loop_cli.build_judgment_parser(parser)
    with pytest.raises(argparse.ArgumentError, match="invalid choice: 'action'"):
        parser.parse_args(["action", "--text", "x"])
    assert "action" not in parser.format_help()
    assert parser.parse_args(["lane-reason", "--clear"]).field == "lane-reason"
    assert parser.parse_args(["directive", "--text", "x"]).field == "directive"


def test_judgment_lanes_reads_registrations_without_owner() -> None:
    """判断の記録が照合するレーンは、会話に依らない登録の置き場所から読む。  pyfltr: allow-comment"""
    directory = lane_records.lanes_root() / "repo-key"
    directory.mkdir(parents=True)
    ready = {"lane": "lane-20261207-000000-001", "ready": True, "created_at": "t1"}
    finalized = {**ready, "lane": "lane-20261207-000000-002", "integration": {"phase": "finalized"}}
    (directory / "lane-20261207-000000-001.json").write_text(json.dumps(ready), encoding="utf-8")
    (directory / "lane-20261207-000000-002.json").write_text(json.dumps(finalized), encoding="utf-8")
    assert judgment.lanes() == frozenset({f"{directory / 'lane-20261207-000000-001.json'}:t1"})


def test_history_uses_git_timestamps_and_observation_marker(tmp_path: pathlib.Path) -> None:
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
    example = item.with_name("20261206-174600-003.md")
    example.write_text(f"# 記述例\n\n```md\n{OBSERVATION_ONLY_RESUME_LINE}\n```\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "chore: add wi item")
    item.write_text(f"# WI\n\n## {OBSERVATION_RESUME_HEADING}\n\n{OBSERVATION_ONLY_RESUME_LINE}\n", encoding="utf-8")
    git("commit", "-am", "chore: append wi item")
    item.write_text("# 採用\n", encoding="utf-8")
    git("commit", "-am", f"chore: process {name} (adopted)")
    at = int(git("show", "-s", "--format=%ct", "HEAD"))
    assert status._history(tmp_path, at) == ({name: at, example.name: at}, {name: at})  # noqa: SLF001
    assert status._history(tmp_path, at, observations=True) == ({}, {name: at})  # noqa: SLF001
    observed = status.collect(status.wi_operations.Operations(tmp_path), tmp_path, at, None)
    assert observed["windows"][0]["observation"] == 1
    assert observed["windows"][0]["adopted"] == 1


@pytest.mark.parametrize(
    ("ready", "previous", "added", "expected"), [(3, 2, 1, True), (2, 2, 1, False), (0, 0, 0, False), (1, None, 0, None)]
)
def test_backlog_subtracts_only_additions_within_the_exact_hour(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ready: int, previous: int | None, added: int, expected: bool | None
) -> None:
    at = 18000
    queue = [
        dict(filename=f"a{i}.md", kind="awi", state="inbox", ready=True, answered=None, awaiting_observation=False)
        for i in range(ready)
    ]
    monkeypatch.setattr(status, "_queue", lambda _ops: queue)
    history = {"outside.md": at - 3600} | {f"new{i}.md": at - 3599 for i in range(added)}
    monkeypatch.setattr(status, "_history", lambda *_a, **_kw: (history, {}))
    monkeypatch.setattr(status, "_usage", lambda _now: {"Claude": False, "Codex": False})
    monkeypatch.setattr(status, "_alternatives", lambda _usage, _now: {})
    operations = status.wi_operations.Operations(tmp_path)
    assert status.collect(operations, tmp_path, at, previous)["actions"]["残りが減らない"] is expected


def test_queue_counts_uncommitted_merge_items_and_never_starts_a_conversation(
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
    monkeypatch.setattr(status, "_usage", lambda _now: {"Claude": False, "Codex": None})
    monkeypatch.setattr(status, "_alternatives", lambda _usage, _now: {})
    observations = status.collect(status.wi_operations.Operations(tmp_path), tmp_path, 18000, None)
    assert observations["merge"] == {"ready": 1, "processing": 1, "hold": 1}
    assert observations["windows"][0] == {
        "added": None,
        "adopted": None,
        "adopted_regular": None,
        "observation": None,
        "rotations": None,
    }
    assert observations["actions"]["Claudeのサブスクリプション委譲の停止"] is False
    assert observations["actions"]["Codexのサブスクリプション委譲の停止"] is None


def test_judgment_distinguishes_missing_cleared_and_unreadable(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "judgment.json"
    assert judgment.read_judgment(path) == {}
    path.write_text("{}", encoding="utf-8")
    assert judgment.read_judgment(path) == {}
    # pyfltr: allow-comment 撤去した打ち手（action）は形が崩れていても読まず、記録全体を読めない扱いにしない。
    path.write_text('{"action":{"text":"対応"}}', encoding="utf-8")
    assert judgment.read_judgment(path) == {}
    path.write_text('{"lane_reason":{"text":"対応"}}', encoding="utf-8")
    assert judgment.read_judgment(path) is None
    path.unlink()
    path.mkdir()
    assert judgment.read_judgment(path) is None


def test_codex_stop_reason_follows_reserve_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 2_000_000_000.0
    reserve = status.codex_reserve.Reserve("pro", 85.0, 87.5, now + 86400, now)
    margins: list[str] = []

    def observed(*, now: float, margin_percent: str):
        margins.append(margin_percent)
        threshold = status.codex_reserve.threshold("pro", margin_percent)
        return status.codex_reserve.Reserve("pro", reserve.used_percent, threshold, reserve.resets_at, now)

    monkeypatch.setattr(status.codex_reserve, "observed", observed)
    settings = {"codex_auto_reset": "false"}
    monkeypatch.setattr(config_resolution, "resolve_for_current_account", lambda key: settings[key])
    assert status._usage(now)["Codex"] is False
    limit_policies.use(monkeypatch, "codex", reserve_percent=20)
    assert "閾値=80%" in str(status._usage(now)["Codex"])
    settings["codex_auto_reset"] = "true"
    assert status._usage(now)["Codex"] is False
    settings["codex_auto_reset"] = "false"
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    assert status._usage(now)["Codex"] is False
    assert margins == ["20"]


def _write_wi(notes: pathlib.Path, name: str, *, state: str, merge: bool) -> None:
    dated = notes / "2026" / "12"
    dated.mkdir(parents=True, exist_ok=True)
    branch = "merge_branch: fix/test\n" if merge else ""
    (dated / name).write_text(
        f"---\ntype: awi\nstate: {state}\ntarget_repo: github.com/example/repo\n{branch}---\n# 件名\n", encoding="utf-8"
    )


@pytest.mark.parametrize("merge_states", [("processing", "processing"), ("adopted", "processing"), ("rejected", "adopted")])
def test_lane_wis_counts_only_regular_lanes_and_reports_integration_lanes_apart(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, merge_states: tuple[str, str]
) -> None:
    def record(
        name: str, wis: list[str], *, ready: bool = True, phase: str | None = None, processed: list[str] | None = None
    ) -> dict[str, Any]:
        selection = {"lane_wis": wis, "processed_wis": processed or []}
        return {
            "record_path": f"/lanes/{name}.json",
            "record": {"ready": ready, "created_at": "t", "selection": selection, "integration": {"phase": phase}},
        }

    def names(prefix: str, count: int) -> list[str]:
        return [f"20261207-{prefix}0000-00{i}.md" for i in range(count)]

    merge_names = names("12", 2)
    for name, state in zip(merge_names, merge_states, strict=True):
        _write_wi(tmp_path, name, state=state, merge=True)
    _write_wi(tmp_path, names("02", 1)[0], state="processing", merge=False)

    def resources() -> dict[str, Any]:
        rows = [
            record("a", names("01", 10)),
            record("b", names("02", 4)),
            record("c", names("03", 1)),
            record("merge", merge_names),
            record("done", names("04", 5), phase="finalized", processed=names("04", 5)),
            record("partial", names("06", 2), phase="finalized", processed=names("06", 1)),
            record("starting", names("05", 4), ready=False),
        ]
        return {"errors": [], "records": rows}

    monkeypatch.setattr(lane_records, "list_resources", resources)
    monkeypatch.setattr(status, "_history", lambda *_a, **_kw: ({}, {}))
    monkeypatch.setattr(status, "_usage", lambda _now: {"Claude": False, "Codex": False})
    monkeypatch.setattr(status, "_alternatives", lambda _usage, _now: {})
    observations = status.collect(status.wi_operations.Operations(tmp_path), tmp_path, 18000, None)
    assert observations["lanes"] == 5
    assert observations["lane_wis"] == [10, 4, 2, 1]
    assert observations["integration_lanes"] == 1


def test_lane_wis_are_unknown_when_wi_cannot_be_read(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lanes = {"lane-1": frozenset({"20261207-010000-001.md"}), "lane-2": frozenset({"20261207-020000-001.md"})}
    monkeypatch.setattr(judgment, "lanes", lambda: frozenset(lanes))
    monkeypatch.setattr(judgment, "lane_wis", lambda: lanes)
    monkeypatch.setattr(status, "_history", lambda *_a, **_kw: ({}, {}))
    monkeypatch.setattr(status, "_usage", lambda _now: {"Claude": False, "Codex": False})
    monkeypatch.setattr(status, "_alternatives", lambda _usage, _now: {})
    operations = status.wi_operations.Operations(tmp_path)
    monkeypatch.setattr(operations, "merge_awi_names", lambda: (frozenset(), [{"path": "x.md", "reason": "読めない"}]))
    unknown = status.collect(operations, tmp_path, 18000, None)
    assert unknown["lanes"] == 2
    assert unknown["lane_wis"] is None
    assert unknown["integration_lanes"] is None

    monkeypatch.setattr(judgment, "lanes", lambda: None)
    monkeypatch.setattr(judgment, "lane_wis", lambda: None)
    unreadable = status.collect(operations, tmp_path, 18000, None)
    assert unreadable["lanes"] is None
    assert unreadable["lane_wis"] is None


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

    def adopt(name: str, at: int, *, merge: bool = False) -> None:
        extra = "merge_branch: feat/x\n" if merge else ""
        (dated / name).write_text(
            f"---\ntype: awi\nstate: adopted\ntarget_repo: github.com/example/repo\n{extra}---\n# 件名\n", encoding="utf-8"
        )
        git("add", ".", at=at)
        git("commit", "-m", f"chore: process {name} (adopted)", at=at)

    adopt("20261207-000000-001.md", now - 4 * 3600)
    for index in range(1, 4):
        adopt(f"20261207-010000-00{index}.md", now - 3600 * index + 60)
    adopt("20261207-020000-001.md", now - 600, merge=True)
    adopt("20261207-020000-002.md", now - 7200, merge=True)
    (dated / "20261207-030000-001.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/repo\n---\n# 件名\n", encoding="utf-8"
    )

    counts = status.throughput(status.wi_operations.Operations(tmp_path), now)
    assert counts["windows"][1] == {"adopted": 5, "adopted_regular": 3}
    assert counts["windows"][0] == {"adopted": 1, "adopted_regular": 0}
    assert counts["ready_regular"] == 1
    assert "backlog_regular" not in counts, "画面の集計は積み残しを読まない"
    judged = status.throughput(status.wi_operations.Operations(tmp_path), now, judged=True)
    assert (judged["backlog_regular"], judged["verdict_regular"]) == (0, "供給分を処理済み"), "窓の開始時点に無い候補は数えない"

    loop_cli.print_throughput(tmp_path, now)
    assert (
        "採用（マージ用AWIを除く）: 直近3時間 3件、直近30分 0件（マージ用AWIを含めると直近3時間 5件）、"
        "直近3時間の目標60件、積み残し0件（供給分を処理済み）"
    ) in capsys.readouterr().out

    unreadable = tmp_path_factory.mktemp("unreadable-notes")
    loop_cli.print_throughput(unreadable, now)
    assert "直近3時間 未確認、直近30分 未確認" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("rows", "ready", "regular", "ready_merge", "ready_inbox", "regular_with_processing"),
    [
        (None, None, None, None, None, None),
        ([], 0, 0, 0, 0, 0),
        ([("processing", True, False)], 1, 0, 0, 0, 1),
        ([("processing", True, False), ("inbox", True, False)], 2, 1, 0, 1, 2),
        (
            [
                ("processing", True, False),
                ("inbox", True, False),
                ("inbox", True, True),
                ("inbox", False, False),
            ],
            3,
            1,
            1,
            2,
            2,
        ),
    ],
)
def test_status_counts_only_unstarted_ready_regular_wis(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rows: list[tuple[str, bool, bool]] | None,
    ready: int | None,
    regular: int | None,
    ready_merge: int | None,
    ready_inbox: int | None,
    regular_with_processing: int | None,
) -> None:
    queue = (
        None
        if rows is None
        else [
            dict(
                filename=f"20261207-000000-00{index}.md",
                kind="awi",
                state=state,
                ready=eligible,
                merge_branch=merge,
                answered=None,
            )
            for index, (state, eligible, merge) in enumerate(rows)
        ]
    )
    monkeypatch.setattr(status, "_queue", lambda _ops: queue)
    monkeypatch.setattr(status, "_history", lambda *_args, **_kwargs: ({}, {}))
    monkeypatch.setattr(status, "_merge_names", lambda _notes: frozenset())
    monkeypatch.setattr(status, "_usage", lambda _now: {})
    monkeypatch.setattr(status, "_alternatives", lambda *_args: {})
    now = 1796562000

    loop_cli.print_throughput(tmp_path, now)
    unstarted = "未確認" if regular is None else f"{regular}件"
    started = "未確認" if regular_with_processing is None else f"{regular_with_processing}件"
    assert (
        f"着手できる通常のAWI: 未着手（inbox） {unstarted}、処理中（processing）を含めると {started}" in capsys.readouterr().out
    )

    loop_cli.print_status_json(tmp_path, argparse.Namespace(at=now, previous=None))
    result = json.loads(capsys.readouterr().out)
    assert (result["ready"], result["ready_regular"]) == (ready, regular)
    assert (result["ready_inbox"], result["ready_regular_with_processing"]) == (ready_inbox, regular_with_processing)
    assert result["merge"] == (None if ready_merge is None else {"ready": ready_merge, "processing": 0, "hold": 0})
    assert [window["adopted_regular"] for window in result["windows"]] == [0, 0]


@pytest.mark.parametrize(
    ("row", "initial", "counted"),
    [
        ({}, "inbox", True),
        ({"merge_branch": True}, "inbox", False),
        ({"kind": "uwi"}, "inbox", False),
        ({"ready": False}, "inbox", False),
        ({"state": "hold"}, "inbox", False),
        ({"filename": "20261207-120000-001.md"}, None, False),
        ({"depends_on": ["20261207-050000-009.md"]}, "inbox", False),
        ({"depends_on": ["20261201-000000-001.md"]}, "inbox", True),
        ({"cooldown_until": "2026-12-07T11:00:00+00:00"}, "inbox", False),
        ({"cooldown_until": "2026-12-07T08:00:00+00:00"}, "inbox", True),
        ({}, "hold", False),
        ({}, "processing", False),
        ({"filename": "20261207-050000-009.md"}, "inbox", True),
        ({"state": "processing", "ready": False, "filename": "20261207-010000-002.md"}, "inbox", True),
        ({"state": "processing", "ready": False, "filename": "20261207-010000-002.md"}, "processing", True),
        ({"state": "processing", "ready": False, "filename": "20261207-010000-002.md"}, "hold", False),
        ({"state": "processing", "ready": False, "filename": "20261207-010000-003.md"}, "inbox", False),
    ],
)
def test_backlog_counts_only_work_that_was_available_before_the_window(
    row: dict[str, object], initial: str | None, counted: bool
) -> None:
    """窓より前から処理できたのに残る非マージAWIだけを積み残しに数え、最近処理できるようになった仕事を除く。

    窓の開始時点に保留か他の押さえだった仕事は除き、窓の中で本文が変わっただけの仕事は数える。
    pyfltr: allow-comment
    """
    now = datetime.datetime(2026, 12, 7, 12, tzinfo=datetime.UTC).timestamp()
    base = {"filename": "20261207-010000-001.md", "kind": "awi", "state": "inbox", "ready": True, "merge_branch": False}
    item = {**base, **row}
    changes = ({"20261207-120000-001.md": int(now) - 60}, {"20261207-050000-009.md": int(now) - 600})
    lanes = frozenset({"20261207-010000-002.md"})
    assert status.backlog([item], lanes, changes, {str(item["filename"]): initial}, now) == int(counted)


def test_verdict_counts_supply_shortage_without_old_work_as_keeping_up() -> None:
    """採用が上限に届くか積み残しが無ければ未達にせず、読めない値は判定しない。  pyfltr: allow-comment"""
    cap = status.TARGET_REGULAR_3H
    assert status.verdict(cap, None) == "達成", "上限に届けば積み残しを読めなくても達成"
    assert status.verdict(12, 0) == "供給分を処理済み"
    assert status.verdict(12, 3) == "未達", "古い仕事が残れば採用が少なくても未達"
    assert status.verdict(None, 0) is None and status.verdict(12, None) is None
    assert status.backlog(None, frozenset(), ({}, {}), {}, 0.0) is None
    assert status.backlog([], None, ({}, {}), {}, 0.0) is None
    assert status.backlog([], frozenset(), None, {}, 0.0) is None
    assert status.backlog([], frozenset(), ({}, {}), None, 0.0) is None
    assert status.target_text(12, 0) == f"目標{cap}件、積み残し0件（供給分を処理済み）"
    assert status.target_text(12, None) == f"目標{cap}件、積み残し未確認（判定できない）"


@pytest.mark.parametrize(
    ("guard", "kind", "stale", "pressed"),
    [
        ("週次枠の保護（理由 閾値）", "sufficient", False, True),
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
    """保護が働いていなくても尽きる見込みなら真、観測が古い時は偽とする。

    保護を外した間の使いすぎを24時間見逃すことと、古い観測で効率の点検を6時間ごとに繰り返すことを防ぐ。  pyfltr: allow-comment
    """
    monkeypatch.setattr(status, "claude_guard_state", lambda _now: guard)
    monkeypatch.setattr(status.claude_quota_guard, "observed", lambda *, now: ({}, types.SimpleNamespace(kind=kind)))
    monkeypatch.setattr(status.claude_quota_guard, "stale", lambda _window, *, now: stale)
    assert status.claude_quota_pressed(0.0) is pressed


def test_failures_lists_only_operations_past_the_notice_limit_with_shown_reason() -> None:
    now = 10_000.0
    stale = now - supervisor_streaks.FAILURE_STALE_SECONDS - 1
    common = {"logged": True, "hint": "打てる手"}
    state = {
        "failure_streaks": {
            "send": {**common, "reason": "send_failed", "since": 20.0, "last": now, "label": "送信", "show_reason": False},
            "launch": {**common, "reason": "agy: agy CLI failed", "since": 10.0, "last": now, "label": "起動"},
            "audit_query": {"reason": "FileNotFoundError", "since": 30.0, "last": now, "label": "照会", "notified": False},
            "stops": {**common, "reason": "起動しても止まる", "since": 5.0, "last": stale, "label": "停止"},
            "old": {"reason": "send_failed", "since": now, "notified": True},
        }
    }
    assert status._failures(state, now) == [
        {"label": "起動", "since": 10.0, "shown": "agy: agy CLI failed", "hint": "打てる手", "orchestrator": True},
        {"label": "送信", "since": 20.0, "shown": "", "hint": "打てる手", "orchestrator": False},
    ], "上限前・止んだ失敗・操作名の無い旧版の記録は出さず、照合用の識別子は理由に出さない"
    assert status._failures(None, now) == []


@pytest.mark.parametrize(
    ("turn", "expected", "line"),
    [
        ("running", "動作中", "turnを実行中"),
        ("pending", "動作中", "turnを実行中"),
        ("starting", "動作中", "turnを実行中"),
        ("completed", "待機中", "turnの区切り"),
        (None, "待機中", "登録に無い"),
        ("failed", "停止", "会話の状態: failed"),
        ("interrupted", "停止", "会話の状態: interrupted"),
        ("stopped", "停止", "会話の状態: stopped"),
        ("other", "停止", "会話の状態: other"),
        ("照会できない", None, "状態を照会できない"),
    ],
)
def test_orchestrator_display_matches_cli(monkeypatch, turn, expected, line):
    from types import SimpleNamespace

    state = {"supervisor_id": "owner", "orchestrator": "current"}
    snapshot = SimpleNamespace(failures=turn == "照会できない", sessions={} if turn is None else {"current": {"status": turn}})
    monkeypatch.setattr(status.status_reader, "load_root", lambda _: snapshot)
    assert line in loop_cli.orchestrator_line(state, turn)
    assert status.orchestrator_display(state, True) == expected
    assert status.orchestrator_display(state, False) == "停止"
    assert status.orchestrator_display(None, True) is None
    assert status.orchestrator_display(state | {"pending_handoff": {}}, True) == "起動待ち"
    for key in ("launch_wait_until", "failure_pause_until", "usage_limit_until"):
        waiting = state | {key: 1796562000}
        label = status.orchestrator_display(waiting, True)
        assert label is not None
        assert label.startswith("起動待ち") and label.removeprefix("起動待ち ").strip() in loop_cli.orchestrator_line(
            waiting, turn
        )
