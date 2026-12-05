# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
# pylint: disable=protected-access
"""rules_context_tempの契約テスト。"""

from __future__ import annotations

import datetime
import json
import pathlib
import subprocess
import types

import pytest

from agent_toolkit._atk import managed_temp, run_skill_batch, run_skill_batch_hook, weekly_schedule
from agent_toolkit._common import session_activity, session_review
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._common.process_loop_session import is_identified_process_loop_session
from agent_toolkit._hooks import notice_render, rules_context
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules
from agent_toolkit._testing.rules_context_support import _disable_review_model_start as _disable_review_model_start
from agent_toolkit._testing.rules_context_support import _output


@pytest.mark.parametrize("host", ["claude", "codex"])
@pytest.mark.parametrize("delegated", [False, True])
def test_session_start_temp_notice_points_to_registered_directory(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    host: str,
    delegated: bool,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    identity = ProcessIdentity(42, 1.0, "linux:00000000-0000-0000-0000-000000000001:42")
    monkeypatch.setattr(session_activity, "host_process", lambda: session_activity.HostProcess(host, identity))
    if delegated:
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")

    rules_context.main(
        json.dumps({"hook_event_name": "SessionStart", "source": "startup", "session_id": "session-2"}), host=host
    )
    output = _output(capsys)
    session_root = managed_temp.find_session_temp("session-2")

    assert session_root is not None and str(session_root) in output
    assert session_root.is_dir()
    assert (session_root / managed_temp.OWNER_FILE).read_text(encoding="ascii") == managed_temp.owner_token(identity)


def test_subagent_start_notifies_existing_session_temp_without_creating(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "startup", "session_id": "session-3"}))
    _output(capsys)
    session_root = managed_temp.find_session_temp("session-3")
    monkeypatch.setattr(
        rules_context.managed_temp,
        "resolve_session_temp",
        lambda *_args, **_kwargs: pytest.fail("SubagentStartで領域を作成した"),
    )

    rules_context.main(json.dumps({"hook_event_name": "SubagentStart", "session_id": "session-3"}))
    output = _output(capsys)

    assert f"このセッションのmanaged-temp: {session_root}" in output
    assert notice_render.subagent_entry(playbook=str(rules_context.SUBAGENT_PLAYBOOK_PATH)).body in output


def test_subagent_start_without_parent_session_temp_omits_notice(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")

    rules_context.main(json.dumps({"hook_event_name": "SubagentStart", "session_id": "no-parent-area"}))

    assert "このセッションのmanaged-temp" not in _output(capsys)


def test_subagent_start_separates_temp_files_and_reuses_agent_directory(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "startup", "session_id": "parent"}))
    _output(capsys)
    parent = managed_temp.find_session_temp("parent")
    assert parent is not None
    paths = []
    for agent in ("group-a", "group-b"):
        rules_context.main(json.dumps({"hook_event_name": "SubagentStart", "session_id": "parent", "agent_id": agent}))
        output = _output(capsys)
        path = parent / f"agent-{agent}"
        assert str(path) in output
        assert str(parent) in output
        assert path.is_dir()
        paths.append(path)
    rules_context.main(json.dumps({"hook_event_name": "SubagentStart", "session_id": "parent", "agent_id": "group-a"}))
    assert not capsys.readouterr().out
    assert paths[0] != paths[1]
    (paths[0] / "msg1.txt").write_text("担当A", encoding="utf-8")
    (paths[1] / "msg1.txt").write_text("担当B", encoding="utf-8")
    assert (paths[0] / "msg1.txt").read_text(encoding="utf-8") == "担当A"
    assert managed_temp.find_session_temp("parent") == parent


@pytest.mark.parametrize("host", ["claude", "codex"])
@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd"])
@pytest.mark.parametrize("error", ["ModuleNotFoundError('agent_toolkit')", "RuntimeError('initialization-failed')"])
@pytest.mark.parametrize("mode", ["batch", "meta"])
def test_hook_reports_unaccepted_child_failure_at_next_start(tmp_path, monkeypatch, capsys, host, event, error, mode):
    """実native子の受付前失敗を、次の規範配送で一度報告しpendingを保持する。"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "true")
    slot = datetime.datetime(2026, 11, 30, 14, tzinfo=datetime.UTC)
    monkeypatch.setattr(weekly_schedule, "latest_scheduled_slot", lambda _now: slot if mode == "meta" else None)
    monkeypatch.setattr(weekly_schedule, "enabled", lambda work: work == "meta")
    session_review.record(
        {
            "hook_event_name": "SessionStart",
            "session_id": "pending-main",
            "cwd": str(tmp_path),
            "transcript_path": str(tmp_path / "pending-main.jsonl"),
        },
        host=host,
    )
    monkeypatch.setattr(session_activity, "host_process", object)
    original_popen = subprocess.Popen

    def spawn(argv, **kwargs):
        with original_popen([argv[0], "-c", f"raise {error}"], **kwargs) as child:
            assert child.wait(timeout=30) == 1
        return types.SimpleNamespace(pid=None, wait=lambda: 1)

    monkeypatch.setattr(run_skill_batch.subprocess, "Popen", spawn)
    run_skill_batch_hook.hook_request({"hook_event_name": event, "session_id": "source-main"}, host=host)
    assert session_review.pending()
    monkeypatch.setattr(weekly_schedule, "latest_scheduled_slot", lambda _now: None)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    monkeypatch.setattr(rules_context, "compose_session_start", lambda *args, **kwargs: None)
    payload = json.dumps({"hook_event_name": "SessionStart", "source": "startup"})
    assert rules_context.main(payload, host=host) == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "実行受付前に終了" in context
    assert "まとめて振り返る場合は" not in context
    assert f"{host} {event}" in context
    assert "Get-Content -LiteralPath" in context or "cat --" in context
    retry = (
        "atk run-skill --args meta review-session"
        if mode == "meta"
        else f"{'$' if host == 'codex' else '/'}atk-mode review-session batch"
    )
    assert f"`{retry}`" in context
    log_path = next((session_review.directory() / "launches").glob("*.log"))
    assert str(log_path) in context
    assert error.split("(", 1)[0] in log_path.read_text(encoding="utf-8")
    assert rules_context.main(payload, host=host) == 0
    next_context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "実行受付前に終了" not in next_context
    batch = f"`{'$' if host == 'codex' else '/'}atk-mode review-session batch`"
    assert next_context.index("先に原因を是正") < next_context.index(f"確認できた場合だけ、{batch}")
    assert session_review.pending()


@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
def test_first_main_session_start_claims_process_loop_coordinator(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    host: str,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM", "launch-1")
    monkeypatch.delenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", raising=False)

    def start(session_id: str) -> None:
        rules_context.main(
            json.dumps({"hook_event_name": "SessionStart", "source": "startup", "session_id": session_id}), host=host
        )
        _output(capsys)

    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    start("delegated")
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION")
    start("coordinator")
    start("nested")

    environ = {
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM": "launch-1",
    }
    assert is_identified_process_loop_session("coordinator", environ)
    assert not is_identified_process_loop_session("nested", environ)
    assert not is_identified_process_loop_session("delegated", environ)
