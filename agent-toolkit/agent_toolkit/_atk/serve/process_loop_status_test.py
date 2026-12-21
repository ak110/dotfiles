from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess
import types
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop import children, judgment
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.serve import process_loop_status as status
from agent_toolkit._atk.wi.constants import OBSERVATION_ONLY_RESUME_LINE, OBSERVATION_RESUME_HEADING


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
    example.write_text(f"# 記述例\n\n```md\n{OBSERVATION_ONLY_RESUME_LINE}\n```\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "chore: add wi item")
    item.write_text(f"# WI\n\n## {OBSERVATION_RESUME_HEADING}\n\n{OBSERVATION_ONLY_RESUME_LINE}\n", encoding="utf-8")
    git("commit", "-am", "chore: append wi item")
    item.write_text("---\ntype: awi\nstate: adopted\n---\n# 採用\n", encoding="utf-8")
    git("commit", "-am", f"chore: process {name} (adopted)")
    at = int(git("show", "-s", "--format=%ct", "HEAD"))
    assert status._history(tmp_path, at) == ({name: at, example.name: at}, {name: at}, frozenset())  # noqa: SLF001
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
    assert set(observations) == {
        "at",
        "repositories",
        "windows",
        "orchestrator_status",
        "actions",
        "drain",
        "publishes",
    }
    assert observations["repositories"] == [], "巡回の対象を登録していなければ対象ごとの行はない"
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

    monkeypatch.setattr(status, "_history", lambda *_a, **_kw: ({}, {}, frozenset()))
    monkeypatch.setattr(status.wi_operations.Operations, "scan_entries", unreadable)
    assert status.collect(status.wi_operations.Operations(tmp_path), tmp_path, 18000, None)["repositories"] is None


def test_repositories_are_unknown_when_a_repository_setting_cannot_be_read(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """対象の設定を読めない時も、区分を未取得にして画面のほかの部分は出す。  pyfltr: allow-comment

    変更前は、`path`も`process_loop`もない対象の設定で例外が画面の取得まで届き、`/api/process-loop/status`が503を返した。
    """
    from agent_toolkit._atk import config_settings  # noqa: PLC0415

    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {"github.com/example/project": {}})
    assert status.repositories(status.wi_operations.Operations(tmp_path), 18000) is None


def test_summaries_are_recomputed_when_the_lanes_or_wis_change(tmp_path: pathlib.Path) -> None:
    """区分とレーン数は、レーンの登録かWIが変われば期限の前でも求め直し、変わらなければ再利用する。  pyfltr: allow-comment

    変更前は60秒間、割当・回収の後も前の値を返し、同じ場所のCLIと一致しなかった。
    """
    notes = tmp_path / "notes"
    (notes / ".git" / "logs").mkdir(parents=True)
    head = notes / ".git" / "logs" / "HEAD"
    head.write_text("first\n", encoding="utf-8")
    calls: list[float] = []

    def compute(now: float) -> tuple[list[status.Repository], float | None]:
        calls.append(now)
        return [{"name": "repo", "summary": str(len(calls))}], None

    cache = status._Cached(compute, 120, lambda: status._inputs(notes))  # noqa: SLF001
    cache.get(1000)
    cache.get(1010)
    assert calls == [1000]
    # WIの割当（private-notesのcommit）  pyfltr: allow-comment
    with head.open("a", encoding="utf-8") as stream:
        stream.write("assigned\n")
    assert cache.get(1020) == [{"name": "repo", "summary": "2"}]
    # レーンの回収（登録の削除）  pyfltr: allow-comment
    record = lane_records.lanes_root() / "repo" / "develop" / "lane-01.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}", encoding="utf-8")
    cache.get(1030)
    record.unlink()
    cache.get(1040)
    cache.get(1050)
    assert calls == [1000, 1020, 1030, 1040]
    cache.get(1040 + 120)
    assert calls[-1] == 1160


