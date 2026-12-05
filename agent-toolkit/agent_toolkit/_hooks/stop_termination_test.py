import json
import pathlib

import pytest

from agent_toolkit._hooks import stop
from agent_toolkit._hooks.stop_test import _replace_checks, _set_state_directory
from agent_toolkit._testing.helpers import _write_transcript


def _codex_stop_payload(session_id: str, transcript: pathlib.Path) -> str:
    return json.dumps({"session_id": session_id, "turn_id": "turn-1", "transcript_path": str(transcript)})


def test_codex_run_skill_session_warns_until_report_is_saved(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    from agent_toolkit._atk.wi import add as wi_add  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.add_reports import RunReportGap  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common import mcp_environment  # pylint: disable=import-outside-toplevel

    _set_state_directory(monkeypatch, tmp_path)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "run-1")
    monkeypatch.setenv(mcp_environment.SESSION_START_INPUT_ENV, json.dumps({"source": "run-skill", "skill": "my-skill"}))
    _replace_checks(monkeypatch, {"response_language_advisor": ("approve", "")})
    saved = {"value": False}
    monkeypatch.setattr(
        wi_add,
        "check_run_report_sync",
        lambda *_args, **_kwargs: None if saved["value"] else RunReportGap("報告用UWIが無い", {}, confirmed_unsynced=True),
    )
    transcript = _write_transcript(tmp_path, [])

    blocked = stop.evaluate(_codex_stop_payload("codex-run-skill", transcript))
    saved["value"] = True
    approved = stop.evaluate(_codex_stop_payload("codex-run-skill", transcript))

    assert "decision" not in blocked
    assert "報告用UWI" in str(blocked["systemMessage"])
    assert not approved


@pytest.mark.parametrize(("crons", "held"), [([{"id": "c1"}], True), ([], False), (None, False)])
def test_exit_request_is_held_while_session_crons_remain(monkeypatch, tmp_path, crons, held):
    request = tmp_path / "request-session.txt"
    request.write_text("requested", encoding="utf-8")
    monkeypatch.setattr(stop, "function_hook_paths", lambda _session: (tmp_path / "marker-session.txt", request))
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ())
    monkeypatch.setattr(stop, "_waits_for_input", lambda *_: False)
    payload: dict[str, object] = {"session_id": "session", "background_tasks": []}
    if crons is not None:
        payload["session_crons"] = crons

    result = stop.evaluate(json.dumps(payload))

    assert request.read_text(encoding="utf-8") == ("consumed" if held else "requested")
    assert (stop.SESSION_CRONS_NOTICE in str(result.get("systemMessage"))) == held
