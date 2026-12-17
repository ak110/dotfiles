"""run-skillのセッションの報告保存Stopフックの判定を検証する。"""

import datetime
import json
import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._atk import run_skill_batch_observation
from agent_toolkit._atk.wi import add as wi_add
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi.add_reports import RunReportGap
from agent_toolkit._common import mcp_environment, session_record_paths
from agent_toolkit._hooks import run_skill_report_gate, stop_session
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.helpers import _write_transcript

_RUN_ID = "run-1"
_SKILL = "my-skill"


def _assistant_text(text: str = "作業を終えた。") -> dict:
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"},
    }


def _payload(tmp_path: pathlib.Path, **extra: Any) -> str:
    transcript = _write_transcript(tmp_path, [{"type": "user", "message": {"role": "user", "content": "x"}}, _assistant_text()])
    return json.dumps({"session_id": "run-skill-session", "transcript_path": str(transcript), **extra}, ensure_ascii=False)


@pytest.fixture(name="calls")
def _calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    monkeypatch.setenv(run_skill_report_gate.RUN_ID_ENV, _RUN_ID)
    monkeypatch.setenv(mcp_environment.SESSION_START_INPUT_ENV, json.dumps({"source": "run-skill", "skill": _SKILL}))
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(wi_add, "check_run_report_sync", _recorder(recorded, saved=False))
    return recorded


def _recorder(recorded: list[dict[str, Any]], *, saved: bool):
    def check_run_report_sync(private_notes: pathlib.Path, **kwargs: Any) -> RunReportGap | None:
        recorded.append({"private_notes": private_notes, **kwargs})
        return None if saved else RunReportGap("未保存", {}, confirmed_unsynced=True)

    return check_run_report_sync


def test_warns_until_report_is_saved(tmp_path: pathlib.Path, calls: list[dict[str, Any]]) -> None:
    decision, reason = run_skill_report_gate.evaluate(_payload(tmp_path))

    assert decision == "notify_user"
    assert 'source="run_skill_report_gate"' in reason
    assert [(call["run_id"], call["scope"]) for call in calls] == [(_RUN_ID, _SKILL)]


@pytest.mark.parametrize(
    ("mode", "message", "decision"),
    [
        ("ui-sweep", "画面の証拠を引き渡せなかった: コピーが読み取り専用で失敗", "approve"),
        ("ui-sweep", "画面の証拠を引き渡せなかった:", "notify_user"),
        ("ui-sweep", "> 画面の証拠を引き渡せなかった: 引用例", "notify_user"),
        ("ui-sweep", "結果の保存をしていない", "notify_user"),
        ("architecture", "画面の証拠を引き渡せなかった: コピーが読み取り専用で失敗", "notify_user"),
    ],
)
def test_only_ui_sweep_declared_delivery_failure_can_end_without_report(
    tmp_path: pathlib.Path,
    calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    message: str,
    decision: str,
) -> None:
    monkeypatch.setenv(
        mcp_environment.SESSION_START_INPUT_ENV,
        json.dumps({"source": "run-skill", "skill": "agent-toolkit:review-session", "arguments": mode}),
    )
    assert run_skill_report_gate.evaluate(_payload(tmp_path, last_assistant_message=message))[0] == decision
    assert [(call["run_id"], call["scope"]) for call in calls] == [(_RUN_ID, f"agent-toolkit:review-session {mode}")]


def test_approves_after_report_is_saved(
    tmp_path: pathlib.Path, calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wi_add, "check_run_report_sync", _recorder(calls, saved=True))

    assert run_skill_report_gate.evaluate(_payload(tmp_path)) == ("approve", "")
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("difference", "run_id", "saved", "expected"),
    [
        (100, _RUN_ID, True, "success"),
        (-100, _RUN_ID, True, "unknown"),
        (100, "other-run", True, "unknown"),
        (100, _RUN_ID, False, "failure"),
    ],
)
def test_stop_report_log_identifies_current_attempt(
    tmp_path: pathlib.Path,
    calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    difference: int,
    run_id: str,
    saved: bool,
    expected: str,
) -> None:
    started = datetime.datetime(2026, 11, 29, 3, 0, 0, 500_000, tzinfo=datetime.UTC)
    checked_at = started + datetime.timedelta(microseconds=difference)
    stamp = started.astimezone().replace(tzinfo=None, microsecond=0).isoformat()
    stop = tmp_path / "stop.log"
    monkeypatch.setattr(stop_session, "stop_log_path", lambda _: stop)
    monkeypatch.setattr(session_record_paths, "stop_log_path", lambda _: stop)
    monkeypatch.setattr(stop_session, "time", SimpleNamespace(strftime=lambda *_: stamp, localtime=lambda: None))
    monkeypatch.setattr(
        run_skill_report_gate, "datetime", SimpleNamespace(datetime=SimpleNamespace(now=lambda: checked_at), UTC=datetime.UTC)
    )
    monkeypatch.setenv(run_skill_report_gate.RUN_ID_ENV, run_id)
    monkeypatch.setattr(wi_add, "check_run_report_sync", _recorder(calls, saved=saved))

    decision, reason = run_skill_report_gate.evaluate(_payload(tmp_path))

    assert decision == ("approve" if saved else "notify_user")
    assert bool(reason) is not saved
    attempt = run_skill_batch_observation.Attempt(_RUN_ID, started.isoformat(), 0, {}, tmp_path)
    assert run_skill_batch_observation._stop_report_status("run-skill-session", attempt) == expected
    stop.unlink()
    assert run_skill_batch_observation._stop_report_status("run-skill-session", attempt) == "unknown"


