from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import commands
from agent_toolkit._testing.agents_server_commands_support import _write_jsonl

_CUTOFF = "2026-12-19T09:00:00.123456100+09:00"
_SAME = "2026-12-19T00:00:00.1234561Z"
_AFTER = "2026-12-19T00:00:00.123456101Z"


def _message(stamp: str | None, text: str) -> dict:
    return {"type": "user", "timestamp": stamp, "message": {"content": text}}


@pytest.mark.parametrize("verbose", [False, True])
def test_since_selects_later_events_in_record_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], verbose: bool
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _write_jsonl(
        tmp_path / "projects" / "sample" / "sample-audit.jsonl",
        [
            _message(_AFTER, "one-nanosecond-later"),
            _message("2026-12-18T23:00:00Z", "earlier"),
            _message(_SAME, "equal-in-utc"),
            _message(None, "undated"),
            _message("bad", "invalid"),
            _message("2026-12-20T00:00:00", "naive"),
            {"type": "assistant", "timestamp": _AFTER, "message": {"content": [{"type": "tool_use", "name": "fixture-tool"}]}},
            _message("2026-12-19T02:00:00Z", "last"),
        ],
    )
    with pytest.raises(SystemExit) as result:
        atk.main(["agents", "logs", "sample-audit", "--since", _CUTOFF, *(["--verbose"] if verbose else [])])
    assert result.value.code == 0
    output = capsys.readouterr().out
    assert [line.split("] ", 1)[1] for line in output.splitlines() if line] == [
        "user: one-nanosecond-later",
        *(["tool_call: fixture-tool"] if verbose else []),
        "user: last",
    ]


def test_since_applies_to_followed_events(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    path = tmp_path / "projects" / "fixture" / "follow-audit.jsonl"
    _write_jsonl(path, [_message(_SAME, "first-old")])
    appended = False

    def append_then_stop(_duration: float) -> None:
        nonlocal appended
        if appended:
            raise KeyboardInterrupt
        with path.open("a", encoding="utf-8") as stream:
            for stamp, text in [(_SAME, "appended-old"), (_AFTER, "appended-new")]:
                print(json.dumps(_message(stamp, text)), file=stream)
        appended = True

    monkeypatch.setattr(commands.time, "sleep", append_then_stop)
    with pytest.raises(SystemExit) as result:
        atk.main(["agents", "logs", "follow-audit", "--since", _CUTOFF, "--follow"])
    assert result.value.code == 0
    assert [line.split("] ", 1)[1] for line in capsys.readouterr().out.splitlines() if line] == ["user: appended-new"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["sample-audit", "--since", "2026-12-19T09:00:00"],
        ["sample-audit", "--since", "2026-12-19T09:00:00+09:61"],
        ["sample-audit", "--since", "2026-13-19T09:00:00Z"],
        ["--all", "--since", _CUTOFF],
        ["sample-audit", "--format", "markdown", "--since", _CUTOFF],
        ["sample-audit", "--output-dir", "example", "--since", _CUTOFF],
    ],
)
def test_since_validates_scope_and_time(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as result:
        atk.main(["agents", "logs", *arguments])
    assert result.value.code == 2
    stderr = capsys.readouterr().err
    assert ("秒と時差" if arguments[-1] != _CUTOFF else "text標準出力用") in stderr
