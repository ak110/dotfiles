"""公開hookから既存の作業契約の本文を通知する流れを確認する。"""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from agent_toolkit._agents_server import launch_requests
from agent_toolkit._common import session_activity, session_registry
from agent_toolkit._hooks import rules_context, work_contract
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process as run_hook


@pytest.fixture(autouse=True)
def _disable_live_review_host_for_contract_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_activity, "host_process", lambda: None)


def _publish_launch(
    session_id: str,
    whole: pathlib.Path,
    handoff: pathlib.Path | None = None,
    *,
    launcher: str | None = None,
    state: session_registry.PublicationState = session_registry.PublicationState.RESULT_COMPLETED,
) -> None:
    """`agents_server`が委譲先を起動した時と同じ起動入力（全体作業契約の全文と引き継ぎ記録先）を登録簿へ置く。"""
    whole_ref = launch_requests.whole_contract_reference(whole_contract_path=str(whole))
    assert whole_ref is not None
    prompt = whole_ref
    if handoff is not None:
        prompt = launch_requests.handoff_notice(handoff, whole.parent) + "\n\n" + prompt
    session_registry.publish(
        session_id,
        state=state,
        engine="claude",
        cwd=str(whole.parent),
        launch_info=session_registry.LaunchInfo(prompt=prompt),
        launcher_session_id=launcher,
    )


@pytest.mark.parametrize("codex", [False, True])
def test_user_prompt_stays_quiet_and_posttooluse_warns_on_bloat(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, codex: bool
) -> None:
    path = tmp_path / "work-contract.md"
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    extra = {"turn_id": "turn"} if codex else {}
    session = "contract-body-" + ("codex" if codex else "claude")
    path.write_text("目的: A全体の完了\n", encoding="utf-8")
    result = run_hook(
        "user_prompt_submit", {"session_id": session, "hook_event_name": "UserPromptSubmit", "prompt": "状況は？", **extra}
    )
    assert result.returncode == 0
    parsed = json.loads(result.stdout) if result.stdout else {}
    context = parsed.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert str(path) not in context
    assert "発話の理解" in context
    short_payload = {
        "session_id": session,
        "hook_event_name": "PostToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": str(path), "content": "短い契約\n"},
        **extra,
    }
    short_edit = run_hook("posttooluse", short_payload)
    assert short_edit.returncode == 0 and "4000文字" not in short_edit.stdout
    long_body = "目的: 肥大化の防止\n" + ("記録行\n" * 1100)
    path.write_text(long_body, encoding="utf-8")
    updated = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(updated, updated))
    long_payload = {
        "session_id": session,
        "hook_event_name": "PostToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": str(path), "content": long_body},
        **extra,
    }
    long_edit = run_hook("posttooluse", long_payload)
    assert long_edit.returncode == 0
    assert "4000文字を超えています" in long_edit.stdout


def test_compaction_delivers_the_contract_reference(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "work-contract.md"
    path.write_text("目的: A全体\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    assert rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": "s"})) == 0
    output = capsys.readouterr().out
    assert "目的: A全体" not in output
    context = json.loads(output)["hookSpecificOutput"]["additionalContext"]
    assert str(path) in context and "作業契約の原本を読み取りツールで全文読み" in context
    assert "「更新する時点」" in context
    assert "`agent-toolkit/skills/work-contract/SKILL.md`「追加入力の統合」" in context


@pytest.mark.parametrize("codex", [False, True])
def test_updated_whole_contract_is_only_located_after_compaction(tmp_path, monkeypatch, codex):
    """全体作業契約が更新されても操作のたびに読ませず、圧縮後だけ所在を示す。  pyfltr: allow-comment"""
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    path = tmp_path / "whole.md"
    path.write_text("# 目的\n継続する\n", encoding="utf-8")
    handoff = tmp_path / "handoff.md"
    sid = "whole-update-" + str(codex)
    _publish_launch(sid, path, handoff)
    extra = {"turn_id": "turn"} if codex else {}
    path.write_text("# 目的\n継続する\n## 守る制約\n### 暫定規範\n契約専用の新規則\n", encoding="utf-8")
    operation = {"session_id": sid, "tool_name": "Judge", "tool_input": {}, **extra}
    assert "全体作業契約" not in run_hook("pretooluse", operation).stdout
    for body in (None, "引き継ぎの本文。\n"):
        if body is not None:
            handoff.write_text(body, encoding="utf-8")
        compact = run_hook(
            "rules_context", {"session_id": sid, "hook_event_name": "SessionStart", "source": "compact", **extra}
        )
        assert compact.returncode == 0
        assert f"全体作業契約`{path}`" in compact.stdout
        assert (f"自身の引き継ぎ記録`{handoff}`" in compact.stdout) is (body is not None)
        assert "契約専用の新規則" not in compact.stdout and "引き継ぎの本文" not in compact.stdout


def test_delegate_outside_registry_gets_no_contract_notice(monkeypatch):
    """登録簿に無い委譲先（組み込みの委譲機能の子など）へは、全体作業契約の案内と圧縮後の所在を出さない。"""
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    operation = {"session_id": "unregistered-delegate", "tool_name": "Judge", "tool_input": {}}
    assert "全体作業契約" not in run_hook("pretooluse", operation).stdout
    compact = run_hook(
        "rules_context", {"session_id": "unregistered-delegate", "hook_event_name": "SessionStart", "source": "compact"}
    )
    assert str(rules_context.SUBAGENT_PLAYBOOK_PATH) in compact.stdout
    assert "全体作業契約`" not in compact.stdout and "引き継ぎ記録`" not in compact.stdout


def test_unreadable_contract_diagnostic_reaches_public_response(tmp_path, monkeypatch, capsys):
    path = tmp_path / "work-contract.md"
    path.write_bytes(b"\xff")
    monkeypatch.setattr(work_contract, "record_path", lambda *_args: path)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args: tmp_path)
    payload = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "unreadable-contract"}
    assert rules_context.main(json.dumps(payload)) == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert str(path) in context and "UnicodeDecodeError" in context


def test_compaction_oversized_contract_delivers_location(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    path = tmp_path / "work-contract.md"
    path.write_text("要件" * 6000, encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda *_args: path)
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args: tmp_path)
    assert (
        rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": "large-contract"}))
        == 0
    )
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert work_contract.short_notice(path) in context
    assert "原本から戻せる履歴を除いてください" not in context
    assert "要件" * 10 not in context
