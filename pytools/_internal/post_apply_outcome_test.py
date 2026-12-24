import pytest

from pytools._internal import post_apply_outcome


def test_failure_requires_action() -> None:
    with pytest.raises(ValueError, match="次の操作"):
        post_apply_outcome.PostApplyOutcome(failure="設定を書き込めなかった")


@pytest.mark.parametrize("action", ["", " ", "\n\t"])
def test_failure_rejects_empty_action(action: str) -> None:
    with pytest.raises(ValueError, match="次の操作"):
        post_apply_outcome.PostApplyOutcome(failure="設定を書き込めなかった", next_action=action)


def test_action_requires_failure() -> None:
    with pytest.raises(ValueError, match="失敗理由"):
        post_apply_outcome.PostApplyOutcome(next_action="update-dotfilesを再実行する")


@pytest.mark.parametrize("reason", ["", " \n\t"])
def test_failure_rejects_empty_reason(reason: str) -> None:
    with pytest.raises(ValueError, match="失敗理由"):
        post_apply_outcome.PostApplyOutcome(failure=reason, next_action="update-dotfilesを再実行する")


@pytest.mark.parametrize("changed", [False, True])
def test_success_and_skip_need_no_failure_information(changed: bool) -> None:
    outcome = post_apply_outcome.PostApplyOutcome(changed=changed)
    assert outcome.failure is None
    assert outcome.next_action is None
