from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    shared_layout,
)
from agent_toolkit._common import send_delivery_ids, session_registry
from agent_toolkit._testing import legacy_registry

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def test_cli_show_with_delivery_id_returns_delivery_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`atk agents show <session_id> --delivery-id <id>`で配送結果を照会できる。

    pyfltr: allow-comment
    """
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-show-cli")
    legacy_registry.publish(
        "old-session",
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        cwd=str(tmp_path),
        owner_root_session_id="root-show-cli",
        launcher_session_id="root-show-cli",
    )
    records = shared_layout.status_directory("root-show-cli") / "deliveries" / "old-session.json"
    records.parent.mkdir(parents=True)
    saved = {"mark": "accepted", "stage": "accepted", "reason": "応答で追送の受理を確認した"}
    records.write_text(json.dumps({"fwd-abc": saved}), encoding="utf-8")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "show", "old-session", "--delivery-id", "fwd-abc"])
    delivery = json.loads(capsys.readouterr().out)["delivery"]
    assert (delivery["delivery_id"], delivery["mark"], delivery["stage"]) == ("fwd-abc", "accepted", "accepted")


def test_hook_send_message_delivery_id_reuses_until_success(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PreToolUse hookは未確定のsend_messageと同じ宛先・本文の再送へ同じdelivery_idを付け、成功後に解除する。

    pyfltr: allow-comment
    """
    monkeypatch.setenv("AGENT_TOOLKIT_STATE_DIR", str(tmp_path))
    session_id = "hook-parent-session"
    base_input = {"session_id": "child-1", "prompt": "テスト指示"}

    first = send_delivery_ids.reserve(session_id, base_input, "main")
    assert first is not None
    did = first["delivery_id"]
    assert isinstance(did, str) and did.startswith("hook-")

    retried = send_delivery_ids.reserve(session_id, base_input, "main")
    assert retried is not None and retried["delivery_id"] == did

    different = send_delivery_ids.reserve(session_id, {"session_id": "child-1", "prompt": "別の指示"}, "main")
    assert different is not None and different["delivery_id"] != did

    send_delivery_ids.release(session_id, "main", first)
    after_success = send_delivery_ids.reserve(session_id, base_input, "main")
    assert after_success is not None and after_success["delivery_id"] != did


def test_uncertain_start_created_session_appears_in_caller_agents_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """未確定で返ったstartが後で作った担当が、status未反映・alias未設定でも呼出元の`atk agents list`に出る。

    pyfltr: allow-comment
    """
    caller_session = "caller-uncertain-start"
    created_session = "d2239013-0000-4000-8000-000000000001"
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", caller_session)

    legacy_registry.publish(
        created_session,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        cwd=str(tmp_path),
        engine="claude",
        model="claude-sonnet-4-6",
        effort="medium",
        model_type="execute",
        launch_kind="delegate",
        launch_info=session_registry.LaunchInfo(label="delayed-worker", prompt="遅延起動された作業"),
        owner_root_session_id="mcp-process-root-1",
        launcher_session_id=caller_session,
        turn_seq=1,
    )

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])
    listing = json.loads(capsys.readouterr().out)
    ids = [item["session_id"] for item in listing["sessions"]]
    assert created_session in ids
