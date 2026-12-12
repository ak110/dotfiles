from __future__ import annotations

import pathlib

import pytest
import session_review_evidence as evidence
from agent_toolkit._common import display_time
from agent_toolkit._testing.helpers import _write_transcript
from agent_toolkit._testing.session_evidence_support import local_time_transcript, read_jsonl, timestamped_entry


def test_without_observation_boundary_output_is_unchanged(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            timestamped_entry("2026-09-01T00:00:01Z", "先行記録"),
            timestamped_entry("2026-09-01T00:00:03Z", "後続記録"),
        ],
    )

    assert evidence.main([str(transcript)]) == 0

    assert [event["text"] for event in read_jsonl(capsys)] == ["先行記録", "後続記録"]


def test_elapsed_until_returns_seconds_from_first_record(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            timestamped_entry("2026-09-01T00:00:01Z", "開始"),
            timestamped_entry("2026-09-01T00:00:03Z", "終了"),
        ],
    )

    assert evidence.main([str(transcript), "--elapsed-until", "2026-09-01T00:01:01Z"]) == 0

    assert read_jsonl(capsys) == [
        {
            "kind": "session-elapsed",
            "start": display_time.local_iso("2026-09-01T00:00:01Z"),
            "until": display_time.local_iso("2026-09-01T00:01:01Z"),
            "elapsed_seconds": 60,
        }
    ]


def test_elapsed_until_with_observation_boundary_keeps_same_result(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            timestamped_entry("2026-09-01T00:00:01Z", "開始"),
            timestamped_entry("2026-09-01T00:00:03Z", "境界後"),
        ],
    )
    elapsed_args = [str(transcript), "--elapsed-until", "2026-09-01T00:01:01Z"]

    assert evidence.main(elapsed_args) == 0
    without_boundary = read_jsonl(capsys)
    assert evidence.main([*elapsed_args, "--observation-boundary", "2026-09-01T00:00:02Z"]) == 0

    assert read_jsonl(capsys) == without_boundary


@pytest.mark.parametrize(
    ("first", "args", "message"),
    [
        ("2026-09-01T00:00:01Z", ["--observation-boundary", "not-a-timestamp"], "観測境界が不正: not-a-timestamp"),
        (
            "2026-09-01T00:00:01Z",
            ["--elapsed-until", "2026-09-01T00:00:02Z", "--observation-boundary", "not-a-timestamp"],
            "観測境界が不正: not-a-timestamp",
        ),
        ("2026-09-01T00:00:01Z", ["--elapsed-until", "not-a-timestamp"], "経過時間の終端が不正: not-a-timestamp"),
        (None, ["--elapsed-until", "2026-09-01T00:00:01Z"], "経過時間を算出できる記録が無い: {transcript}"),
        (
            "2026-09-01T00:00:02Z",
            ["--elapsed-until", "2026-09-01T00:00:01Z"],
            "経過時間の終端が最初のレコードより前: 2026-09-01T00:00:01Z",
        ),
    ],
)
def test_invalid_elapsed_or_boundary_returns_exit_code_two(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], first: str | None, args: list[str], message: str
) -> None:
    transcript = _write_transcript(tmp_path, [timestamped_entry(first, "記録")])

    assert evidence.main([str(transcript), *args]) == 2

    assert read_jsonl(capsys) == [{"kind": "error", "text": message.format(transcript=transcript)}]


@pytest.mark.usefixtures("local_time_jst")
def test_elapsed_until_without_timezone_is_local_time(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = local_time_transcript(tmp_path)

    assert evidence.main([str(transcript), "--elapsed-until", "2026-10-07T00:01:00"]) == 0
    (naive,) = read_jsonl(capsys)
    assert evidence.main([str(transcript), "--elapsed-until", "2026-10-07T00:01:00+09:00"]) == 0
    (offset,) = read_jsonl(capsys)

    assert naive["elapsed_seconds"] == offset["elapsed_seconds"] == 120
