from __future__ import annotations

import json
import pathlib
from typing import Any, Literal

import pytest

from agent_toolkit._agents_server import (
    codex_resume_state,
    handoff_next_action,
    retained_results,
    session_handoff,
    shared_layout,
    state,
    wait_output,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._common import session_registry, state_paths


@pytest.mark.parametrize("engine", ["claude", "codex", "agy", "opencode", "unknown"])
@pytest.mark.parametrize("status", ["failed", "completed"])
@pytest.mark.parametrize(
    "error",
    [
        None,
        {"message": "一般的な失敗"},
        {"codexErrorInfo": "usageLimitExceeded"},
        {"apiErrorStatus": 429},
        {"apiErrorStatus": 429, "usageLimit": {"limit_type": "five_hour"}},
        {"apiErrorStatus": 503},
        {"message": json.dumps({"error": {"param": "model"}})},
        {"message": json.dumps({"error": {"param": "effort"}})},
        {"apiErrorStatus": 404, "stderr": "model_not_found"},
        {"apiErrorStatus": 429, "message": "model_not_found", "usageLimit": {"limit_type": "five_hour"}},
    ],
)
def test_result_guidance_preserves_backend_availability_contract(
    engine: str, status: Literal["failed", "completed"], error: Any
) -> None:
    predecessor = state.SessionResumeState("predecessor", "", None, None, engine, status=status, error=error)
    expected = session_handoff.availability_reason(predecessor) is not None
    action = handoff_next_action.result_next_action(
        {"session_id": "predecessor", "engine": engine, "status": status, "error": error}
    )
    assert (action is not None) == expected
    if action is not None:
        assert '"handoff_from": "predecessor"' in action


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ({"codexErrorInfo": "threadWriterConflict"}, "再送"),
        ({"codexErrorInfo": "threadStateIncompatible"}, "handoff_from"),
        ({"message": "Codex connection rejected the request"}, "handoff_from"),
        ({"message": "Codex connection rejected the request。詳細はログにある"}, "handoff_from"),
        ({"message": "再開の一般的な拒否"}, None),
    ],
)
def test_result_guidance_distinguishes_resume_failure(error: dict[str, str], expected: str | None) -> None:
    """終了時もwriter競合の解放条件を保持し、既存の引き継ぎ案内と区別する。"""
    action = handoff_next_action.result_next_action(
        {"session_id": "predecessor", "engine": "codex", "status": "failed", "error": error}
    )
    if expected is None:
        assert action is None
    else:
        assert action is not None and expected in action
        if expected == "再送":
            assert "未配送" in action and "可能性" in action and "解放を確認" in action
            assert "handoff_from" not in action


@pytest.mark.parametrize("session_id", [None, "", 0])
def test_result_guidance_omits_handoff_without_predecessor_id(session_id: Any) -> None:
    """前任のsession_idが無い失敗では、`handoff_from: null`の案内を出さない。"""
    result = {
        "engine": "codex",
        "status": "failed",
        "error": {"message": "Codex connection rejected the request"},
    }
    if session_id is not None:
        result["session_id"] = session_id
    assert handoff_next_action.result_next_action(result) is None


@pytest.mark.parametrize("origin", ["temporary", "user", "initial", "explicit"])
@pytest.mark.parametrize("remaining", [True, False])
def test_write_failure_only_finishes_draft_when_settings_are_exhausted(monkeypatch, origin, remaining):
    from agent_toolkit._atk import config_resolution

    candidates = "codex:sol/medium" + (",agy:fixture/high" if remaining else "")
    monkeypatch.setattr(config_resolution, "stage_model_candidates", lambda *_a, **_kw: (candidates, origin))
    monkeypatch.setattr(config_resolution, "usable_user_candidates", lambda *_: candidates)
    result = {
        "session_id": "predecessor",
        "engine": "codex",
        "model": "sol",
        "model_type": "write",
        "status": "failed",
        "error": {"codexErrorInfo": "usageLimitExceeded"},
    }
    action = handoff_next_action.result_next_action(result)
    assert action is not None
    if remaining or origin in {"initial", "explicit"}:
        assert "handoff_from" in action
    else:
        assert "下書き" in action and "handoff_from" not in action and "起動" not in action
    result["error"] = {"codexErrorInfo": codex_resume_state.INCOMPATIBLE_STATE}
    action = handoff_next_action.result_next_action(result)
    assert action is not None and "handoff_from" in action


def test_result_guidance_never_offers_a_handoff_the_runner_agents_refuse() -> None:
    """runnerの担当は`handoff_from`を断るため、断られる操作を次の操作として示さない。  pyfltr: allow-comment"""
    action = handoff_next_action.result_next_action(
        {
            "session_id": "a2-8588bdd5",
            "engine": "agy",
            "status": "failed",
            "error": {"message": "Individual quota reached.", "apiErrorStatus": 429},
        }
    )
    assert action == handoff_next_action.RESTART_AGENT
    ended = {
        "session_id": "a2-8588bdd5",
        "status": "completed",
        "agent_message": "続行できない区分: context_handoff\n続行できない理由: 容量の区切り",
    }
    guided = wait_output.with_result_next_action(ended)["next_action"]
    assert "新しい担当を起動する" in guided and "`handoff_from`で後任へ" not in guided


