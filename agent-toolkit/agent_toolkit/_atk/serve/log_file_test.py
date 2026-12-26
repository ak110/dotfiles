import contextlib
import datetime
import io
import logging
import os
import pathlib
import subprocess
import sys
import typing
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_toolkit._atk.serve import cli, log_file
from agent_toolkit._atk.wi import sync
from agent_toolkit._common import log_files, state_paths

_NOW = datetime.datetime(2026, 12, 23, 12, 0, 0)


@pytest.fixture(autouse=True)
def _state(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_journal_available", lambda: False)


def _write(*lines: str, suffix: str = "") -> None:
    target = pathlib.Path(f"{log_file.path()}{suffix}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as stream:
        stream.writelines(line + "\n" for line in lines)


@pytest.mark.windows
def test_logs_of_a_stopped_server_are_readable(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setattr(sync, "ensure_environment", lambda _home: tmp_path)

    def crash(coroutine: typing.Coroutine[typing.Any, typing.Any, None]) -> None:
        coroutine.close()
        logging.getLogger("hypercorn.error").warning("サーバーの診断")
        print("失敗: 同期できない\n次の操作: 接続を確かめる token=fixture-value", file=sys.stderr)
        raise OSError("ポートを使えない")

    monkeypatch.setattr(cli.asyncio, "run", crash)
    with pytest.raises(OSError, match="ポート"):
        cli.run(host="127.0.0.1", port=28766, home=tmp_path)
    console = capsys.readouterr().err
    assert console.count("同期できない") == console.count("サーバーの診断") == 1

    assert cli.show_logs() == 0
    shown = capsys.readouterr().out
    for text in ("http://127.0.0.1:28766/", "サーバーの診断", "失敗: 同期できない", "異常終了", "OSError: ポートを使えない"):
        assert shown.count(text) == 1
    assert "fixture-value" not in shown

    assert cli.show_logs(since="today", priority="err") == 0
    errors = capsys.readouterr().out
    assert "同期できない" in errors and "次の操作: 接続を確かめる" in errors and "OSError: ポートを使えない" in errors
    assert "配信します" not in errors and "サーバーの診断" not in errors


def test_missing_file_and_unknown_options_explain_the_next_action(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.show_logs() == 1
    assert str(log_file.path()) in capsys.readouterr().err
    _write("2026-12-23 09:00:00,000 name INFO 記録")
    for since, priority in (("いつか", None), (None, "bad")):
        assert cli.show_logs(since=since, priority=priority) == 1
        error = capsys.readouterr().err
        assert "解釈できない" in error and "次の操作" in error


def test_default_shows_the_last_lines_across_generations(capsys: pytest.CaptureFixture[str]) -> None:
    _write(*(f"2026-12-23 08:00:00,000 name INFO 前{index}" for index in range(80)), suffix=".1")
    _write(*(f"2026-12-23 09:00:00,000 name INFO 後{index}" for index in range(80)))
    log_file.show()
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == log_file.TAIL_LINES
    assert lines[0].endswith("前60") and lines[-1].endswith("後79")
    log_file.show(since="2026-12-23")
    assert len(capsys.readouterr().out.splitlines()) == 160


def test_follow_continues_across_rotation(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(log_file, "MAX_BYTES", 300)
    handler = log_file.open_handler()
    steps = iter(range(4))

    def emit(message: str) -> None:
        handler.handle(logging.LogRecord("name", logging.WARNING, "", 0, message, None, None))

    def wait(_seconds: float) -> None:
        step = next(steps, None)
        if step is None:
            raise KeyboardInterrupt
        for part in range(2):
            emit(f"追加{step}-{part} " + "x" * 80)

    monkeypatch.setattr(log_file.time, "sleep", wait)
    emit("最初")
    try:
        assert cli.show_logs(follow=True) == 0
    finally:
        handler.close()
    assert pathlib.Path(f"{log_file.path()}.1").exists()
    shown = [line.split()[4] for line in capsys.readouterr().out.splitlines()]
    assert shown == ["最初", *(f"追加{step}-{part}" for step in range(4) for part in range(2))]


_FOLLOW_IN_A_PIPE = """
import pathlib
import sys

from agent_toolkit import atk
from agent_toolkit._atk.serve import cli
from agent_toolkit._common import state_paths

state = pathlib.Path(sys.argv[1])
state_paths.state_dir = lambda: state
cli._journal_available = lambda: False
sys.argv = ["atk", "serve", "logs", "-f"]
atk._run_cli()
"""


@pytest.mark.windows
def test_a_piped_follow_shows_existing_lines_and_ends_quietly_with_its_reader(tmp_path: pathlib.Path) -> None:
    _write("2026-12-23 09:00:00,000 name INFO existing")
    with (
        subprocess.Popen(
            [sys.executable, "-c", _FOLLOW_IN_A_PIPE, str(tmp_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as child,
        ThreadPoolExecutor(1) as reader,
    ):
        assert child.stdout is not None and child.stderr is not None
        try:
            assert "existing" in reader.submit(child.stdout.readline).result(timeout=30)
            child.stdout.close()
            _write("2026-12-23 09:00:01,000 name INFO appended")
            child.wait(timeout=30)
            error = child.stderr.read()
        finally:
            child.kill()
    assert "ログを開けません" not in error and "Traceback" not in error, error


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("today", datetime.datetime(2026, 12, 23)),
        ("yesterday", datetime.datetime(2026, 12, 22)),
        ("2026-12-20", datetime.datetime(2026, 12, 20)),
        ("2026-12-20 09:30", datetime.datetime(2026, 12, 20, 9, 30)),
        ("9:30", datetime.datetime(2026, 12, 23, 9, 30)),
        ("-1h", datetime.datetime(2026, 12, 23, 11)),
        ("2 hours 30min ago", datetime.datetime(2026, 12, 23, 9, 30)),
        ("@0", datetime.datetime.fromtimestamp(0)),
        ("2026-12-20 00:00:00 UTC", datetime.datetime(2026, 12, 20, tzinfo=datetime.UTC).astimezone().replace(tzinfo=None)),
    ],
)
def test_since_accepts_journalctl_forms(value: str, expected: datetime.datetime) -> None:
    assert log_file.parse_since(value, _NOW) == expected


@pytest.mark.parametrize(
    ("value", "expected"), [("err", (0, 3)), ("4", (0, 4)), ("err..warning", (3, 4)), ("info..crit", (2, 6))]
)
def test_priority_accepts_journalctl_forms(value: str, expected: tuple[int, int]) -> None:
    assert log_file.parse_priority(value) == expected


def test_failure_to_write_the_log_is_reported_without_repeating(tmp_path: pathlib.Path) -> None:
    console = io.StringIO()
    handler = log_files.LogFileHandler(tmp_path / "missing" / "serve.log")
    try:
        with contextlib.redirect_stderr(log_files.StderrRecorder(console, handler)):
            print("失敗: 保存できない", file=sys.stderr)
    finally:
        handler.close()
    assert console.getvalue().count("失敗: 保存できない\n") == 1
    assert console.getvalue().count("--- Logging error ---") == 1


@pytest.mark.parametrize("connected", [True, False])
def test_journal_receives_the_severity_of_every_line(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, connected: bool
) -> None:
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setattr(sync, "ensure_environment", lambda _home: tmp_path)

    def crash(coroutine: typing.Coroutine[typing.Any, typing.Any, None]) -> None:
        coroutine.close()
        logging.getLogger("hypercorn.error").warning("サーバーの警告")
        try:
            raise ValueError("要求の失敗")
        except ValueError:
            logging.getLogger("hypercorn.error").exception("要求を処理できない")
        print("失敗: 同期できない\n次の操作: 接続を確かめる", file=sys.stderr)
        raise OSError("ポートを使えない")

    monkeypatch.setattr(cli.asyncio, "run", crash)
    output = tmp_path / "stderr.txt"
    with output.open("w", encoding="utf-8") as stream:
        stat = os.fstat(stream.fileno())
        monkeypatch.setenv("JOURNAL_STREAM", f"{stat.st_dev}:{stat.st_ino if connected else stat.st_ino + 1}")
        monkeypatch.setattr(sys, "stderr", stream)
        with pytest.raises(OSError, match="ポート"):
            cli.run(host="127.0.0.1", port=28766, home=tmp_path)
    lines = output.read_text(encoding="utf-8").splitlines()
    assert all("<" not in line[:1] for line in log_file.path().read_text(encoding="utf-8").splitlines())
    if not connected:
        assert lines and not any(line.startswith("<") for line in lines)
        return
    assert all(line.startswith(("<3>", "<4>", "<6>")) for line in lines)
    assert [line[:3] for line in lines if "配信します" in line or "サーバーの警告" in line] == ["<6>", "<4>"]
    errors = [line[3:] for line in lines if line.startswith("<3>")]
    for text in (
        "要求を処理できない",
        "ValueError: 要求の失敗",
        "失敗: 同期できない",
        "次の操作: 接続",
        "OSError: ポートを使えない",
    ):
        assert sum(text in line for line in errors) == 1
    assert errors.count("Traceback (most recent call last):") == 2
