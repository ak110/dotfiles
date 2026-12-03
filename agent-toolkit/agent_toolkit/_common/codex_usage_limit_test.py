"""Codexの上限停止をロールアウトの構造と後続turnで判定する。"""

import datetime
import json
import os
import pathlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._common import codex_usage_limit


@pytest.mark.parametrize("following", [None, "task_started", "task_complete"])
@pytest.mark.parametrize("reset", [None, 1200])
def test_rollout_stop_uses_preceding_limits_and_following_turn(
    tmp_path: pathlib.Path,
    following: str | None,
    reset: int | None,
) -> None:
    """上限失敗だけが解除待ちとなり、記録欠損時は再確認間隔を使う。"""
    # Codex 0.162.1の記録形は原WI 20261014-210511-002「実現性」の観測による。
    events = [
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {"used_percent": 100, "window_minutes": 300, "resets_at": reset},
                    "secondary": {"used_percent": 99, "window_minutes": 10080, "resets_at": 9999},
                },
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "error": {
                    "codex_error_info": "usage_limit_exceeded",
                },
            },
        },
    ]
    if following:
        events.append({"type": "event_msg", "payload": {"type": following}})
    path = tmp_path / "rollout.jsonl"
    path.write_text("\n".join(json.dumps(event) for event in events) + '\n{"partial":', encoding="utf-8")
    state = codex_usage_limit.from_rollout(path)
    if following:
        assert state is None
    else:
        assert state is not None
        assert state.resets_at == reset
        assert state.limit_type == "five_hour"
        assert state.delay_seconds(1000) == (200 if reset else 300)
        assert state.delay_seconds(1300) == 300


def test_rollout_waits_until_all_exhausted_windows_reset(tmp_path: pathlib.Path) -> None:
    """同時枯渇した窓のうち、解除が遅い窓まで待つ。"""
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(event)
            for event in [
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "primary": {"used_percent": 100, "window_minutes": 300, "resets_at": 1200},
                            "secondary": {"used_percent": 100, "window_minutes": 10080, "resets_at": 1500},
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "error": {
                            "codex_error_info": "usage_limit_exceeded",
                        },
                    },
                },
            ]
        ),
        encoding="utf-8",
    )
    state = codex_usage_limit.from_rollout(path)
    assert state is not None and state.delay_seconds(1000) == 500
    assert state.limit_type == "seven_day"