def _record_successor(predecessor: str, successor: str, state_root: pathlib.Path | None) -> None:
    session_registry.publish(
        predecessor, state=session_registry.PublicationState.RESULT_FAILED, engine="codex", turn_seq=1, state_root=state_root
    )
    assert session_registry.claim_handoff(predecessor, state_root=state_root) == ("claimed", None)
    assert session_registry.finish_handoff(predecessor, successor, state_root=state_root) == successor


def _assert_successor_guidance(action: str | None) -> None:
    assert action is not None
    assert "successor" in action and "引き継ぎ済み" in action
    assert "handoff_from" not in action and "send_message" not in action


def test_result_guidance_points_to_registered_successor(tmp_path: pathlib.Path) -> None:
    """後任の確定前は初回の引き継ぎを、確定後は同じ前任から起動し直さず既存の後任を案内する。  pyfltr: allow-comment

    2026-11-29、後任の起動後に回収した前任の終了結果が引き継ぎを案内し、同じ前任から後任が2件起動した。
    """
    result = {
        "session_id": "predecessor",
        "engine": "codex",
        "status": "failed",
        "error": {"message": "Codex connection rejected the request"},
    }
    before = handoff_next_action.result_next_action(result, state_root=tmp_path)
    assert before is not None and '"handoff_from": "predecessor"' in before
    _record_successor("predecessor", "successor", tmp_path)
    _assert_successor_guidance(handoff_next_action.result_next_action(result, state_root=tmp_path))


@pytest.mark.parametrize("status", ["failed", "interrupted", "completed"])
def test_wait_collection_keeps_body_and_points_to_registered_successor(tmp_path: pathlib.Path, status: str) -> None:
    """`atk agents wait`が回収する前任の結果は、本文を保ったまま後任の確定前後で次の操作だけを変える。  pyfltr: allow-comment"""
    result = {"session_id": "predecessor", "status": status, "agent_message": "前任の返却"}
    before = wait_output.with_result_next_action(dict(result), tmp_path)
    assert before["agent_message"] == "前任の返却"
    assert "引き継ぎ済み" not in before.get("next_action", "")
    _record_successor("predecessor", "successor", tmp_path)
    after = wait_output.with_result_next_action(dict(result), tmp_path)
    assert after["agent_message"] == "前任の返却" and after["status"] == status
    _assert_successor_guidance(after["next_action"])


def test_retained_and_restored_results_point_to_registered_successor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """退避結果と管理サービスの復元結果も、前任の登録から同じ判定を得る。  pyfltr: allow-comment"""
    state_root = state_paths.state_dir()
    path = shared_layout.results_directory("root", state_root) / "predecessor.json"
    finalized_at = "2026-11-29T03:00:00Z"
    error = {"message": "Codex connection rejected the request"}
    body = {
        "session_id": "predecessor",
        "engine": "codex",
        "status": "failed",
        "agent_message": "前任の返却",
        "error": error,
        "finalized_at": finalized_at,
    }
    resume_state = state.SessionResumeState(
        "predecessor",
        str(tmp_path),
        None,
        None,
        engine="codex",
        status="failed",
        agent_message="前任の返却",
        error=error,
        finalized_at=finalized_at,
        turn_seq=1,
    )

    def collect(turn_seq: int) -> tuple[dict[str, Any], dict[str, Any]]:
        retained_results.publish_result(path, {**body, "turn_seq": turn_seq})
        taken, error = retained_results.take_result("root", "predecessor", "root.json", collector="test", state_root=state_root)
        assert error is None and taken is not None
        restored = AgentsServerManager._stopped_result_response(resume_state)
        assert restored is not None
        return taken, restored

    for before in collect(1):
        assert before["agent_message"] == "前任の返却"
        assert '"handoff_from": "predecessor"' in before["next_action"]
    _record_successor("predecessor", "successor", None)
    for after in collect(2):
        assert after["agent_message"] == "前任の返却"
        _assert_successor_guidance(after["next_action"])


@pytest.mark.parametrize(
    ("task_role", "expected"),
    [("exec-review.subagent.md", True), ("exec.subagent.md", False), (None, False)],
)
def test_result_guidance_asks_review_successor_for_current_round_inputs(
    tmp_path: pathlib.Path, task_role: str | None, expected: bool
) -> None:
    """実行レビューの前任だけ、今の`round`・`対象HEAD`・`前回確認版`を後任の`prompt`へ書く案内を足す。  pyfltr: allow-comment

    2026-12-08、round5の途中で止まった担当の後任が、前任の最初の依頼にあったround1の対象HEADで判定した。
    """
    session_registry.publish(
        "predecessor",
        state=session_registry.PublicationState.RESULT_FAILED,
        engine="codex",
        turn_seq=1,
        launch_info=session_registry.LaunchInfo(prompt="依頼", task_role=task_role),
        state_root=tmp_path,
    )
    result = {
        "session_id": "predecessor",
        "engine": "codex",
        "status": "failed",
        "error": {"codexErrorInfo": "usageLimitExceeded"},
    }
    action = handoff_next_action.result_next_action(result, state_root=tmp_path)
    assert action is not None and '"handoff_from": "predecessor"' in action
    assert all(word in action for word in ("`round`", "`対象HEAD`", "`前回確認版`")) == expected
    assert action.endswith(handoff_next_action.HANDOFF_MODEL_INPUTS) != expected
