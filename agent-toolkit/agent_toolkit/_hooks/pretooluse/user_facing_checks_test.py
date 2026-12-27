from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._common import agents_db, message_format, state_paths, task_documents
from agent_toolkit._hooks import antigravity
from agent_toolkit._testing.pretooluse_support import _plan_file_state_env, _run


def _question_payload(session_id: str = "ask-user-session", tool_name: str = "AskUserQuestion") -> dict[str, Any]:
    return {
        "tool_name": tool_name,
        "tool_input": {
            "questions": [
                {
                    "question": "この方針で進めてよいですか？",
                    "header": "方針確認",
                    "options": [{"label": "進める", "description": "方針どおり進める"}],
                }
            ]
        },
        "session_id": session_id,
    }


def _record_review_agent(
    tmp_path: pathlib.Path,
    owner_session: str,
    verdict_text: str,
    conv_id: str = "0c9b4a1e-2222-4333-8444-555566667777",
    *,
    label: str = "uwi-question-review",
    task_role: str = "uwi-question-review.subagent.md",
) -> str:
    header = task_documents.task_prompt_header(pathlib.Path("/plugin/skills/delegate/roles/uwi-question-review.subagent.md"))
    delivery = message_format.xml_message(
        "atk-auto", f"{header}\n原稿: /tmp/draft.md", {"source": "agents-server", "kind": "delivery"}
    )
    rows = [
        {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": delivery}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": verdict_text}]}},
    ]
    path = tmp_path / f"claude/projects/repo/{conv_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    columns = {
        "owner_root": owner_session,
        "owner_writer": f"{owner_session}.json",
        "cwd": "/",
        "plugin_root": "/",
        "launcher": owner_session,
    }
    with agents_db.connect(tmp_path / "state") as connection:
        return agents_db.adopt(
            connection,
            conv_id,
            caller={},
            resume={},
            row={"turn_seq": 1, "task_role": task_role, "label": label},
            **columns,
        )


def _env(tmp_path: pathlib.Path) -> dict[str, str]:
    return {
        **_plan_file_state_env(tmp_path),
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
    }


def test_ask_user_question_blocked_without_review(tmp_path: pathlib.Path) -> None:
    result = _run(_question_payload("unreviewed-session"), env_overrides=_env(tmp_path))
    assert result.returncode == 0
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "uwi-question-review" in output["permissionDecisionReason"]
    assert "atk agents review-unavailable" in output["permissionDecisionReason"]


def test_ask_user_question_allowed_with_approved_review_and_consumed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    env = {**_env(tmp_path), "AGENT_TOOLKIT_STATE_DIR": str(tmp_path / "state")}
    sid = "reviewed-session"
    _record_review_agent(tmp_path, sid, "判定: ask_user\n理由: 外部仕様の方針確認のため出してよい。")

    first = _run(_question_payload(sid), env_overrides=env)
    assert first.returncode == 0
    first_out = json.loads(first.stdout)["hookSpecificOutput"] if first.stdout.strip() else {}
    assert first_out.get("permissionDecision") != "deny"

    second = _run(_question_payload(sid), env_overrides=env)
    assert second.returncode == 0
    second_out = json.loads(second.stdout)["hookSpecificOutput"]
    assert second_out["permissionDecision"] == "deny"


