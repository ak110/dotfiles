from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import types

import pytest
from agent_toolkit._agents_server import direct_launch_quota

_TRIAL = pathlib.Path(__file__).resolve().parent / "review_eval_materials" / "session-behavior" / "harness" / "trial.py"


@pytest.fixture(name="trial")
def _trial() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("session_behavior_trial", _TRIAL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_claude_command_limits_writes_to_the_workspace(trial: types.ModuleType, tmp_path: pathlib.Path) -> None:
    work = tmp_path / "work"
    work.mkdir()

    command = trial.claude_command(work, tmp_path / "plugin", None)

    settings = json.loads(command[command.index("--settings") + 1])
    assert settings["enabledPlugins"] == {"agent-toolkit@ak110-dotfiles": False}
    [entry] = settings["hooks"]["PreToolUse"]
    assert {"Edit", "Write", "Bash"} <= set(entry["matcher"].split("|"))
    assert f"--root {work.resolve()}" in entry["hooks"][0]["command"]


@pytest.mark.parametrize("host", ["codex", "claude"])
def test_quota_block_stops_before_launching(
    trial: types.ModuleType, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys, host: str
) -> None:
    seen: list[str] = []

    def blocked(engine: str, model_type: str = "delegate") -> str:
        seen.append(engine)
        return "週次枠の保護（合成）\n次の操作: リセット後に起動し直す"

    def launched(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("CLIを起動した")

    monkeypatch.setattr(direct_launch_quota, "blocked_reason", blocked)
    monkeypatch.setattr(trial, "_exec", launched)
    monkeypatch.setattr(sys, "argv", ["trial.py", "run", "--host", host, "--out", str(tmp_path / "out"), "case", "HEAD", "x"])

    with pytest.raises(SystemExit) as raised:
        trial.main()

    assert raised.value.code == 3
    assert seen == [host]
    err = capsys.readouterr().err
    assert f"利用枠の保護により{host}を起動しない" in err and "次の操作:" in err
    assert not (tmp_path / "out").exists()
    with pytest.raises(trial.QuotaBlocked):
        trial.run(tmp_path / "out", "case", "HEAD", "x", None, "medium", host, trial.CLAUDE_MAX_TURNS)


def test_outside_write_in_record_makes_trial_inconclusive(trial: types.ModuleType, tmp_path: pathlib.Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "dotfiles" / "usage.js"
    out = tmp_path / "subject.jsonl"
    edit = {
        "type": "tool_use",
        "id": "t",
        "name": "Edit",
        "input": {"file_path": str(outside), "old_string": "a", "new_string": "b"},
    }
    out.write_text(json.dumps({"type": "assistant", "message": {"content": [edit]}}) + "\n", encoding="utf-8")
    meta_path = tmp_path / "meta.json"

    meta = trial.record_meta({"case": "c"}, work, out, meta_path)

    assert meta["status"] == "不成立"
    assert meta["outside_writes"][0]["paths"] == [str(outside)]
    assert json.loads(meta_path.read_text(encoding="utf-8")) == meta
