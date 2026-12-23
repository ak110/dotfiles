import progress_check_detail
import pytest


def test_missing_session_id_shows_next_action_once(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

    assert progress_check_detail.main([]) == 2

    lines = capsys.readouterr().err.splitlines()
    assert lines[0] == "セッションIDを特定できない。"
    assert [line for line in lines if line.startswith("次の操作: ")] == [
        "次の操作: `--session-id <セッションID>` を指定して再実行する。"
    ]
