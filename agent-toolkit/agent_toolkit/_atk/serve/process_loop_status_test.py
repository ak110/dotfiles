from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess
import types

import pytest

from agent_toolkit._atk import lane_records, place
from agent_toolkit._atk.loop import children, judgment, snapshot
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.serve import process_loop_status as status
from agent_toolkit._atk.wi import lease
from agent_toolkit._testing import process_loop_snapshot_support
from agent_toolkit._testing.wi_entry_files import with_observation


def test_uses_one_sample_per_bucket_and_only_exact_hour_old_backlog() -> None:
    calls: list[tuple[float, int | None]] = []

    def collect(at: float, previous: int | None) -> status.Throughput:
        calls.append((at, previous))
        return {"windows": [], "ready": len(calls)}

    cache = status.Samples(collect)
    assert cache.get(18000) is cache.get(19799)
    cache.get(19800)
    cache.get(21600)
    cache.get(27000)
    assert calls == [(18000, None), (19800, None), (21600, 1), (27000, None)]


def test_mid_bucket_restart_is_not_an_hour_old_sample() -> None:
    previous_values = []

    def collect(_at: float, previous: int | None) -> status.Throughput:
        previous_values.append(previous)
        return {"windows": [], "ready": 3}

    cache = status.Samples(collect)
    for now in (19740, 19800, 21600, 23400):
        cache.get(now)
    assert previous_values == [None, None, None, 3]


def test_unreadable_sample_is_read_again_within_the_bucket() -> None:
    values = iter([None, 3])

    def collect(_at: float, _previous: int | None) -> status.Throughput:
        adopted = next(values)
        return {"windows": [{"adopted": adopted, "adopted_regular": adopted}]}

    cache = status.Samples(collect)
    assert [cache.get(now)["windows"][0]["adopted"] for now in (18000, 18010, 18020)] == [None, 3, 3]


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


