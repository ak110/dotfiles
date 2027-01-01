import io
import json
import pathlib
import sys
from types import SimpleNamespace

import pytest

from agent_toolkit import hook
from agent_toolkit._common import session_state
from agent_toolkit._hooks import posttooluse, process_wi_notifications, progress_self_check
from agent_toolkit._hooks.process_wi_notifications_test import _commit, _direct_notes, _record_start, _save


class _ClosedOnFlush(io.StringIO):
    def flush(self) -> None:
        raise BrokenPipeError("試験: 出力先が閉じた")


def _payload(session: str) -> str:
    return json.dumps(
        {
            "session_id": session,
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {},
            "tool_response": "試験",
        }
    )


def _run(payload: str, entry: str, patch: pytest.MonkeyPatch) -> int:
    if entry == "module":
        return posttooluse.main(payload)
    with io.TextIOWrapper(io.BytesIO(payload.encode("utf-8")), encoding="utf-8") as stdin:
        patch.setattr(sys, "stdin", stdin)
        return hook.main(["posttooluse"])


def _failed_output(payload: str, entry: str) -> str:
    output = _ClosedOnFlush()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "stdout", output)
        if entry == "module":
            with pytest.raises(BrokenPipeError, match="出力先が閉じた"):
                _run(payload, entry, patch)
        else:
            assert _run(payload, entry, patch) == 1
    return _body(output.getvalue())


def _body(text: str) -> str:
    return json.loads(text)["hookSpecificOutput"].get("additionalContext", "") if text else ""


@pytest.mark.parametrize("entry", ["module", "launcher"])
def test_progress_retries_after_failed_flush(
    entry: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = "progress-retry"
    now = 1000.0
    monkeypatch.setattr(progress_self_check, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(
        progress_self_check,
        "answered_wi_notice",
        lambda _sid: "回答が届いたのに、まだ着手していないUWIがある: 20261123-145959-001.md。",
    )
    payload = _payload(session)
    assert _run(payload, entry, monkeypatch) == 0
    assert not capsys.readouterr().out
    now += progress_self_check.SELF_CHECK_INTERVAL_SECONDS
    opening = f'source="{progress_self_check.SOURCE}"'
    assert opening in _failed_output(payload, entry)
    observed = session_state.read_state(session)[progress_self_check.STATE_KEY]["main"]
    assert observed == {"started_at": 1000.0, "last_notified_at": 1000.0}
    now += 1
    assert _run(payload, entry, monkeypatch) == 0
    assert opening in _body(capsys.readouterr().out)
    assert session_state.read_state(session)[progress_self_check.STATE_KEY]["main"]["last_notified_at"] == now
    assert _run(payload, entry, monkeypatch) == 0
    assert opening not in _body(capsys.readouterr().out)


@pytest.mark.parametrize("entry", ["module", "launcher"])
def test_new_wi_retries_at_same_index_after_failed_flush(
    entry: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = "queue-retry"
    notes = _direct_notes(tmp_path, monkeypatch, session)
    _save(notes, 1)
    _record_start(notes)
    assert process_wi_notifications.build_notice(session) is None
    added = _save(notes, 5)
    _commit(notes)
    payload = _payload(session)
    assert added in _failed_output(payload, entry)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(process_wi_notifications, "_remember", lambda *_args: False)
        assert _run(payload, entry, monkeypatch) == 0
        assert added in _body(capsys.readouterr().out), "記録できなくても単一JSONを送り出す"
    assert _run(payload, entry, monkeypatch) == 0
    assert added in _body(capsys.readouterr().out), "同じ索引でも未送達の追加を再通知する"

    def unexpected_scan(*_args: object, **_kwargs: object) -> None:
        pytest.fail("送達済みの索引を再走査した")

    monkeypatch.setattr(process_wi_notifications.queue_changes, "scan", unexpected_scan)
    assert _run(payload, entry, monkeypatch) == 0
    assert added not in _body(capsys.readouterr().out)