def test_summaries_are_recomputed_when_a_cooldown_passes_or_a_worker_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """冷却期限を過ぎた区分と、担当の終了・再開を、ファイルの変更がなくても期限の前に反映する。  pyfltr: allow-comment

    変更前は期限（120秒）の間、冷却が明けた未割当も担当の停止も前の値のままで、同じ時点のCLIと一致しなかった。
    """
    workers = ["running"]
    monkeypatch.setattr(status, "_lane_states", lambda: tuple(workers))
    calls: list[float] = []

    def compute(now: float) -> tuple[list[status.Repository], float | None]:
        calls.append(now)
        return [{"name": "repo", "summary": str(len(calls))}], 1010.0 if now < 1010 else None

    cache = status._Cached(compute, 120, status._lane_states)  # noqa: SLF001
    cache.get(1000)
    cache.get(1009)
    assert calls == [1000]
    cache.get(1010)
    cache.get(1015)
    assert calls == [1000, 1010]
    workers[0] = "stopped"
    cache.get(1020)
    assert calls == [1000, 1010, 1020]


def test_next_cooldown_tracks_inbox_and_processing_awis() -> None:
    """区分を変える時刻は、未着手と処理中のAWIの未来の冷却期限のうち最も早いもの。  pyfltr: allow-comment"""

    def entry(state: str, kind: str, until: str) -> SimpleNamespace:
        return SimpleNamespace(state=state, metadata={"type": kind, "cooldown_until": until})

    now = datetime.datetime(2026, 12, 22, 3, 0, tzinfo=datetime.UTC).timestamp()
    rows = [
        entry("inbox", "awi", "2026-12-22T03:30:00+00:00"),
        entry("inbox", "awi", "2026-12-22T03:10:00+00:00"),
        entry("inbox", "awi", "2026-12-22T02:00:00+00:00"),
        entry("inbox", "uwi", "2026-12-22T03:05:00+00:00"),
        entry("processing", "awi", "2026-12-22T03:01:00+00:00"),
    ]
    expected = datetime.datetime(2026, 12, 22, 3, 10, tzinfo=datetime.UTC).timestamp()
    assert status._next_cooldown(rows, now) == now + 60  # noqa: SLF001
    assert status._next_cooldown(rows, now + 60) == expected  # noqa: SLF001
    assert status._next_cooldown(rows[2:], now + 60) is None  # noqa: SLF001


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
        ({"state": "processing", "ready": False, "filename": "20261207-010000-002.md"}, "inbox", True),
        ({"state": "processing", "ready": False, "filename": "20261207-010000-002.md"}, "processing", True),
        ({"state": "processing", "ready": False, "filename": "20261207-010000-002.md"}, "hold", False),
        ({"state": "processing", "ready": False, "filename": "20261207-010000-003.md"}, "inbox", False),
        ({"state": "processing", "ready": False, "filename": "20261207-010000-003.md", "elsewhere": True}, "inbox", True),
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
    ("host", "kind", "process_loop", "expected"),
    [
        ("here", "delegate", False, False),
        ("far", "delegate", False, True),
        ("far", "conversation", False, True),
        ("far", "delegate", True, True),
        ("far", "process_loop", True, True),
        ("far", "conversation", True, False),
    ],
)
def test_held_elsewhere_tells_the_work_of_another_place(
    monkeypatch: pytest.MonkeyPatch, host: str, kind: str, process_loop: bool, expected: bool
) -> None:
    """積み残しには別の場所のprocess-loopの処理中を数え、上限と要対応からは別の場所の処理中を全部除く。

    pyfltr: allow-comment
    """
    from agent_toolkit._atk import place
    from agent_toolkit._atk.wi import lease

    monkeypatch.setattr(place, "current", lambda: place.Place("here"))
    acquired = datetime.datetime(2026, 12, 21, tzinfo=datetime.UTC)
    owner = lease.Owner("a" * 16, host, lease.Kind(kind), "session", None, acquired)
    assert lease.held_elsewhere({lease.KEY: owner.to_frontmatter()}, process_loop=process_loop) is expected
    assert not lease.held_elsewhere({})
