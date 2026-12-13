"""`improvement_status_advisor`が、改善点の報告の書式と未調査の理由を送達の前後に通知することを確かめる。"""

import json

import pytest

from agent_toolkit._common import mcp_environment
from agent_toolkit._hooks import improvement_status_advisor, stop
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process


@pytest.fixture(autouse=True)
def _no_startup_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(mcp_environment.SESSION_START_INPUT_ENV, "{}")


def _payload(text: str, **extra: object) -> str:
    return json.dumps({"session_id": "improvement-status", "last_assistant_message": text, **extra}, ensure_ascii=False)


@pytest.mark.parametrize(
    "text",
    [
        "気付いた改善点: 再現しない失敗（AWI化ステータス: 不要 原因が未調査で、"
        "このセッションでは再現条件を特定できないため。必要なら調査する）",
        "- 気付いた改善点: A（AWI化ステータス: 不要 見送り 原因を調べていないため）",
    ],
)
def test_uninvestigated_reason_is_notified(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    decision, body = improvement_status_advisor.evaluate(_payload(text))
    assert decision == "notify"
    assert 'kind="warn"' in body
    assert "最小調査" in body
    assert "share/" not in body


@pytest.mark.parametrize(
    "text",
    [
        "気付いた改善点: A（AWI化ステータス: 不要 処置済み abc1234。原因は未確定だが同じ入力で再現しない）",
        "気付いた改善点: 終了証拠の再現条件（AWI化ステータス: 不要 被覆 原因は未確定だが、"
        "既存AWI 20261106-174207-001.mdへ観測と調査を引き継ぎ済み）",
        "気付いた改善点: A（AWI化ステータス: 不要 非欠陥 未調査を理由に見送らず、調査で仕様どおりと確認した）",
        "気付いた改善点: A（AWI化ステータス: 予定 認可待ち 原因が未調査）",
        "気付いた改善点: A（AWI化ステータス: 済 20261106-000000-001.md）",
        "```text\n気付いた改善点: A（AWI化ステータス: 不要 原因が未調査）\n```",
        "> 気付いた改善点: A（AWI化ステータス: 不要 原因が未調査）",
        "AWI化ステータス: 不要 原因が未調査（報告行の外の言及）",
    ],
)
def test_other_reports_examples_and_quotes_are_not_notified(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    assert improvement_status_advisor.evaluate(_payload(text)) == ("", "")


def test_subagent_and_delegated_session_are_not_notified(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "気付いた改善点: A（AWI化ステータス: 不要 原因が未調査）"
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    assert improvement_status_advisor.evaluate(_payload(text, agent_id="subagent-1")) == ("", "")
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    assert improvement_status_advisor.evaluate(_payload(text)) == ("", "")


def test_stop_aggregates_notice_without_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("improvement_status_advisor",))
    result = stop.evaluate(_payload("気付いた改善点: A（AWI化ステータス: 不要 原因が未調査）"))
    assert "decision" not in result
    output = result["hookSpecificOutput"]
    assert isinstance(output, dict)
    context = output["additionalContext"]
    assert "原因を調べていない" in context


@pytest.mark.parametrize(
    "text",
    [
        "作業中に自分の手順漏れを見つけたため、漏れた手順をその場で実施した。",
        "ユーザーの指摘で手順漏れが分かった。同じ誤りが再発していた。",
    ],
)
def test_stop_does_not_force_continuation_for_missing_record_lines(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("improvement_status_advisor",))
    for _ in range(3):
        assert stop.evaluate(_payload(text)) == {"terminalSequence": "\a"}


def test_stop_notice_is_not_repeated_after_continuation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    text = "気付いた改善点: A（AWI化ステータス: 不要 原因が未調査）"
    assert improvement_status_advisor.evaluate(_payload(text))[0] == "notify"
    assert improvement_status_advisor.evaluate(_payload(text, stop_hook_active=True)) == ("", "")


# test-copy-contract: 不正な報告区分の入力には書式修正だけを案内し、追加資料の取得へ誤誘導しない契約。
def test_format_correction_uses_delivered_template_without_extra_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    result = _run_hook_in_process(
        "improvement_status_advisor", _payload("気付いた改善点: A（AWI化ステータス: 不要。調査で正常と確認）")
    )
    assert result.returncode == 0
    assert not result.stderr
    output = json.loads(result.stdout)
    assert "decision" not in output
    body = output["hookSpecificOutput"]["additionalContext"]
    assert "の形に直してください。区分は" in body
    assert "cat -- " not in body
    assert "Get-Content" not in body


@pytest.mark.parametrize("shape", ["empty", "omitted", "other-report"])
@pytest.mark.parametrize("missing", [None, "作り込み側の候補", "見逃し側の候補", "比較結論"])
def test_deferral_comparison_fields_are_checked_before_delivery_and_at_stop(missing, shape, monkeypatch):
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    fields = {"作り込み側の候補": "既存処理へ統合", "見逃し側の候補": "境界の試行", "比較結論": "継続費用が防げる損失を上回る"}
    if missing is not None:
        if shape == "empty":
            fields[missing] = ""
        else:
            del fields[missing]
    text = "気付いた改善点: A。AWI化ステータス: 不要 見送り " + "; ".join(f"{key}: {value}" for key, value in fields.items())
    if missing is not None and shape == "other-report":
        text += "\n気付いた改善点: B。AWI化ステータス: 不要 見送り " + missing + ": 別報告の候補"
    payload = json.loads(_payload(text))
    before = improvement_status_advisor.format_guidance_notice(payload)
    after = improvement_status_advisor.evaluate(_payload(text))[1]
    if missing is None:
        assert not before and not after
    else:
        assert missing in before and 'kind="warn"' in before
        assert "permissionDecision" not in before
        assert missing in after


@pytest.mark.parametrize(
    ("text", "missing"),
    [
        ("気付いた改善点:\n- 誤検出\n- 未処置", ["誤検出", "未処置"]),
        ("気付いた改善点:\n- A AWI化ステータス: 修正\n* B AWI化ステータス: 済 20261213-115617-003.md", []),
        ("- 気付いた改善点: A AWI化ステータス: 修正\n+ 気付いた改善点: B AWI化ステータス: 予定 判断待ち", []),
        ("```\n気付いた改善点:\n- 誤検出\n```\n> 気付いた改善点:\n> - 未処置", []),
        ("気付いた改善点: 誤検出", ["誤検出"]),
        ("気付いた改善点:\n1. A AWI化ステータス: 修正\n2) 未処置\n\n- 範囲外", ["未処置"]),
        ("改善案:\n+ 未処置\n結果\n- 範囲外", ["未処置"]),
        ("気付いた改善点:\n- A AWI化ステータス: 修正\n```\n```\n- 範囲外", []),
    ],
)
def test_missing_status_before_delivery_and_at_stop(text, missing, monkeypatch):
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    before = improvement_status_advisor.format_guidance_notice(json.loads(_payload(text)))
    decision, after = improvement_status_advisor.evaluate(_payload(text))
    assert decision == ("notify" if missing else "")
    for notice in (before, after):
        if not missing:
            assert not notice
            continue
        assert "範囲外" not in notice
        for part in [
            *missing,
            'kind="warn"',
            "気付いた改善点:",
            "AWI化ステータス:",
            "済 <WI名>",
            "予定 <区分>",
            "修正",
            "不要 <区分>",
        ]:
            assert part in notice


def test_missing_status_keeps_category_warning(monkeypatch):
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    decision, body = improvement_status_advisor.evaluate(_payload("気付いた改善点:\n- 未処置\n- B AWI化ステータス: 予定"))
    assert decision == "notify"
    assert "未処置" in body and "判断待ち" in body
