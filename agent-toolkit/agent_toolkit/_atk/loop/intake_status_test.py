import argparse
import datetime
import json
import pathlib

import pytest

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import cli, intake_status, runner, service, state_file
from agent_toolkit._atk.serve import process_loop_status, wi_operations
from agent_toolkit._atk.wi import cli as wi_cli
from agent_toolkit._common import state_paths

_PREFIX = "改善点の受付: "


@pytest.fixture
def intake_directory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    directory = tmp_path / "intake-state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: directory)
    monkeypatch.setattr(wi_cli._private_notes, "default_private_notes", lambda _home: tmp_path / "notes")
    monkeypatch.setattr(runner, "root", lambda: tmp_path / "supervisor")
    monkeypatch.setattr(state_file, "is_running", lambda _path: True)
    monkeypatch.setattr(state_file, "read_heartbeat", lambda _path: {"pid": 1})
    monkeypatch.setattr(state_file, "read", lambda _path: {})
    monkeypatch.setattr(service, "status_line", lambda: None)
    monkeypatch.setattr(cli, "claude_guard_line", lambda _now: "合成の保護表示")
    monkeypatch.setattr(cli, "print_throughput", lambda _notes, _now, **_kwargs: None)
    return directory


def _waiting(reason: str) -> dict:
    return {"decision": {"status": "waiting", "reason": reason}}


def _status_intake_line(capsys: pytest.CaptureFixture[str], directory: pathlib.Path, text: str | None) -> str:
    path = directory / "improvement-intake.json"
    mtime = None
    if text is not None:
        directory.mkdir()
        path.write_text(text, encoding="utf-8")
        mtime = path.stat().st_mtime_ns
    result = wi_cli._process_loop_status(argparse.Namespace(json=False, local=True), directory.parent)
    assert result == 0
    out = capsys.readouterr().out
    if text is None:
        assert not directory.exists()
    else:
        assert [p.name for p in directory.iterdir()] == [path.name]
        assert path.read_text(encoding="utf-8") == text and path.stat().st_mtime_ns == mtime
    (line,) = [msg for msg in out.splitlines() if msg.startswith(_PREFIX)]
    return line


