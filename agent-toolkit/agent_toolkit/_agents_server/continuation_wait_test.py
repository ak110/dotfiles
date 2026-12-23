from __future__ import annotations

import datetime
import types

import pytest

from agent_toolkit._agents_server import continuation_wait, launch_prompts
from agent_toolkit._common import task_documents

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
