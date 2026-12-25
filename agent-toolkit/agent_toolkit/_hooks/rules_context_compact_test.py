from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_toolkit._atk.wi import listing
from agent_toolkit._atk.wi.formatters import NewWorkItem
from agent_toolkit._common import agents_db, session_review, session_review_analysis
from agent_toolkit._common.session_state import PROCESS_WI_STATE_KEY, update_state
from agent_toolkit._hooks import (
    agents_server_observations,
    agents_server_session_advisor,
    rules_context,
)
from agent_toolkit._testing import agent_rows
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules
from agent_toolkit._testing.rules_context_support import _disable_review_model_start as _disable_review_model_start
from agent_toolkit._testing.rules_context_support import _output


@pytest.mark.parametrize("result", ["answer", "failed", "unselected", "delegated"])
def test_compact_restores_answered_uwi_notice(tmp_path, monkeypatch, capsys, result):
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    if result == "delegated":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    sid = "answer-stage"
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    monkeypatch.setattr(rules_context, "compose_session_start", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args: tmp_path)
    update_state(sid, lambda state: {**state, PROCESS_WI_STATE_KEY: True})

    def load(_session):
        if result == "failed":
            raise ValueError("一覧未取得")
        if result == "unselected":
            return None
        return (NewWorkItem("20261123-145959-001.md", "process-wi", False, answered_inbox=True),)

    monkeypatch.setattr(listing, "progress_new_wis", load)
    assert rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": sid})) == 0
    output = _output(capsys)
    assert ("20261123-145959-001.md" in output) == (result == "answer")
    assert ("確かめられない（ValueError）" in output) == (result == "failed")
    assert ("--answered=yes" in output) == (result in {"answer", "failed"})


@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
@pytest.mark.parametrize("waiting", [False, True])
def test_compact_public_notice_uses_current_stage(tmp_path, monkeypatch, capsys, host, waiting):
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    monkeypatch.setattr(rules_context, "compose_session_start", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(rules_context, "_compaction_notice", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args: tmp_path)
    if waiting:
        rules_context.update_state("stage", lambda current: {**current, "waiting": {"target": "child"}})
    assert (
        rules_context.main(
            json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": "stage"}), host=host
        )
        == 0
    )
    output = _output(capsys)
    assert "セッションが圧縮された" in output
    assert "作業契約とセッションの要約で、作業の目的と現行の依頼を復元してください" in output
    assert "再開時に案内された資料" in output
    assert "次に行う操作・判断の条件" in output
    assert "作業契約とセッションの要約だけ" not in output
    assert "compaction-recovery.md" not in output


@pytest.mark.parametrize("own_wait", [False, True])
def test_compact_delegation_wait_is_scoped_to_current_owner(tmp_path, monkeypatch, capsys, own_wait):
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "state")
    monkeypatch.setattr(rules_context, "compose_session_start", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args: tmp_path)
    monkeypatch.setattr(
        agents_server_observations.shared_roots,
        "resolve_wait_identity",
        lambda *_args: SimpleNamespace(root_session_id="root", file_name="own.json"),
    )
    owners = ["other.json", "own.json"] if own_wait else ["other.json"]
    monkeypatch.setattr(agents_server_observations, "_held_wait_lock_owners", lambda _root: owners)
    monkeypatch.setattr(
        agents_server_observations.agents_db, "receivable", lambda *_args, **_kwargs: {"running": True, "reply": False}
    )
    monkeypatch.setattr(
        agents_server_session_advisor,
        "continuation_wait_snapshot",
        lambda identifier: (1, 5) if identifier == "reply" else None,
    )
    payload = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "compact-wait"}
    assert rules_context.main(json.dumps(payload), host="claude") == 0
    output = _output(capsys)
    assert "未回収: running" in output and "応答待ち: reply" in output
    if own_wait:
        assert "自セッションが待機中: running" in output and "待機の再開は不要" in output
    else:
        assert "自セッションに有効な待機なし" in output and "待機の再開が必要: running" in output


def test_compaction_with_an_unreadable_agent_database_keeps_the_recovery_guidance(tmp_path, monkeypatch, capsys):
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "state")
    monkeypatch.setattr(rules_context, "compose_session_start", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args: tmp_path)
    monkeypatch.setattr(rules_context, "_compaction_notice", lambda *_args, **_kwargs: "圧縮後の案内")
    agent_rows.start("a2-child", "compact-broken")
    agents_db.database_path().write_bytes(b"broken" * 1000)
    payload = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "compact-broken"}
    assert rules_context.main(json.dumps(payload), host="claude") == 0
    output = _output(capsys)
    assert "圧縮後の案内" in output
    assert "担当の状態を読めない" in output and "`atk agents list`" in output


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_batch_compaction_names_current_analysis_and_only_unfinished(tmp_path, monkeypatch, capsys, host):
    for target_host in ("claude", "codex"):
        assert session_review.record(
            {"hook_event_name": "SessionStart", "session_id": "same", "transcript_path": str(tmp_path / "same.jsonl")},
            host=target_host,
        )
    path = tmp_path / "batch.json"
    writer = session_review.BatchWriter(path)
    writer.create({"run_id": "batch", "targets": session_review.pending(), "prepared": []})
    analysis = session_review_analysis.ensure(writer)
    text = analysis.read_text(encoding="utf-8")
    analysis.write_text(text.replace("| claude:same | 未着手 |", "| claude:same | 完了 |"), encoding="utf-8")
    monkeypatch.setenv(session_review.BATCH_ENV, str(path))
    assert (
        rules_context.main(
            json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": "batch"}), host=host
        )
        == 0
    )
    result = _output(capsys)
    assert str(analysis) in result
    assert "未完了の対象: codex:same。" in result
    assert "claude:same" not in result
