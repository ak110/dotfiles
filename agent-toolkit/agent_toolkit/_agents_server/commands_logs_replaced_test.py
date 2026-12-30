from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import commands
from agent_toolkit._common import agents_db
from agent_toolkit._testing.agents_server_commands_support import _write_jsonl

# 並びが会話のIDの順ではなく替わった順であることを見分けるため、IDは逆順にする。 pyfltr: allow-comment(判断の理由)
_CONVERSATIONS = ("cccc-first", "bbbb-second", "aaaa-third")


def _path(home: pathlib.Path, conversation: str) -> pathlib.Path:
    return home / "projects" / "sample" / f"{conversation}.jsonl"


@pytest.fixture(name="agent_id")
def _agent_id(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    for hour, conversation in enumerate(_CONVERSATIONS, 6):
        _write_jsonl(
            _path(tmp_path, conversation),
            [
                {"type": "user", "timestamp": f"2026-12-25T{hour:02}:{minute}:00Z", "message": {"content": text}}
                for minute, text in (("00", f"{conversation}-開始"), ("30", f"{conversation}-終了"))
            ],
        )
    columns = {"owner_root": "root", "owner_writer": "root.json", "cwd": "/", "plugin_root": "/", "launcher": "root"}
    with agents_db.connect() as connection:
        agent_id = agents_db.adopt(connection, _CONVERSATIONS[0], caller={}, resume={}, row={"turn_seq": 1}, **columns)
        for conversation in _CONVERSATIONS[1:]:
            agents_db.update(connection, agent_id, conv_id=conversation)
    return agent_id


def _logs(*argv: str) -> None:
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", *argv])


def _lines(output: str) -> list[str]:
    return [line.split("] ", 1)[1].split(": ", 1)[1] if line.startswith("[") else line for line in output.splitlines() if line]


def _boundary(previous: str, following: str) -> str:
    return f"--- 会話が替わった: {previous} → {following} ---"


@pytest.mark.parametrize("options", [[], ["--verbose"]])
def test_agent_shows_every_conversation_in_order(agent_id: str, capsys: pytest.CaptureFixture[str], options: list[str]) -> None:
    first, second, third = _CONVERSATIONS
    _logs(agent_id, *options)
    assert _lines(capsys.readouterr().out) == [
        f"{first}-開始",
        f"{first}-終了",
        _boundary(first, second),
        f"{second}-開始",
        f"{second}-終了",
        _boundary(second, third),
        f"{third}-開始",
        f"{third}-終了",
    ]


def test_since_covers_earlier_conversations(agent_id: str, capsys: pytest.CaptureFixture[str]) -> None:
    _, second, third = _CONVERSATIONS
    _logs(agent_id[:11], "--since", "2026-12-25T07:10:00Z")
    assert _lines(capsys.readouterr().out) == [
        f"{second}-終了",
        _boundary(second, third),
        f"{third}-開始",
        f"{third}-終了",
    ]


def test_markdown_covers_every_conversation(agent_id: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    first, second, third = _CONVERSATIONS
    _logs(agent_id, "--format", "markdown")
    output = capsys.readouterr().out
    marks = [f"{first}-終了", _boundary(first, second), f"{second}-開始", _boundary(second, third), f"{third}-終了"]
    assert sorted(marks, key=output.index) == marks

    _logs(agent_id, "--format", "markdown", "--output-dir", str(tmp_path / "saved"))
    saved = [path.read_text(encoding="utf-8") for path in sorted((tmp_path / "saved").iterdir())]
    assert [f"{name}-開始" in text for name, text in zip(_CONVERSATIONS, saved, strict=True)] == [True] * 3


def test_conversation_identifier_shows_only_that_conversation(agent_id: str, capsys: pytest.CaptureFixture[str]) -> None:
    del agent_id
    _logs(_CONVERSATIONS[0])
    assert _lines(capsys.readouterr().out) == [f"{_CONVERSATIONS[0]}-開始", f"{_CONVERSATIONS[0]}-終了"]


def test_markdown_exports_all_files_of_one_conversation(
    agent_id: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second, _ = _CONVERSATIONS
    for project in ("x", "y"):
        _write_jsonl(
            tmp_path / "projects" / project / f"{first}.jsonl",
            [{"type": "user", "timestamp": "2026-12-25T06:00:00Z", "message": {"content": f"追記-{project}"}}],
        )
    _logs(agent_id, "--format", "markdown")
    output = capsys.readouterr().out
    assert (
        output.index(f"{first}-終了") < output.index("追記-x") < output.index("追記-y") < output.index(_boundary(first, second))
    )
    assert _boundary(first, first) not in output
    assert output.count(f"| セッションID | {first} |") == 1
    assert output.count("# Session:") == len(_CONVERSATIONS)
    saved = tmp_path / "saved"
    _logs(first, "--format", "markdown", "--output-dir", str(saved))
    contents = [path.read_text(encoding="utf-8") for path in saved.glob("*.md")]
    assert len(contents) == 3
    assert all(item.count("# Session:") == 1 for item in contents)
    for text in (f"{first}-開始", "追記-x", "追記-y"):
        assert sum(text in item for item in contents) == 1


@pytest.mark.parametrize(
    "options", [[], ["--verbose"], ["--responses"], ["--since", "2026-12-25T07:30:00Z", "--until", "2026-12-25T07:45:00Z"]]
)
def test_text_covers_all_files_of_one_conversation(
    agent_id: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], options: list[str]
) -> None:
    first, second, third = _CONVERSATIONS
    for project, minute in (("x", 45), ("y", 46)):
        _write_jsonl(
            tmp_path / "projects" / project / f"{second}.jsonl",
            [
                {
                    "type": "assistant",
                    "timestamp": f"2026-12-25T07:{minute}:00Z",
                    "message": {"content": [{"type": "text", "text": f"追記-{project}"}]},
                }
            ],
        )
    expected = ["追記-x", "追記-y"]
    if "--since" in options:
        expected = ["追記-x"]
    elif "--responses" not in options:
        expected = [f"{second}-開始", f"{second}-終了", *expected]
    _logs(second, *options)
    assert _lines(capsys.readouterr().out) == expected
    if not options or "--verbose" in options:
        expected = [
            f"{first}-開始",
            f"{first}-終了",
            _boundary(first, second),
            *expected,
            _boundary(second, third),
            f"{third}-開始",
            f"{third}-終了",
        ]
    _logs(agent_id, *options)
    assert _lines(capsys.readouterr().out) == expected


def test_follow_keeps_to_the_latest_conversation(
    agent_id: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    latest = _CONVERSATIONS[-1]
    other = tmp_path / "projects" / "x" / f"{latest}.jsonl"
    other.parent.mkdir()
    other.write_bytes(b'{"type":"user","message":{"content":"')
    appended = False

    def append_then_stop(_duration: float) -> None:
        nonlocal appended
        if appended:
            raise KeyboardInterrupt
        row = {"type": "user", "timestamp": "2026-12-25T09:00:00Z", "message": {"content": "新着"}}
        with _path(tmp_path, latest).open("a", encoding="utf-8") as stream:
            print(json.dumps(row, ensure_ascii=False), file=stream)
        with other.open("a", encoding="utf-8") as stream:
            print('別の新着"}}', file=stream)
        appended = True

    monkeypatch.setattr(commands.time, "sleep", append_then_stop)
    _logs(agent_id, "--follow")
    assert _lines(capsys.readouterr().out) == [f"{latest}-開始", f"{latest}-終了", "新着", "別の新着"]


def test_missing_conversation_is_reported(agent_id: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    first, second, third = _CONVERSATIONS
    _path(tmp_path, second).unlink()
    _logs(agent_id)
    output = capsys.readouterr()
    assert _boundary(first, third) in output.out
    assert second in output.err and "3件のうち1件" in output.err


def test_markdown_identifies_each_workspace(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    for project in ("one", "two"):
        _write_jsonl(
            tmp_path / "projects" / project / "sample.jsonl",
            [
                {
                    "type": "user",
                    "cwd": f"/project-{project}",
                    "gitBranch": f"branch-{project}",
                    "message": {"content": f"発話-{project}"},
                }
            ],
        )
    _logs("sample", "--format", "markdown")
    output = capsys.readouterr().out
    assert output.count("# Session:") == output.count("| セッションID |") == 1
    for project in ("one", "two"):
        assert output.index(f"/project-{project}") < output.index(f"branch-{project}") < output.index(f"発話-{project}")
    assert "発話-one\n\n---\n\n## 記録 2\n\nプロジェクト: /project-two" in output
    assert output.count("### Human") == 2
