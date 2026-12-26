import json
import pathlib

import pytest

from agent_toolkit._hooks import precompact

_SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.mark.parametrize(
    ("recorded", "extra", "guided"),
    [
        (True, {}, True),
        (False, {}, False),
        (True, {"turn_id": "turn", "trigger": "auto"}, False),
    ],
    ids=["claude-with-record", "claude-without-record", "codex-keeps-host-default"],
)
def test_compaction_guidance_requires_claude_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], recorded, extra, guided
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    project = tmp_path / "claude" / "projects" / "project"
    project.mkdir(parents=True)
    if recorded:
        (project / f"{_SESSION}.jsonl").write_text("{}\n", encoding="utf-8")
    assert precompact.main(json.dumps({"session_id": _SESSION, **extra})) == 0
    text = capsys.readouterr().out
    assert bool(text) is guided
    if guided:
        for item in ("取り下げた手段と理由", "検証の結果", "次の一手と完了の条件"):
            assert item in text


@pytest.mark.parametrize("text", ["", "not json", "null", "[]", "1"])
def test_unreadable_input_keeps_host_default(capsys: pytest.CaptureFixture[str], text: str) -> None:
    assert precompact.main(text) == 0
    assert not capsys.readouterr().out
