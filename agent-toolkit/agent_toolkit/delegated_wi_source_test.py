import asyncio
import json
import pathlib
import subprocess
from typing import cast
from unittest.mock import Mock

import pytest

from agent_toolkit._agents_server import caller_credentials, runner_client
from agent_toolkit._atk.loop import children, launches, supervisor_records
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


@pytest.mark.parametrize(
    ("key", "step", "work"), [("orchestrator:0", "orchestrate", "process-loop"), ("merge-queue-main-1", "", "merge-queue")]
)
@pytest.mark.parametrize("source", [None, "agent", "human", "user", "surplus-improvement"])
def test_supervised_work_reaches_add(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, key: str, step: str, work: str, source: str | None
) -> None:
    notes = _setup_notes(tmp_path)
    sent: dict[str, str] = {}

    def capture(_args: list[str], *, variables: dict[str, str] | None, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        sent.update(variables or {})
        return subprocess.CompletedProcess(_args, 0, '{"request_status":"pending"}', "")

    monkeypatch.setattr(children, "atk", capture)
    monkeypatch.setattr(launches, "_read", lambda _rid: None)
    arguments = cast("supervisor_records.LaunchArguments", {"step": step} if step else {"mode": "delegate"})
    launches.ensure("supervisor", key, lambda _replaced: arguments, tmp_path / "launch")
    payload, _ = caller_credentials.split(runtime_environment.CallerContext(sent, tmp_path))
    with runtime_environment.bind(runtime_environment.CallerContext(payload["environment"], tmp_path)):
        env = delegated_session.launch_environment("役割: add-wi")
    assert env.get(delegated_session.WI_SOURCE_ENV) == work
    monkeypatch.setenv(delegated_session.WI_SOURCE_ENV, work)
    _patch_cmd_add_operations(monkeypatch)
    _run_public_add(_cmd_add_args(tmp_path, _AGENT_AWI_BODY, source=source), notes, _FIXED_DT, tmp_path)
    (saved,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    expected = source if source == "surplus-improvement" else work
    assert f"source: {expected}" in saved.read_text(encoding="utf-8")


@pytest.mark.parametrize("parent", [None, "process-loop"])
@pytest.mark.parametrize("source", [None, "agent", "human", "user", "surplus-improvement"])
def test_publication_overrides_the_launchers_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, parent: str | None, source: str | None
) -> None:
    notes = _setup_notes(tmp_path)
    inherited = {delegated_session.WI_SOURCE_ENV: parent} if parent else {}
    caller = runtime_environment.CallerContext(inherited, tmp_path)
    payload, withheld = caller_credentials.split(caller)
    monkeypatch.setattr(caller_credentials, "split", lambda _: (payload, withheld))
    monkeypatch.setattr(runner_client, "_place", lambda *_: runner_client._Place("supervisor", "root.json", None, None))
    monkeypatch.setattr(runner_client, "_require_credentials_of", lambda *_: None)
    monkeypatch.setattr(runner_client, "_first_engine", Mock(side_effect=StopBeforeLaunchError))
    with runtime_environment.bind(caller), pytest.raises(StopBeforeLaunchError):
        asyncio.run(
            runner_client.start(
                Mock(),
                "delegate",
                "公開",
                str(tmp_path),
                label=None,
                model_type="execute",
                startup_document=tmp_path / "publication.subagent.md",
            )
        )
    monkeypatch.setenv(delegated_session.WI_SOURCE_ENV, payload["environment"][delegated_session.WI_SOURCE_ENV])
    _patch_cmd_add_operations(monkeypatch)
    _run_public_add(_cmd_add_args(tmp_path, _AGENT_AWI_BODY, source=source), notes, _FIXED_DT, tmp_path)
    (saved,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    expected = source if source == "surplus-improvement" else "publication"
    assert f"source: {expected}" in saved.read_text(encoding="utf-8")


class StopBeforeLaunchError(Exception):
    pass
