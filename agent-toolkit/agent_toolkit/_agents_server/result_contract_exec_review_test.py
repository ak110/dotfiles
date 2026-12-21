from __future__ import annotations

from agent_toolkit._agents_server import launch_prompts, result_contract, state
from agent_toolkit._common import task_documents

_HEAD = "a" * 40
_OTHER_HEAD = "b" * 40


def _session(tmp_path, inputs: dict[str, str] | None = None, followups: tuple[str, ...] = ()):
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "exec-review")
    prompt = f"次の文書の手順を実行せよ（出所: {role}）。\n"
    if inputs is not None:
        prompt += "入力:\n" + "".join(f"{name}: {value}\n" for name, value in inputs.items())
    session = state.SessionState("exec-review", str(tmp_path), prompt=prompt)
    session.followup_prompts = tuple(followups)
    return session


def _reason(tmp_path, message: str, **session) -> str | None:
    result = {"status": "completed", "agent_message": message}
    return result_contract.invalid_result_reason(_session(tmp_path, **session), result)


def test_accepts_concise_return_without_ceremony_labels_or_review_table(tmp_path) -> None:
    message = f"状態: completed\nレビューHEAD: {_HEAD}\n未解決の指摘数: 0\n再レビュー: 不要（初回）\n"
    inputs = {"round": "1", "計画": str(tmp_path / "absent-plan.md"), "対象HEAD": _HEAD[:9]}
    assert _reason(tmp_path, message, inputs=inputs) is None


def test_rejects_mismatched_review_head_when_target_head_is_given(tmp_path) -> None:
    message = f"状態: completed\nレビューHEAD: {_OTHER_HEAD}\n未解決の指摘数: 0\n"
    reason = _reason(tmp_path, message, inputs={"対象HEAD": _HEAD})
    assert reason is not None
    assert "レビューHEAD" in reason and "対象HEAD" in reason


def test_review_uses_last_delivered_target_even_if_next_round_omits_it(tmp_path) -> None:
    inputs = {"対象HEAD": _HEAD}
    followups = (f"再レビューせよ\nround: 2\n対象HEAD: {_OTHER_HEAD}", "再レビューせよ\nround: 3")
    old = f"状態: completed\nレビューHEAD: {_HEAD}\n未解決の指摘数: 0\n"
    new = old.replace(_HEAD, _OTHER_HEAD)
    assert _reason(tmp_path, new, inputs=inputs, followups=followups) is None
    assert _reason(tmp_path, old, inputs=inputs, followups=followups) is not None
    assert _reason(tmp_path, old, inputs=inputs, followups=followups[1:]) is None
    latest = "c" * 40
    changed = (followups[0], f"再レビューせよ\nround: 3\n対象HEAD: {latest}")
    assert _reason(tmp_path, old.replace(_HEAD, latest), inputs=inputs, followups=changed) is None
    assert _reason(tmp_path, new, inputs=inputs, followups=changed) is not None


def test_original_document_head_is_checked_when_present(tmp_path) -> None:
    original = tmp_path / "result.md"
    original.write_text(f"状態: completed\nレビューHEAD: {_OTHER_HEAD}\n未解決の指摘数: 0\n", encoding="utf-8")
    assert _reason(tmp_path, f"状態: completed\n正式原本: {original}\n", inputs={"対象HEAD": _HEAD}) is not None

    original.write_text(f"状態: completed\nレビューHEAD: {_HEAD}\n未解決の指摘数: 0\n", encoding="utf-8")
    assert _reason(tmp_path, f"状態: completed\n正式原本: {original}\n", inputs={"対象HEAD": _HEAD}) is None


def test_unable_to_continue_is_not_checked(tmp_path) -> None:
    message = "続行できない区分: owner_input\n続行できない理由: 対象ブランチを取得できない\n"
    assert _reason(tmp_path, message, inputs={"対象HEAD": _HEAD}) is None
