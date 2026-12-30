import json
import pathlib

import pytest

from agent_toolkit._agents_server import caller_credentials
from agent_toolkit._common import delegated_session, runtime_environment
from agent_toolkit._hooks import user_prompt_submit
from agent_toolkit._testing.wi_add_support import _cmd_add_args, _patch_cmd_add_operations, _run_public_add
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY as _AGENT_AWI_BODY
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


@pytest.mark.parametrize("source", [None, "agent", "human", "user"])
def test_delegated_add_preserves_invoking_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str | None
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.delenv(delegated_session.DELEGATED_SESSION_ENV, raising=False)
    monkeypatch.delenv(delegated_session.OWNER_SESSION_ENV, raising=False)
    prompt = {"session_id": "wi-origin", "turn_id": "turn", "prompt": "$atk-mode add-awi-by-user 要望"}
    assert user_prompt_submit.main(json.dumps(prompt)) == 0
    caller = runtime_environment.CallerContext({"CODEX_THREAD_ID": "wi-origin"}, tmp_path)
    payload, _ = caller_credentials.split(caller)
    with runtime_environment.bind(runtime_environment.CallerContext(payload["environment"], tmp_path)):
        env = delegated_session.launch_environment("役割: add-wi")
    monkeypatch.setenv(delegated_session.WI_SOURCE_ENV, env[delegated_session.WI_SOURCE_ENV])
    _patch_cmd_add_operations(monkeypatch)
    _run_public_add(_cmd_add_args(tmp_path, _AGENT_AWI_BODY, source=source), notes, _FIXED_DT, tmp_path)
    (saved,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    assert "source: add-awi-by-user" in saved.read_text(encoding="utf-8")
