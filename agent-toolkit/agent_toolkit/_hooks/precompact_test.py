"""原本を解決できないときに圧縮指示を変更しない。"""

import json
import os
import pathlib

import pytest

from agent_toolkit._agents_server import codex_resume_state
from agent_toolkit._common import delegated_session, session_record_paths, session_registry
from agent_toolkit._hooks import precompact
from agent_toolkit._testing.isolation import isolated_development_state


@pytest.mark.parametrize("resolved", [True, False])
def test_compaction_guidance_requires_record(monkeypatch, tmp_path, capsys, resolved):
    record = tmp_path / "conversation.jsonl"
    record.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(precompact, "find_claude_records", lambda _session: (record,) if resolved else ())
    assert precompact.main(json.dumps({"session_id": "conversation"})) == 0
    text = capsys.readouterr().out
    assert bool(text) is resolved
    if resolved:
        for item in ("取り下げた手段と理由", "検証の結果", "次の一手と完了の条件"):
            assert item in text


def test_compaction_guidance_does_not_list_other_engine_records(monkeypatch, tmp_path, capsys):
    """Claude Codeに記録の無い会話は、Codexなど他の実行系の保存先を一覧せずに指示を省く。"""

    def list_other_engine(*_args, **_kwargs):
        pytest.fail("Claude Code以外の保存先を一覧した")

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    (tmp_path / "claude" / "projects" / "project").mkdir(parents=True)
    monkeypatch.setattr(session_record_paths, "find_codex_records", list_other_engine)
    monkeypatch.setattr(session_record_paths, "_find_agy_or_opencode_record", list_other_engine)
    assert precompact.main(json.dumps({"session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"})) == 0
    assert not capsys.readouterr().out


@pytest.mark.parametrize(
    "case",
    [
        "current",
        "manual",
        "no-owner",
        "wrong-owner",
        "different-thread",
        "different-turn",
        "no-file",
        "no-rollout",
        "empty-rollout",
        "wrong-rollout",
        "unowned",
    ],
)
def test_codex_precompact_requires_current_managed_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    with isolated_development_state(tmp_path):
        handoff = tmp_path / "handoff.md"
        if case != "no-file":
            handoff.write_text("次の操作と使用条件", encoding="utf-8")
        monkeypatch.setenv(delegated_session.HANDOFF_PATH_ENV, str(handoff))
        monkeypatch.delenv(delegated_session.OWNER_SESSION_ENV, raising=False)
        if case != "no-owner":
            monkeypatch.setenv(delegated_session.OWNER_SESSION_ENV, "other-owner" if case == "wrong-owner" else "owner")
        publisher = session_registry.ProcessIdentity.of(os.getpid())
        executor = session_registry.ProcessIdentity.of(os.getpid() if case == "unowned" else os.getppid())
        assert publisher is not None and executor is not None
        session_registry.publish(
            "codex-thread",
            cwd=str(tmp_path),
            state=session_registry.PublicationState.from_status("running", result_available=False),
            owner_root_session_id="owner",
            launch_info=session_registry.LaunchInfo(prompt=f"引き継ぎ記録先: {handoff}（新規）"),
            turn_id="turn-1",
            processes=(publisher, executor),
        )
        rollout = tmp_path / "rollout.jsonl"
        if case != "empty-rollout":
            recorded_id = "other-thread" if case == "wrong-rollout" else "codex-thread"
            rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": recorded_id}}) + "\n", encoding="utf-8")
        else:
            rollout.touch()
        monkeypatch.setattr(
            session_record_paths, "find_codex_records", lambda _session: () if case == "no-rollout" else (rollout,)
        )
        payload = {
            "hook_event_name": "PreCompact",
            "session_id": "other-thread" if case == "different-thread" else "codex-thread",
            "turn_id": "turn-2" if case == "different-turn" else "turn-1",
            "trigger": "manual" if case == "manual" else "auto",
        }
        assert precompact.main(json.dumps(payload)) == 0
        output = capsys.readouterr().out
        if case == "current":
            assert json.loads(output) == {"continue": False, "stopReason": codex_resume_state.PRECOMPACT_STOP_REASON}
        elif case in {"no-file", "no-rollout", "empty-rollout", "wrong-rollout"}:
            response = json.loads(output)
            assert set(response) == {"systemMessage"}
            assert ("引き継ぎに必要な記録" if case == "no-file" else "会話原本") in response["systemMessage"]
        else:
            assert not output