def test_rollout_skips_line_cut_inside_multibyte_character(tmp_path: pathlib.Path) -> None:
    # 2026年10月22日・23日のCodexの実記録に、マルチバイト文字の途中で終わる行があった。
    cut = json.dumps({"type": "event_msg", "payload": {"message": "時間上限"}}, ensure_ascii=False).encode("utf-8")
    events = [
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {"primary": {"used_percent": 100, "window_minutes": 300, "resets_at": 1200}},
            },
        },
        {"type": "event_msg", "payload": {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded"}}},
    ]
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(cut[: cut.index("限".encode()) + 1] + b"\n" + "\n".join(json.dumps(event) for event in events).encode())
    assert codex_usage_limit.from_rollout(path) == codex_usage_limit.UsageLimitState(1200, "five_hour")


@pytest.mark.parametrize("limit_before", [False, True])
def test_rollout_observes_same_inode_rewrite_with_unchanged_end(tmp_path: pathlib.Path, limit_before: bool) -> None:
    path = tmp_path / "rollout.jsonl"
    suffix = b'{"type":"ignored"}\n' * 4000
    limited = b'{"type":"event_msg","payload":{"type":"task_complete","error":{"codex_error_info":"usage_limit_exceeded"}}}\n'
    resumed = b'{"type":"event_msg","payload":{"type":"task_started"}}\n'
    initial, replacement = (limited, resumed) if limit_before else (resumed, limited)
    path.write_bytes(initial + suffix)
    inode = path.stat().st_ino
    assert (codex_usage_limit.from_rollout(path) is not None) is limit_before
    with path.open("r+b") as stream:
        stream.truncate(0)
        stream.write(replacement + suffix)
    assert path.stat().st_ino == inode
    assert (codex_usage_limit.from_rollout(path) is not None) is not limit_before


def test_rollout_uses_recent_outcome_without_reading_prefix(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "rollout.jsonl"
    prefix = ('{"type":"ignored","payload":"' + "時間" * 12_000 + '"}\n').encode()
    limits = {"primary": {"used_percent": 100, "window_minutes": 300, "resets_at": 1200}}
    recent = [
        {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}},
        {"type": "event_msg", "payload": {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded"}}},
    ]
    path.write_bytes(prefix + "\r\n".join(map(json.dumps, recent)).encode())

    def unexpected_full_read(_path: pathlib.Path, *, events_only: bool = False) -> None:
        pytest.fail("直近の上限と終了の記録だけで判定できるのに先頭へ戻った")

    monkeypatch.setattr(codex_usage_limit, "_records", unexpected_full_read)
    assert codex_usage_limit.from_rollout(path) == codex_usage_limit.UsageLimitState(1200, "five_hour")


def test_rollout_recovers_limits_before_recent_part(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "rollout.jsonl"
    limits = {"secondary": {"used_percent": 100, "window_minutes": 10080, "resets_at": 1200}}
    token = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}}
    path.write_bytes(
        json.dumps(token).encode()
        + b'\n{"type":"ignored"}\n' * 4000
        + b'{"type":"event_msg","payload":{"type":"task_complete","error":{"codex_error_info":"usage_limit_exceeded"}}}\n'
    )
    assert codex_usage_limit.from_rollout(path) == codex_usage_limit.UsageLimitState(1200, "seven_day")


@pytest.mark.parametrize("ignored_lines", [4, 4000])
def test_rollout_decodes_escaped_events_but_not_unrelated_records(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ignored_lines: int
) -> None:
    path = tmp_path / "rollout.jsonl"
    token = (
        rb'{"type":"event_\u006dsg","payload":{"type":"token_count","rate_limits":'
        b'{"primary":{"used_percent":100,"window_minutes":300,"resets_at":1200}}}}'
    )
    limited = (
        rb'{"type":"ignored","type":"\u0065vent_msg","payload":{"type":"task_complete","error":'
        b'{"codex_error_info":"usage_limit_exceeded"}}}'
    )
    path.write_bytes(token + b'\n{"type":"response_item","payload":{}}\n' * ignored_lines + limited)
    decoded: list[str] = []

    def loads(line: str) -> Any:
        decoded.append(line)
        return json.loads(line)

    monkeypatch.setattr(codex_usage_limit, "json", SimpleNamespace(loads=loads))
    assert codex_usage_limit.from_rollout(path) == codex_usage_limit.UsageLimitState(1200, "five_hour")
    assert 2 <= len(decoded) <= 3
    assert all("response_item" not in line for line in decoded)


def test_rollout_monitor_rereads_only_when_the_record_changes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(b'{"type":"ignored"}\n' * 4000)
    read = codex_usage_limit._records  # pylint: disable=protected-access
    scanned: list[pathlib.Path] = []

    def count_read(path: pathlib.Path, *, events_only: bool = False) -> Iterator[dict[str, Any]]:
        scanned.append(path)
        return read(path, events_only=events_only)

    def now_ns() -> int:
        return path.stat().st_ctime_ns + 3_000_000_000

    monkeypatch.setattr(codex_usage_limit, "_records", count_read)
    monkeypatch.setattr(codex_usage_limit, "time", SimpleNamespace(time_ns=now_ns))
    monitor = codex_usage_limit.RolloutMonitor()
    for _ in range(4):
        assert monitor.check(path) is None
    assert scanned == [path]
    with path.open("ab") as stream:
        stream.write(
            b'{"type":"event_msg","payload":{"type":"task_complete","error":{"codex_error_info":"usage_limit_exceeded"}}}\n'
        )
    assert monitor.check(path) == codex_usage_limit.UsageLimitState(None)
    assert scanned == [path, path]


def test_rollout_monitor_does_not_reuse_recent_second_precision_stamp(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollout.jsonl"
    limited = b'{"type":"event_msg","payload":{"type":"task_complete","error":{"codex_error_info":"usage_limit_exceeded"}}}\n'
    path.write_bytes(b" " * (len(limited) - 1) + b"\n")
    stat = path.stat()
    second = 1_000_000_000
    clock = stat.st_ctime_ns // second * second
    stamp = (stat.st_dev, stat.st_ino, stat.st_size, clock, clock)
    monkeypatch.setattr(codex_usage_limit, "_version", lambda _stat: stamp)
    monkeypatch.setattr(codex_usage_limit, "time", SimpleNamespace(time_ns=lambda: clock))
    monitor = codex_usage_limit.RolloutMonitor()
    assert monitor.check(path) is None
    path.write_bytes(limited)
    assert monitor.check(path) == codex_usage_limit.UsageLimitState(None)


def _write_rollout(path: pathlib.Path, events: list[dict[str, Any]], *, mtime: float | None = None) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


@pytest.mark.parametrize("stale_count", [1, 8])
def test_session_rollout_opens_only_records_written_since_start(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stale_count: int
) -> None:
    started_at = datetime.datetime(2026, 11, 19, 12, tzinfo=datetime.UTC).timestamp()
    cwd = tmp_path / "work"
    sessions = tmp_path / "sessions"
    meta = {
        "type": "session_meta",
        "payload": {"cwd": str(cwd), "originator": "codex-tui", "timestamp": "2026-11-01T00:00:00+00:00"},
    }
    for index in range(stale_count):
        _write_rollout(sessions / f"2026/11/01/rollout-stale-{index}.jsonl", [meta], mtime=started_at - 3600)
    resumed = _write_rollout(
        sessions / "2026/11/01/rollout-resumed.jsonl",
        [meta, {"type": "event_msg", "timestamp": "2026-11-19T12:00:05+00:00", "payload": {"type": "task_started"}}],
        mtime=started_at + 5,
    )
    opened: list[pathlib.Path] = []
    path_open = pathlib.Path.open

    def tracking_open(self: pathlib.Path, *args: Any, **kwargs: Any) -> Any:
        if self.is_relative_to(sessions):
            opened.append(self)
        return path_open(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", tracking_open)
    assert codex_usage_limit.find_session_rollout(cwd, started_at, codex_home=tmp_path) == resumed
    assert opened == [resumed]


@pytest.mark.parametrize(
    ("thread_id", "day"),
    [
        ("01a1b5e1-3e00-7000-8000-000000000000", "2026/11/07"),
        ("01a1b5e1-3e00-7000-8000-000000000000", "2026/09/30"),
        ("55555555-5555-4555-8555-555555555555", "2026/09/30"),
    ],
)
def test_usage_limit_is_read_from_thread_record(tmp_path: pathlib.Path, thread_id: str, day: str) -> None:
    _write_rollout(tmp_path / "sessions/2026/11/07/rollout-2026-11-07T12-00-00-other.jsonl", [])
    _write_rollout(
        tmp_path / f"sessions/{day}/rollout-2026-11-07T12-00-00-{thread_id}.jsonl",
        [
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {"primary": {"used_percent": 100, "window_minutes": 300, "resets_at": 1200}},
                },
            },
            {"type": "event_msg", "payload": {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded"}}},
        ],
    )
    assert codex_usage_limit.from_thread(thread_id, codex_home=tmp_path) == codex_usage_limit.UsageLimitState(1200, "five_hour")
