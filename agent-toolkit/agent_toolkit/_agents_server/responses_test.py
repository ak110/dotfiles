"""`_agents_server/responses.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import json
import pathlib

import pytest

from agent_toolkit._agents_server import (
    delivery_records,
    record_paths,
    responses,
    result_projection,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def test_handoff_required_publishes_the_undelivered_instruction_route() -> None:
    response = responses.public_send_message_response(
        {
            "delivery": "reply_handoff_required",
            "label": "担当",
            "handoff_from": "predecessor",
            "handoff_record_only": True,
            "handoff_reason": "preferred_recovered",
            "previous_result": {"status": "completed", "agent_message": "前回の結果"},
        }
    )

    assert response["handoff_from"] == "predecessor"
    assert response["handoff_record_only"] is True
    assert response["handoff_reason"] == "preferred_recovered"
    assert "未配送" in response["next_action"]
    assert "start_status" in response["next_action"]
    assert "handoff_retry_failed" in response["next_action"]
    assert "previous_result" not in response


def test_observed_session_identity_uses_last_identity_from_unique_physical_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    record = tmp_path / "session.jsonl"
    # Codex 0.160.1の記録の`turn_context`行の形（最上位の`type`、`payload`の`model`と`effort`）を写した。
    entries = [
        {"type": "turn_context", "payload": {"cwd": "/work", "model": "gpt-6-sol", "effort": "high"}},
        {"type": "event_msg", "payload": {"type": "token_count"}},
        {"type": "turn_context", "payload": {"cwd": "/work", "model": "gpt-6.1-sol", "effort": "medium"}},
    ]
    record.write_text("".join(f"{json.dumps(entry)}\n" for entry in entries), encoding="utf-8")
    monkeypatch.setattr(
        record_paths,
        "find_session_record",
        lambda _session_id: record_paths.SessionRecord("codex", (record,)),
    )

    assert responses.observed_session_identity("session") == {
        "engine": "codex",
        "model": "gpt-6.1-sol",
        "effort": "medium",
        "source": "observed",
    }


@pytest.mark.parametrize("delivery", ["reply_failed", "reply_ambiguous", "reply_started"])
@pytest.mark.parametrize("error_info", [None, "threadStateIncompatible", "threadWriterConflict"])
def test_reply_guidance_distinguishes_writer_conflict(delivery: str, error_info: str | None) -> None:
    """公開射影は失敗した再開のwriter競合だけに専用の再送条件を付ける。"""
    response = responses.public_send_message_response(
        {"delivery": delivery, "label": "担当", "error": {"codexErrorInfo": error_info}}
    )
    assert "error" not in response
    if delivery == "reply_failed" and error_info == "threadWriterConflict":
        assert "未配送" in response["next_action"]
        assert "解放を確認" in response["next_action"]
        assert "同じ`session_id`へ`send_message`を再送" in response["next_action"]
    elif delivery == "reply_started":
        assert "next_action" not in response
    else:
        assert response["next_action"] == responses.REPLY_NEXT_ACTIONS[delivery]


@pytest.mark.parametrize("delivery", ["reply_started", "steered", "reply_failed", "reply_ambiguous"])
def test_reply_guidance_keeps_previous_wait_distinct_from_delivery(delivery: str) -> None:
    """旧turnが待機表明でも、新たに配送した入力の再送を促さない。"""
    previous = result_projection.with_result_next_action(
        {"status": "completed", "agent_message": "待機中: child", "error": {"heldResultFinalized": True}}, "scope-review"
    )
    answer = responses.public_send_message_response(
        {"delivery": delivery, "label": "scope-review", "previous_result": previous}
    )
    assert "send_message" not in answer["previous_result"]["next_action"]
    assert "read_requirements" not in answer["previous_result"]
    if delivery in {"reply_started", "steered"}:
        assert "再送せず" in answer["next_action"]
        assert "`atk agents wait`" in answer["next_action"]
    elif delivery == "reply_ambiguous":
        action = answer["next_action"]
        assert "同じIDでも別IDでも送り直さない" in action
        assert "`agent-toolkit:delegate/references/wait.md`「追送の配送が未確定の場合」" in action
        assert "根拠が不足する間は保留" in action and "`atk agents wait`で正式な終了または失敗" in action
    else:
        assert answer["next_action"] == responses.REPLY_NEXT_ACTIONS[delivery]


@pytest.mark.parametrize("wake", [False, True])
@pytest.mark.parametrize("admission", [False, True])
def test_resend_guidance_matches_the_id_reservation(wake: bool, admission: bool) -> None:
    records = delivery_records.DeliveryRecords(None)
    token = "a" * 32
    ident = f"root-wake-1-{token}" if wake else "ordinary"
    assert records.reserve("dest", ident, attempt=token) is None
    response = {"delivery": "reply_failed", "label": "担当"}
    if admission:
        records.record_before_admission("dest", ident, token)
        evidence = records.receipt("dest", ident)
        assert evidence is not None
        public = responses.public_send_message_response({**response, "delivery_evidence": evidence})
    else:
        failed: delivery_records.DeliveryResponse = {
            "delivery": "reply_failed",
            "label": "担当",
            "error": {"requestNotSent": True},
        }
        records.record_delivery_response("dest", ident, token, failed, codex=True)
        public = responses.public_send_message_response(failed)
    action = public["next_action"]
    assert public["delivery_evidence"]["next_action"] == action
    reserved = records.reserve("dest", ident, attempt="fresh")
    if wake:
        assert "次の点検" in action and "新しい配送ID" in action and reserved == "not_delivered"
    else:
        assert "同じ本文と配送ID" in action and reserved is None