def test_process_loop_status_shows_intake_counts_and_earliest_review_across_offsets(
    intake_directory: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = {
        "unprocessed": {},
        "unprocessed-null": {"decision": None},
        "older-in-utc": _waiting("説明。見直し時刻: 2026-12-12 10:30+09:00。内部の理由本文"),
        "later-in-utc": _waiting("次回の見直しは 2026-12-12T02:00Z"),
        "done": {"decision": {"status": "covered", "reason": "見直し時刻: 2026-12-11T10:00+09:00"}},
    }
    line = _status_intake_line(capsys, intake_directory, json.dumps(rows, ensure_ascii=False))
    assert "未処置・保留 4件（処置なし 2件、保留 2件）" in line
    assert "最早の見直し時刻: 2026-12-12 10:30:00+09:00" in line
    assert "未確認" not in line and "内部の理由本文" not in line and "2026-12-11" not in line


@pytest.mark.parametrize(
    "known",
    [
        "観測「引用」済み。見直し時刻: 2026-12-18T10:00:00+09:00",
        "観測「引用」済み。\n見直し時刻: 2026-12-18T10:00:00+09:00",
        "We'll wait。見直し時刻: 2026-12-18T10:00:00+09:00",
        "We’ll wait。\n見直し時刻: 2026-12-18T10:00:00+09:00",
        "> 前回の引用\n\n見直し時刻: 2026-12-18T10:00:00+09:00",
        "「古い例。見直し時刻: 2026-12-11T00:00+09:00。」\n見直し時刻: 2026-12-18T10:00:00+09:00",
        "以前の例。\n~~~\n見直し時刻: 2026-12-11T00:00+09:00\n~~~\n見直し時刻: 2026-12-18T10:00:00+09:00",
    ],
)
def test_process_loop_status_accepts_a_clear_review_clause_outside_examples(
    intake_directory: pathlib.Path, capsys: pytest.CaptureFixture[str], known: str
) -> None:
    line = _status_intake_line(capsys, intake_directory, json.dumps({"id": _waiting(known)}, ensure_ascii=False))
    assert "最早の見直し時刻: 2026-12-18 10:00:00+09:00" in line
    assert "未確認" not in line and "2026-12-11" not in line


@pytest.mark.parametrize(
    "uncertain",
    [
        "観測時刻: 2026-12-11T00:00+09:00",
        "見直し時刻: 2026-12-11 00:00",
        "見直しは明日",
        "見直し時刻: 2026-12-11T00:00+09:00。見直し時刻: 来週",
        "「引用。見直し時刻: 2026-12-11T00:00+09:00。」",
        "メモ。\n> 見直し時刻: 2026-12-11T00:00+09:00",
        "> 前回の引用\n見直し時刻: 2026-12-11T00:00+09:00",
        "'We'll wait。見直し時刻: 2026-12-11T00:00+09:00。'",
        "~~~\n見直し時刻: 2026-12-11T00:00+09:00\n~~~",
        "例を示す。\n\n    見直し時刻: 2026-12-11T00:00+09:00",
        "例を示す。\n\n\t見直し時刻: 2026-12-11T00:00+09:00",
        "``例。`コード`。見直し時刻: 2026-12-11T00:00+09:00。``",
        "「説明。『引用。\n見直し時刻: 2026-12-11T00:00+09:00』。」",
        "見直し時刻: 2026-12-11T00:00+09:99",
        "見直し時刻: 2026-12-11T00:00+09:00にするかは未定",
    ],
)
def test_process_loop_status_labels_the_earliest_confirmed_review_without_guessing(
    intake_directory: pathlib.Path, capsys: pytest.CaptureFixture[str], uncertain: str
) -> None:
    rows = {"known": _waiting("見直し時刻: 2026-12-18T09:00+09:00"), "unknown": _waiting(uncertain)}
    line = _status_intake_line(capsys, intake_directory, json.dumps(rows, ensure_ascii=False))
    assert "未処置・保留 2件（処置なし 0件、保留 2件）" in line
    assert "確認できた範囲で最早の見直し時刻: 2026-12-18 09:00:00+09:00" in line
    assert "条件未設定 1件" in line and "2026-12-11" not in line


@pytest.mark.parametrize("precedes_fence", ["", "> 前回の引用\n"])
@pytest.mark.parametrize("fence", ["~~~", "```"])
@pytest.mark.parametrize("blank_inside", ["", "\n"])
@pytest.mark.parametrize("has_actual", [False, True])
def test_process_loop_status_uses_only_the_review_time_outside_a_fenced_example(
    intake_directory: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    precedes_fence: str,
    fence: str,
    blank_inside: str,
    has_actual: bool,
) -> None:
    example = "見直し時刻: 2026-12-18T10:00:00+09:00"
    actual = "\n見直し時刻: 2026-12-20T11:00:00+09:00" if has_actual else ""
    reason = f"{precedes_fence}{fence}text\n{blank_inside}{example}\n{fence}{actual}"
    line = _status_intake_line(capsys, intake_directory, json.dumps({"id": _waiting(reason)}, ensure_ascii=False))
    assert "2026-12-18" not in line
    if has_actual:
        assert "最早の見直し時刻: 2026-12-20 11:00:00+09:00" in line
        assert "未確認" not in line
    else:
        assert "条件未設定 1件" in line and "最早" not in line


@pytest.mark.parametrize(("open_tag", "close_tag"), [("<blockquote>", "</blockquote>"), ("<pre>", "</pre>")])
def test_process_loop_status_preserves_the_plain_review_line_after_an_html_example(
    intake_directory: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    open_tag: str,
    close_tag: str,
) -> None:
    reason = f"{open_tag}\n見直し時刻: 2026-12-18T10:00:00+09:00\n{close_tag}\n\n見直し時刻: 2026-12-20T11:00:00+09:00"
    line = _status_intake_line(capsys, intake_directory, json.dumps({"id": _waiting(reason)}, ensure_ascii=False))
    assert "最早の見直し時刻: 2026-12-20 11:00:00+09:00" in line
    assert "2026-12-18" not in line and "未確認" not in line


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (None, "未処置・保留 0件"),
        ("{}", "未処置・保留 0件"),
        ("{", "未確認（受付記録を読めないか形式が不正）"),
        ("[]", "未確認（受付記録を読めないか形式が不正）"),
        ('{"broken": []}', "未確認（受付記録を読めないか形式が不正）"),
        ('{"broken": {"decision": {"status": 42}}}', "未確認（受付記録を読めないか形式が不正）"),
        ('{"broken": {"decision": {"status": "new-status"}}}', "未確認（受付記録を読めないか形式が不正）"),
    ],
)
def test_process_loop_status_distinguishes_empty_from_unreadable(
    intake_directory: pathlib.Path, capsys: pytest.CaptureFixture[str], payload: str | None, expected: str
) -> None:
    assert expected in _status_intake_line(capsys, intake_directory, payload)