def test_judgment_cli_rejects_the_removed_fields() -> None:
    """打ち手（action）と、場所ごとに残す判断（directive）の記録はCLIが受け付けない。  pyfltr: allow-comment"""
    parser = argparse.ArgumentParser(exit_on_error=False)
    loop_cli.build_judgment_parser(parser)
    with pytest.raises(argparse.ArgumentError, match="invalid choice: 'action'"):
        parser.parse_args(["action", "--text", "x"])
    assert "action" not in parser.format_help()
    assert parser.parse_args(["lane-reason", "--clear"]).field == "lane-reason"
    with pytest.raises(argparse.ArgumentError, match="invalid choice: 'directive'"):
        parser.parse_args(["directive", "--text", "x"])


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
    example.write_text("# 記述例\n\n```md\nobservation:\n  resume: observe\n```\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "chore: add wi item")
    converted = item.with_name("20261206-174600-004.md")
    converted.write_text("# 旧形式の再開記録から変換する項目\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "chore: add wi item")
    converted.write_text(with_observation(converted.read_text(encoding="utf-8")), encoding="utf-8")
    git("commit", "-am", "chore: store observation values (1)")
    item.write_text(with_observation("# WI\n", recorded_at="2026-12-06T17:50:00+09:00"), encoding="utf-8")
    git("commit", "-am", "chore: append wi item")
    item.write_text("---\ntype: awi\nstate: adopted\n---\n# 採用\n", encoding="utf-8")
    git("commit", "-am", f"chore: process {name} (adopted)")
    at = int(git("show", "-s", "--format=%ct", "HEAD"))
    assert status._history(tmp_path, at) == ({name: at, example.name: at, converted.name: at}, {name: at}, frozenset())  # noqa: SLF001
    assert status._history(tmp_path, at, observations=True) == ({}, {name: at}, frozenset())  # noqa: SLF001


def test_collect_returns_only_the_items_the_remote_screen_reads(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """別ホストの画面（`register`の`sample`）が読む項目だけを返し、集計は会話を操作しない。  pyfltr: allow-comment"""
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
    observations = status.collect(status.wi_operations.Operations(tmp_path), tmp_path, 18000, None)
    assert set(observations) == {"at", "windows", "orchestrator_status", "actions", "drain", "publishes"}
    assert observations["windows"] == [{"adopted_regular": None}], "未commitのWIは採用の履歴を読めない"
    assert set(observations["actions"]) == {"スーパーバイザーの停止"}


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


def test_repositories_are_unknown_when_the_queue_cannot_be_read(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WIを読めない時は、区分とレーン数を0件と区別して未取得にする。  pyfltr: allow-comment"""

    def unreadable(_self: object) -> None:
        raise OSError("読めない")

    monkeypatch.setattr(status.wi_operations.Operations, "scan_entries", unreadable)
    assert status.repositories(status.wi_operations.Operations(tmp_path), 18000) is None


def test_repositories_are_unknown_when_a_repository_setting_cannot_be_read(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """対象の設定を読めない時も、区分を未取得にしてほかの値は出す。  pyfltr: allow-comment"""
    from agent_toolkit._atk import config_settings  # noqa: PLC0415

    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {"github.com/example/project": {}})
    assert status.repositories(status.wi_operations.Operations(tmp_path), 18000) is None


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
        ({"observation_only": True}, "inbox", False),
        ({"state": "processing", "ready": False, "in_process_loop": True}, "inbox", True),
        ({"state": "processing", "ready": False, "in_process_loop": True}, "processing", True),
        ({"state": "processing", "ready": False, "in_process_loop": True}, "hold", False),
        ({"state": "processing", "ready": False, "in_process_loop": True, "observation_only": True}, "processing", False),
        ({"state": "processing", "ready": False}, "inbox", False),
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
    base = {
        "filename": "20261207-010000-001.md",
        "kind": "awi",
        "state": "inbox",
        "ready": True,
        "merge_branch": False,
        "in_process_loop": False,
        "observation_only": False,
    }
    item = {**base, **row}
    changes = ({"20261207-120000-001.md": int(now) - 60}, {"20261207-050000-009.md": int(now) - 600})
    assert status.backlog([item], changes, {str(item["filename"]): initial}, now) == int(counted)


def test_verdict_counts_supply_shortage_without_old_work_as_keeping_up() -> None:
    """採用が上限に届くか積み残しが無ければ未達にせず、読めない値は判定しない。  pyfltr: allow-comment"""
    cap = status.TARGET_REGULAR_3H
    assert status.verdict(cap, None) == "達成", "上限に届けば積み残しを読めなくても達成"
    assert status.verdict(12, 0) == "供給分を処理済み"
    assert status.verdict(12, 3) == "未達", "古い仕事が残れば採用が少なくても未達"
    assert status.verdict(None, 0) is None and status.verdict(12, None) is None
    assert status.backlog(None, ({}, {}), {}, 0.0) is None
    assert status.backlog([], None, {}, 0.0) is None
    assert status.backlog([], ({}, {}), None, 0.0) is None
    assert status.target_text(12, 0) == f"目標{cap}件、積み残し0件（供給分を処理済み）"
    assert status.target_text(12, None) == f"目標{cap}件、積み残し未確認（判定できない）"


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
    """保護が働いていなくても尽きる見込みなら真、観測が古い時は偽とする。

    保護を外した間の使いすぎを24時間見逃すことと、古い観測で効率の点検を6時間ごとに繰り返すことを防ぐ。  pyfltr: allow-comment
    """
    monkeypatch.setattr(status, "claude_guard_state", lambda _now: guard)
    monkeypatch.setattr(status.claude_quota_guard, "observed", lambda *, now: ({}, types.SimpleNamespace(kind=kind)))
    monkeypatch.setattr(status.claude_quota_guard, "stale", lambda _window, *, now: stale)
    assert status.claude_quota_pressed(0.0) is pressed


@pytest.mark.parametrize(
    ("turn", "api_error", "expected", "line"),
    [
        ("running", None, "動作中", "turnを実行中"),
        (
            "running",
            {"type": "usage_limit", "limit_type": "5h", "resets_at": "2026-12-21T12:00:00+00:00"},
            "解除待ち ",
            "利用上限の解除待ち",
        ),
        ("running", {"type": "usage_limit", "limit_type": "5h"}, "解除待ち", "解除予定は不明"),
        ("pending", {"type": "usage_limit", "resets_at": "2026-12-21T12:00:00+00:00"}, "動作中", "turnを実行中"),
        ("pending", None, "動作中", "turnを実行中"),
        ("starting", None, "動作中", "turnを実行中"),
        ("completed", None, "待機中", "turnの区切り"),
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

    from agent_toolkit._atk.loop import orchestrator_status
    from agent_toolkit._common import display_time

    state = {"supervisor_id": "owner", "orchestrator": "current"}
    entry = {"status": turn, **({"api_error": api_error} if api_error is not None else {})}
    snapshot = SimpleNamespace(failures=turn == "照会できない", sessions={} if turn is None else {"current": entry})
    # CLIと画面は同じ取得元（`orchestrator_status.session_state`）から会話の状態を読む。  pyfltr: allow-comment
    monkeypatch.setattr(orchestrator_status.status_reader, "load_root", lambda _: snapshot)
    cli_status, cli_entry = orchestrator_status.session_state(state)
    cli_wait = None if cli_entry is None else orchestrator_status.usage_wait(cli_entry)
    cli_line = loop_cli.orchestrator_line(state, cli_status, cli_wait)
    assert line in cli_line
    expected_display = (
        f"解除待ち {display_time.format_display_iso(api_error['resets_at'])}"
        if expected == "解除待ち " and api_error is not None
        else expected
    )
    assert status.orchestrator_display(state, True) == expected_display
    if expected == "解除待ち " and api_error is not None:
        assert display_time.format_display_iso(api_error["resets_at"]) in cli_line
    assert status.orchestrator_display(state, False) == "停止"
    assert status.orchestrator_display(None, True) is None
    assert status.orchestrator_display(state | {"pending_handoff": {}}, True) == "起動待ち"
    for key in ("launch_wait_until", "failure_pause_until", "usage_limit_until"):
        waiting = state | {key: 1796562000}
        label = status.orchestrator_display(waiting, True)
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
    """上限と要対応からは別の場所の処理中を除き、積み残しには場所を問わずprocess-loopの処理中を数える。

    pyfltr: allow-comment
    """
    monkeypatch.setattr(place, "current", lambda: place.Place("here"))
    owner = {lease.KEY: _owner(host, kind)}
    assert lease.held_elsewhere(owner) is elsewhere
    assert lease.held_by_process_loop(owner) is process_loop
    assert not lease.held_elsewhere({}) and not lease.held_by_process_loop({})


def _owner(host: str, kind: str) -> dict[str, object]:
    acquired = datetime.datetime(2026, 12, 21, tzinfo=datetime.UTC)
    return dict(lease.Owner("a" * 16, host, lease.Kind(kind), "session", None, acquired).to_frontmatter())


def test_backlog_is_the_same_at_every_place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """同じWIの一覧を2つの場所で数えて同じ件数になる。レーンの登録はどちらの場所にもなく、`status`と`snapshot`の両方で確かめる。

    2026-12-22に、euryaleのprocess-loopが持つ観測待ちとレーンに入れていない処理中を、circeだけが数えた。  pyfltr: allow-comment
    """
    now = 1_796_640_000
    process_loop_snapshot_support.configure_repository(tmp_path, monkeypatch)
    notes = tmp_path / "private-notes"
    for name, host, kind, waiting in [
        ("20261207-010000-101.md", "circe", "delegate", False),
        ("20261207-010000-102.md", "euryale", "process_loop", False),
        ("20261207-010000-103.md", "euryale", "process_loop", True),
        ("20261207-010000-104.md", "circe", "delegate", True),
        ("20261207-010000-105.md", "euryale", "conversation", False),
        ("20261207-010000-106.md", "euryale", "delegate", False),
    ]:
        item = notes / "2026" / "12" / name
        process_loop_snapshot_support.write_wi(
            item,
            frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: processing\n"
            f"{lease.KEY}: {json.dumps(_owner(host, kind))}",
            body="# 仕事\n",
        )
        if waiting:
            item.write_text(with_observation(item.read_text(encoding="utf-8")), encoding="utf-8")
    stamp = f"@{now - 6 * 3600}"
    process_loop_snapshot_support.git(notes, "init", "-b", "main")
    process_loop_snapshot_support.git(notes, "add", ".")
    process_loop_snapshot_support.git(
        notes, "commit", "-m", "chore: start", env={"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    )
    counts = set()
    for host in ("circe", "euryale"):
        monkeypatch.setattr(place, "current", lambda host=host: place.Place(host))
        queue = snapshot.scan_queue(notes, now, snapshot.scan_entries(notes))
        assert queue is not None
        judged = status.throughput(status.wi_operations.Operations(notes), now, judged=True)
        counts.add((queue["backlog_regular"], judged["backlog_regular"]))
    assert counts == {(3, 3)}
