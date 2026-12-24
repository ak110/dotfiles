from __future__ import annotations

import datetime
import pathlib
import types

import pytest

from agent_toolkit._agents_server import continuation_wait, launch_prompts
from agent_toolkit._common import agents_db, session_state, task_documents

_ASKING = "続行できない区分: owner_input\n続行できない理由: 対象HEADが要る"


@pytest.mark.parametrize(
    ("message", "waits"),
    [
        (_ASKING, True),
        (f"```text\n{_ASKING}\n```", True),
        ("- 続行できない区分: `owner_input`\n  - 続行できない理由: 対象HEADが要る", True),
        ("**続行できない区分: owner_input**\n**続行できない理由: 対象HEADが要る**", True),
        (f"確認した結果を返す。\n{_ASKING}", True),
        ("続行できない区分: external_wait\n続行できない理由: CIを待つ", False),
        (f"状態: completed\n{_ASKING}", False),
    ],
)
def test_reply_wait_is_noticed_in_any_layout(monkeypatch: pytest.MonkeyPatch, message: str, waits: bool) -> None:
    """委譲元の返事を待つ返却は、書き方によらず返答待ちとして知らせる。  pyfltr: allow-comment"""
    document = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "exec-review")
    info = types.SimpleNamespace(turn_seq=3, session_updated_at=datetime.datetime.now(datetime.UTC).isoformat())
    monkeypatch.setattr(
        continuation_wait, "_current_waiting_response", lambda *_args: (info, document, message.strip().splitlines())
    )

    snapshot = continuation_wait.continuation_wait_snapshot("child")

    assert (snapshot is not None and snapshot[0] == 3) is waits


@pytest.mark.parametrize("marked", [True, False])
def test_reply_notice_follows_the_receipt_of_the_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, marked: bool
) -> None:
    """runnerの担当はDBの受け取りだけで、管理サービスの担当は会話の状態の印で案内を決める。  pyfltr: allow-comment"""
    monkeypatch.setattr(continuation_wait, "continuation_wait_seconds", lambda *_args, **_kwargs: 5)
    record = {"owner_agent_id": "main", "pending_observation": marked}
    tracked = {"agents_server_sessions": {"a2-one": record, "legacy": record}}
    monkeypatch.setattr(session_state, "read_state", lambda _: tracked)

    def noticed(conversation: str = "root") -> set[str]:
        runner_agents = agents_db.receivable(conversation, "root.json", conversation, tmp_path, parent=None)
        notices = continuation_wait.continuation_notices(conversation, set(), tmp_path, runner_agents)
        return {notice["session_id"] for notice in notices}

    legacy = set() if marked else {"legacy"}
    with agents_db.connect(tmp_path) as connection:
        opening = agents_db.create(
            connection,
            agent_id="a2-one",
            owner_root="root",
            owner_writer="root.json",
            launcher="root",
            parent_id=None,
            cwd="/work",
            caller={"environment": {}},
            plugin_root="/plugin",
            launch={},
            row={"turn_seq": 1},
        )
        agents_db.finish_turn(
            connection, "a2-one", turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"}, answers={opening: {}}
        )
        assert noticed() == legacy
        agents_db.consume(connection, [report["id"] for report in agents_db.pending_reports(connection, ["a2-one"])])
        assert noticed() == {"a2-one", *legacy}
        agents_db.take_over(connection, ["root"], owner_root="next", owner_writer="root.json", launcher="next", parent_id=None)
        assert noticed() == legacy
        assert noticed("next") == {"a2-one", *legacy}
