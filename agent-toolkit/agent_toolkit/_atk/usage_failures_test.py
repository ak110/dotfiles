from __future__ import annotations

import json

import pytest

from agent_toolkit._atk import usage_failures

_OLD_SIGNED_OUT = "Codex: ValueError: Codexのサブスクリプションアカウントを確認できない"


@pytest.mark.parametrize(
    ("text", "engine", "kind"),
    [
        (_OLD_SIGNED_OUT, "codex", "sign_in"),
        (
            "Claude: ValueError: auth statusが終了1で失敗した。claude auth statusで認証状態を確認してください",
            "claude",
            "sign_in",
        ),
        ("Codex: ValueError: 時間内に応答しませんでした", "codex", "other"),
        ("agy: 取得失敗", "agy", "other"),
        ("利用枠を取得できません。", None, "other"),
    ],
)
def test_failures_from_an_older_version_are_converted(text: str, engine: str | None, kind: str) -> None:
    expected = [{"engine": engine, "kind": kind, "message": text}]
    assert usage_failures.received({"refresh_failures": [text]}) == expected


def test_failures_keep_their_values_whatever_the_text_says() -> None:
    failures: list[usage_failures.Failure] = [
        {"engine": "codex", "kind": "sign_in", "message": "言い換えた文"},
        {"engine": "claude", "kind": "other", "message": "Codex: 認証"},
    ]
    sent = json.loads(json.dumps(usage_failures.fields(failures)))
    assert usage_failures.received(sent) == failures
    assert sent["refresh_failures"] == ["言い換えた文", "Codex: 認証"], "以前のバージョンの画面は文字列だけを読む"


def test_values_left_by_a_newer_version_do_not_outlive_the_text_an_older_version_wrote() -> None:
    state = dict(usage_failures.fields([usage_failures.from_error("codex", usage_failures.SignInError("未ログイン"))]))
    assert usage_failures.received({**state, "refresh_failures": []}) == []
    (failure,) = usage_failures.received({**state, "refresh_failures": ["Claude: 取得失敗"]})
    assert (failure["engine"], failure["kind"]) == ("claude", "other")


def test_older_screens_can_still_name_the_product() -> None:
    names = {"claude": "Claude:", "codex": "Codex:", "agy": "agy:"}
    for engine, prefix in names.items():
        for failure in (usage_failures.without_reason(engine), usage_failures.from_error(engine, ValueError("失敗"))):
            assert failure["message"].startswith(prefix)
