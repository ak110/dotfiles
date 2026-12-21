from __future__ import annotations

import io
import json
import sys
import types
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from agent_toolkit import hook as _hook
from agent_toolkit._common import session_launchers

_VALID_SESSION_IDS = st.from_regex(r"[0-9A-Za-z_-]{1,64}", fullmatch=True)
_INVALID_STRING_SESSION_IDS = st.text(min_size=1, max_size=64).filter(
    lambda value: session_launchers.valid_launcher(value) is None
)
_INVALID_NON_STRING_SESSION_IDS = st.one_of(
    st.integers(),
    st.booleans(),
    st.lists(st.text(max_size=8), max_size=3),
    st.dictionaries(st.text(max_size=8), st.text(max_size=8), max_size=2),
)


class _BufferStdin:
    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)


def _run_hook_with_session_id(monkeypatch: pytest.MonkeyPatch, raw_session_id: Any) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    payload_bytes = json.dumps({"session_id": raw_session_id, "hook_event_name": "SessionStart"}).encode("utf-8")
    monkeypatch.setattr(sys, "stdin", _BufferStdin(payload_bytes))
    monkeypatch.setattr(_hook, "_dump_payload", lambda _name, _raw: None)
    monkeypatch.setattr(_hook, "_record_activity", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_hook.timing, "record", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_hook.importlib, "import_module", lambda _name: types.SimpleNamespace())

    def _fake_invoke(
        _module: Any,
        payload_text: str,
        payload: Any,
        _argv: list[str],
        *,
        warning_event: str | None = None,
        input_warning: str = "",
    ) -> int:
        del warning_event
        captured["payload_text"] = payload_text
        captured["payload"] = payload
        captured["input_warning"] = input_warning
        return 0

    monkeypatch.setattr(_hook, "_invoke_module", _fake_invoke)
    rc = _hook.main(["session_activity"])
    assert rc == 0
    return captured


@settings(max_examples=40, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(session_id=_VALID_SESSION_IDS)
def test_valid_session_id_passes_hook_boundary_unchanged(monkeypatch: pytest.MonkeyPatch, session_id: str) -> None:
    assert session_launchers.valid_launcher(session_id) == session_id
    captured = _run_hook_with_session_id(monkeypatch, session_id)
    assert captured["payload"]["session_id"] == session_id
    assert captured["input_warning"] == ""


@settings(max_examples=50, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(bad_session_id=st.one_of(_INVALID_STRING_SESSION_IDS, _INVALID_NON_STRING_SESSION_IDS))
def test_invalid_session_id_is_sanitized_with_warning_at_hook_boundary(
    monkeypatch: pytest.MonkeyPatch, bad_session_id: Any
) -> None:
    assert session_launchers.valid_launcher(bad_session_id) is None
    captured = _run_hook_with_session_id(monkeypatch, bad_session_id)
    assert captured["payload"]["session_id"] == ""
    assert json.loads(captured["payload_text"])["session_id"] == ""
    assert "セッションIDが不正" in captured["input_warning"]
