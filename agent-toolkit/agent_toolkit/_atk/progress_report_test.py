import json
import sys

from agent_toolkit._atk import config, config_settings, progress_report
from agent_toolkit._common import session_state


def _start(session: str, at: float) -> None:
    session_state.update_state(
        session,
        lambda state: {**state, session_state.PROCESS_WI_STATE_KEY: True, session_state.PROCESS_WI_STARTED_AT_KEY: at},
    )


def test_send_report_records_actual_success_and_keeps_failures_unrecorded(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_settings, "config_file_path", lambda: tmp_path / "config.json")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(progress_report.delegated_session, "current_conversation_session_id", lambda _env: None)
    _start("one", 100)
    destination = tmp_path / "test-delivery"
    script = (
        "import pathlib,sys; "
        "sys.exit(7) if sys.argv[2] == '失敗' else pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')"
    )
    settings = {
        "progress_report_minutes": "2",
        "progress_report_argv": json.dumps([sys.executable, "-c", script, str(destination)]),
    }
    assert config.save_mutable_settings(settings)
    assert json.loads((tmp_path / "config.json").read_bytes()) == settings
    assert not set(settings) & config_settings.SHARED_SETTING_KEYS
    monkeypatch.setattr(progress_report.time, "time", lambda: 230)
    body = tmp_path / "message.md"
    body.write_text("失敗", encoding="utf-8")
    args = ["--session-id", "one", "--body-file", str(body)]
    assert progress_report.main(args) == 7
    assert progress_report._SUCCESS_KEY not in session_state.read_state("one")
    body.write_text("完了: 1件\n残り: 3件", encoding="utf-8")
    assert progress_report.main(args) == 0
    assert destination.read_text(encoding="utf-8") == "完了: 1件\n残り: 3件"
    assert "成功時刻を記録した" in capsys.readouterr().out
    assert session_state.read_state("one")[progress_report._SUCCESS_KEY] == {"started_at": 100, "sent_at": 230}