def test_process_loop_status_shows_unknown_when_a_waiting_review_has_no_readable_time(
    intake_directory: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    line = _status_intake_line(capsys, intake_directory, json.dumps({"id": _waiting("保留中")}, ensure_ascii=False))
    assert "条件未設定 1件" in line and "最早" not in line


def test_process_loop_status_preserves_subsecond_precision(
    intake_directory: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = {"id": _waiting("見直し予定: 2026-12-18T00:00:00.001Z")}
    line = _status_intake_line(capsys, intake_directory, json.dumps(rows, ensure_ascii=False))
    assert "最早の見直し時刻: 2026-12-18 00:00:00.001000+00:00" in line


def test_process_loop_status_reports_unreadable_without_creating_the_missing_directory(
    intake_directory: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = pathlib.Path.read_text

    def deny_intake(path: pathlib.Path, *args, **kwargs) -> str:
        if path == intake_directory / "improvement-intake.json":
            raise PermissionError("表示してはいけない合成パス")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", deny_intake)
    line = _status_intake_line(capsys, intake_directory, None)
    assert "未確認（受付記録を読めないか形式が不正）" in line
    assert "表示してはいけない合成パス" not in line


def test_process_loop_status_json_does_not_read_the_intake(
    intake_directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unexpected_state_path() -> pathlib.Path:
        pytest.fail("従来の--jsonで受付の保存場所を参照した")

    monkeypatch.setattr(place, "current", lambda: place.Place("circe", "eco", "Linux"))
    monkeypatch.setattr(state_paths, "state_dir", unexpected_state_path)
    monkeypatch.setattr(wi_operations, "Operations", lambda _notes: object())
    monkeypatch.setattr(process_loop_status, "collect", lambda *_args: {"ready": 7})
    args = argparse.Namespace(json=True, at=1796562000, previous=None, local=True)
    assert wi_cli._process_loop_status(args, intake_directory.parent) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ready": 7,
        "places": [{"place": "eco@circe", "local": True, "state": "running"}],
    }
    assert not intake_directory.exists()


def test_status_counts_ready_and_unset_without_exposing_event_details(
    intake_directory: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = {
        key: {
            "decision": {"status": "waiting", "reason": "内部の判断", "reconsideration": condition},
        }
        for key, condition in {
            "past": {"kind": "time", "at": "2000-01-01T00:00:00Z"},
            "future": {"kind": "time", "at": "2090-01-01T00:00:00Z"},
            "ready": {"kind": "event", "event": "mr:sample/1", "evidence": "audit:123", "recorded_at": "2026-12-01T00:00:00Z"},
            "pending": {"kind": "event", "event": "mr:sample/2"},
            "future-event": {
                "kind": "event",
                "event": "mr:sample/3",
                "evidence": "audit:123",
                "recorded_at": "2090-01-01T00:00:00Z",
            },
            "malformed": {"kind": "time", "at": "2026-12-17T10:00:00"},
        }.items()
    }
    rows["legacy"] = _waiting("見直し時刻: 2000-01-01T00:00:00Z")
    rows["unset"] = _waiting("時刻なし")
    line = _status_intake_line(capsys, intake_directory, json.dumps(rows, ensure_ascii=False))
    assert "保留 8件" in line
    assert "再開可 3件" in line and "条件未設定 2件" in line
    assert not any(value in line for value in ("内部の判断", "mr:sample/", "audit:123"))


@pytest.mark.parametrize("valid_reference", [False, True])
@pytest.mark.parametrize("dated", [False, True])
@pytest.mark.parametrize("has_evidence", [False, True])
def test_event_needs_a_known_reference_and_explicit_evidence(valid_reference: bool, dated: bool, has_evidence: bool) -> None:
    condition = {
        "kind": "event",
        "event": "mr:sample/1" if valid_reference else "",
        "recorded_at": "2026-12-17T10:00:00Z" if dated else None,
        "evidence": "audit:123" if has_evidence else None,
    }
    decision = {"reason": "見直し時刻: 2000-01-01T00:00:00Z", "reconsideration": condition}
    expected = "unset" if not valid_reference else "ready" if dated and has_evidence else "pending"
    assert intake_status.reconsideration(decision, datetime.datetime(2026, 12, 17, 10, tzinfo=datetime.UTC)) == (expected, None)


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        ("2026-12-17T19:00:00+09:00", "ready"),
        ("2026-12-17T19:00:00.000001+09:00", "pending"),
        ("2026-12-17T19:00:00", "unset"),
    ],
)
def test_structured_time_uses_its_own_offset_and_not_the_legacy_reason(at: str, expected: str) -> None:
    condition = {"kind": "time", "at": at}
    decision = {"reason": "見直し時刻: 2000-01-01T00:00:00Z", "reconsideration": condition}
    assert intake_status.reconsideration(decision, datetime.datetime(2026, 12, 17, 10, tzinfo=datetime.UTC))[0] == expected


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("2026-12-17T18:59:59.999999+09:00", "ready"),
        ("2026-12-17T19:00:00+09:00", "ready"),
        ("2026-12-17T19:00:00.000001+09:00", "pending"),
        ("2026-12-17T19:00:00", "pending"),
    ],
)
def test_event_evidence_only_counts_as_of_the_observation_time(stamp: str, expected: str) -> None:
    condition = {"kind": "event", "event": "mr:example/1", "evidence": "audit:123", "recorded_at": stamp}
    now = datetime.datetime(2026, 12, 17, 10, tzinfo=datetime.UTC)
    assert intake_status.reconsideration({"reconsideration": condition}, now) == (expected, None)
    assert condition["evidence"] == "audit:123"