def test_check_failure_is_treated_as_unsaved(
    tmp_path: pathlib.Path, calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    del calls

    def failing(_private_notes: pathlib.Path, **_kwargs: Any) -> RunReportGap | None:
        raise OSError("git failed")

    monkeypatch.setattr(wi_add, "check_run_report_sync", failing)

    assert run_skill_report_gate.evaluate(_payload(tmp_path))[0] == "notify_user"


@pytest.mark.parametrize(
    ("env", "extra"),
    [
        ({run_skill_report_gate.RUN_ID_ENV: ""}, {}),
        ({mcp_environment.SESSION_START_INPUT_ENV: "{}"}, {}),
        ({"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, {}),
        ({}, {"agent_id": "subagent-1"}),
        ({}, {"background_tasks": [{"id": "b1", "type": "shell", "status": "running", "description": "build"}]}),
    ],
    ids=["no-run-id", "no-skill", "delegated", "subagent", "background-task"],
)
def test_approves_without_checking_outside_target(
    tmp_path: pathlib.Path,
    calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    extra: dict[str, Any],
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert run_skill_report_gate.evaluate(_payload(tmp_path, **extra)) == ("approve", "")
    assert not calls


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    ("skill", "arguments", "report_scope", "decision"),
    [
        ("agent-toolkit:process-wi", "single-lane 追加指示", "agent-toolkit:process-wi single-lane", "approve"),
        ("agent-toolkit:process-wi", "single-lane 追加指示", "agent-toolkit:process-wi", "notify_user"),
        ("agent-toolkit:review-session", "batch", "agent-toolkit:review-session batch", "approve"),
        ("agent-toolkit:review-session", "batch", "agent-toolkit:review-session", "notify_user"),
        ("review-session", None, "review-session", "approve"),
        ("review-session", None, "agent-toolkit:review-session", "approve"),
    ],
    ids=["mode", "other-mode", "batch", "unsaved-batch", "unqualified-record", "qualified-report-for-unqualified-record"],
)
def test_judges_saved_report_by_scope_of_startup_input(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    skill: str,
    arguments: str | None,
    report_scope: str,
    decision: str,
) -> None:
    report = (
        f"---\nstate: inbox\ntype: uwi\nsource: run-skill\nscope: {json.dumps(report_scope)}\n"
        f"run_skill_report: true\nrun_skill_run_id: {_RUN_ID}\n---\n報告\n"
    )
    notes = git_repository.init_repository(tmp_path / "notes", files={"2026/10/report.md": report}, commit_message="report")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv(run_skill_report_gate.RUN_ID_ENV, _RUN_ID)
    monkeypatch.setenv(
        mcp_environment.SESSION_START_INPUT_ENV,
        json.dumps({"source": "run-skill", "skill": skill, "arguments": arguments}, ensure_ascii=False),
    )
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)

    assert run_skill_report_gate.evaluate(_payload(tmp_path))[0] == decision


@pytest.mark.usefixtures("leaf_git_commands")
def test_approves_report_saved_without_mark(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv(run_skill_report_gate.RUN_ID_ENV, _RUN_ID)
    monkeypatch.setenv(mcp_environment.SESSION_START_INPUT_ENV, json.dumps({"source": "run-skill", "skill": _SKILL}))
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    wi_add.add_entries(
        notes,
        messages=["# 報告: 処理結果\n\n確認した。"],
        target_repo="github.com/test/package",
        source="run-skill",
        now=datetime.datetime.now(datetime.UTC),
        storage=wi_sync.Storage(local_only=True),
        entry_type="uwi",
        scope=_SKILL,
        question_type="post-approval",
    )

    assert run_skill_report_gate.evaluate(_payload(tmp_path))[0] == "approve"


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        (
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "c1",
                                "name": "mcp__plugin_agent-toolkit_agents_server__compact_conversation",
                                "input": {},
                            }
                        ]
                    },
                }
            ],
            "approve",
        ),
        (
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "c1",
                                "name": "REPL",
                                "input": {"code": 'tools["mcp__plugin_agent-toolkit_agents_server__compact_conversation"]()'},
                            }
                        ]
                    },
                }
            ],
            "approve",
        ),
        (
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "c1",
                                "name": "Grep",
                                "input": {"pattern": "mcp__plugin_agent-toolkit_agents_server__compact_conversation"},
                            }
                        ]
                    },
                }
            ],
            "notify_user",
        ),
        (
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "c1",
                                "name": "mcp__plugin_agent-toolkit_agents_server__compact_conversation",
                                "input": {},
                            }
                        ]
                    },
                },
                {"type": "system", "subtype": "compact_boundary"},
            ],
            "notify_user",
        ),
    ],
    ids=["mcp-direct", "repl-call", "name-in-grep", "after-compact"],
)
def test_compaction_reservation_approves_run_skill_stop(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    entries: list[dict],
    expected: str,
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv(run_skill_report_gate.RUN_ID_ENV, _RUN_ID)
    monkeypatch.setenv(mcp_environment.SESSION_START_INPUT_ENV, json.dumps({"source": "run-skill", "skill": _SKILL}))
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("".join(json.dumps(item) + "\n" for item in entries), encoding="utf-8")
    payload = json.dumps(
        {
            "session_id": "run-skill-compact-test",
            "cwd": str(tmp_path),
            "transcript_path": str(transcript),
            "last_assistant_message": "会話を圧縮して続けます。",
        }
    )
    assert run_skill_report_gate.evaluate(payload)[0] == expected