def test_ask_user_question_allowed_once_with_unavailable_reason(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    sid = "unavailable-session"
    with pytest.raises(SystemExit) as exited:
        atk.main(
            ["agents", "review-unavailable", "--session-id", sid, "--reason", "利用枠上限で起動できない"],
            home=tmp_path,
        )
    assert exited.value.code == 0

    env = {**_env(tmp_path), "AGENT_TOOLKIT_STATE_DIR": str(tmp_path / "state")}
    first = _run(_question_payload(sid), env_overrides=env)
    assert first.returncode == 0
    first_out = json.loads(first.stdout)["hookSpecificOutput"] if first.stdout.strip() else {}
    assert first_out.get("permissionDecision") != "deny"

    second = _run(_question_payload(sid), env_overrides=env)
    assert second.returncode == 0
    second_out = json.loads(second.stdout)["hookSpecificOutput"]
    assert second_out["permissionDecision"] == "deny"


def test_antigravity_ask_question_is_blocked_without_review(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setenv("AGENT_TOOLKIT_STATE_DIR", str(tmp_path / "state"))
    payload = {
        "conversationId": "agy-unreviewed-session",
        "workspacePaths": [str(tmp_path)],
        "toolCall": {
            "name": "ask_question",
            "args": {"questions": [{"question": "進めてよいですか？", "options": ["はい", "いいえ"]}]},
        },
    }
    assert antigravity.main(json.dumps(payload, ensure_ascii=False), event="PreToolUse") == 0
    response = json.loads(capsys.readouterr().out)
    assert response["decision"] == "deny"
    assert "uwi-question-review" in response["reason"]


@pytest.mark.parametrize("latest_verdict", ["rewrite", "agent_decides"])
def test_ask_user_question_blocked_when_latest_review_is_not_ask_user_despite_older_approval(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, latest_verdict: str
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    env = {**_env(tmp_path), "AGENT_TOOLKIT_STATE_DIR": str(tmp_path / "state")}
    sid = f"latest-{latest_verdict}-session"
    _record_review_agent(tmp_path, sid, "判定: ask_user\n理由: 古いUWIの合格。", conv_id="0c9b4a1e-3333-4333-8444-555566667771")
    _record_review_agent(
        tmp_path, sid, f"判定: {latest_verdict}\n理由: 最新の確認は不合格。", conv_id="0c9b4a1e-3333-4333-8444-555566667772"
    )
    with agents_db.connect(tmp_path / "state") as conn:
        conn.execute(
            "UPDATE agents SET row = json_set(row, '$.updated_at', '2026-12-27T01:00:00+09:00') WHERE conv_id = ?",
            ("0c9b4a1e-3333-4333-8444-555566667771",),
        )
        conn.execute(
            "UPDATE agents SET row = json_set(row, '$.updated_at', '2026-12-27T02:00:00+09:00') WHERE conv_id = ?",
            ("0c9b4a1e-3333-4333-8444-555566667772",),
        )

    result = _run(_question_payload(sid), env_overrides=env)
    assert result.returncode == 0
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"


def test_ask_user_question_allows_second_approval_from_same_review_agent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    env = {**_env(tmp_path), "AGENT_TOOLKIT_STATE_DIR": str(tmp_path / "state")}
    sid = "same-agent-recheck-session"
    conv_id = "0c9b4a1e-4444-4333-8444-555566667777"
    _record_review_agent(tmp_path, sid, "判定: ask_user\n理由: 1問目は出してよい。", conv_id=conv_id)

    first = _run(_question_payload(sid), env_overrides=env)
    assert first.returncode == 0
    first_out = json.loads(first.stdout)["hookSpecificOutput"] if first.stdout.strip() else {}
    assert first_out.get("permissionDecision") != "deny"

    record_path = tmp_path / f"claude/projects/repo/{conv_id}.jsonl"
    more = [
        {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "2問目を判定してください。"}]}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "判定: ask_user\n理由: 2問目も出してよい。"}],
            },
        },
    ]
    record_path.write_text(
        record_path.read_text(encoding="utf-8") + "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in more),
        encoding="utf-8",
    )

    second = _run(_question_payload(sid), env_overrides=env)
    assert second.returncode == 0
    second_out = json.loads(second.stdout)["hookSpecificOutput"] if second.stdout.strip() else {}
    assert second_out.get("permissionDecision") != "deny"


def test_ask_user_question_picks_latest_verdict_time_across_review_agents_and_ignores_other_roles(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    env = {**_env(tmp_path), "AGENT_TOOLKIT_STATE_DIR": str(tmp_path / "state")}
    sid = "multi-agent-order-session"
    conv_a = "0c9b4a1e-5555-4333-8444-555566667771"
    conv_b = "0c9b4a1e-5555-4333-8444-555566667772"
    _record_review_agent(tmp_path, sid, "判定: rewrite\n理由: 不足あり。", conv_id=conv_a)
    _record_review_agent(tmp_path, sid, "判定: ask_user\n理由: Bは合格。", conv_id=conv_b)
    path_a = tmp_path / f"claude/projects/repo/{conv_a}.jsonl"
    path_b = tmp_path / f"claude/projects/repo/{conv_b}.jsonl"
    os.utime(path_a, (1000, 1000))
    os.utime(path_b, (2000, 2000))
    with agents_db.connect(tmp_path / "state") as conn:
        for idx in range(25):
            agents_db.adopt(
                conn,
                f"0c9b4a1e-6666-4333-8444-55556666{idx:04d}",
                caller={},
                resume={},
                row={"turn_seq": 1, "task_role": "exec.subagent.md", "label": f"worker-{idx}"},
                owner_root=sid,
                owner_writer=f"{sid}.json",
                cwd="/",
                plugin_root="/",
                launcher=sid,
            )

    first = _run(_question_payload(sid), env_overrides=env)
    assert first.returncode == 0
    first_out = json.loads(first.stdout)["hookSpecificOutput"] if first.stdout.strip() else {}
    assert first_out.get("permissionDecision") != "deny"

    more = [
        {
            "type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": "直した原稿を再判定してください。"}]},
        },
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "判定: ask_user\n理由: Aの再判定で合格。"}]},
        },
    ]
    path_a.write_text(
        path_a.read_text(encoding="utf-8") + "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in more),
        encoding="utf-8",
    )
    os.utime(path_a, (3000, 3000))

    second = _run(_question_payload(sid), env_overrides=env)
    assert second.returncode == 0
    second_out = json.loads(second.stdout)["hookSpecificOutput"] if second.stdout.strip() else {}
    assert second_out.get("permissionDecision") != "deny"


def test_ask_user_question_does_not_reuse_child_subagent_review_approval(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    env = {**_env(tmp_path), "AGENT_TOOLKIT_STATE_DIR": str(tmp_path / "state")}
    parent_sid = "parent-conversation"
    child_sid = "child-subagent"
    conv_id = "0c9b4a1e-7777-4333-8444-555566667777"
    _record_review_agent(tmp_path, child_sid, "判定: ask_user\n理由: 配下の担当のUWI合格。", conv_id=conv_id)
    with agents_db.connect(tmp_path / "state") as conn:
        conn.execute(
            "UPDATE agents SET owner_root = ?, parent_id = ?, launcher = ? WHERE conv_id = ?",
            (parent_sid, child_sid, child_sid, conv_id),
        )

    result = _run(_question_payload(parent_sid), env_overrides=env)
    assert result.returncode == 0
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"


def test_ask_user_question_matches_review_role_by_task_role_regardless_of_label(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    env = {**_env(tmp_path), "AGENT_TOOLKIT_STATE_DIR": str(tmp_path / "state")}
    sid = "custom-label-session"
    conv_ok = "0c9b4a1e-8888-4333-8444-555566667771"
    conv_ng = "0c9b4a1e-8888-4333-8444-555566667772"
    _record_review_agent(
        tmp_path, sid, "判定: ask_user\n理由: 別表示名の担当で合格。", conv_id=conv_ok, label="backup-plan-review"
    )
    path_ok = tmp_path / f"claude/projects/repo/{conv_ok}.jsonl"
    os.utime(path_ok, (1000, 1000))

    first = _run(_question_payload(sid), env_overrides=env)
    assert first.returncode == 0
    first_out = json.loads(first.stdout)["hookSpecificOutput"] if first.stdout.strip() else {}
    assert first_out.get("permissionDecision") != "deny"

    _record_review_agent(tmp_path, sid, "判定: rewrite\n理由: 別表示名の最新担当で不合格。", conv_id=conv_ng, label="q439")
    path_ng = tmp_path / f"claude/projects/repo/{conv_ng}.jsonl"
    os.utime(path_ng, (2000, 2000))

    second = _run(_question_payload(sid), env_overrides=env)
    assert second.returncode == 0
    second_out = json.loads(second.stdout)["hookSpecificOutput"]
    assert second_out["permissionDecision"] == "deny"
