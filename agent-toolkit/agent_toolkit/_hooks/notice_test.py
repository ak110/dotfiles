"""`_hook_notice`のblock通知整形契約を検証する。"""

import pytest

from agent_toolkit._common.rejection import Check
from agent_toolkit._common.session_state import read_state
from agent_toolkit._hooks.notice import (
    begin_delivery,
    block_formatter,
    consume_warning_blocks,
    emit_response,
    formatter,
    mark_treated,
    notice_cycle,
    record_delivery,
    resolve_notice,
    resolve_notice_in_state,
    set_warning_session_id,
    warning_formatter,
)
from agent_toolkit._hooks.notice_render import improvement_uninvestigated
from agent_toolkit._testing.helpers import auto_message_opening_attributes


def test_resolution_in_state_preserves_other_subjects_and_causes() -> None:
    selected = "stop|main|advisor|evaluate"
    retained = {
        "stop|child|advisor|evaluate": ["child"],
        "stop|main|advisor|other": ["other"],
        "stop|main|other|evaluate": ["hook"],
    }
    state = {"notice_fingerprints": {selected: ["old"], **retained}, "unrelated": 1}
    assert resolve_notice_in_state(state, "advisor", "evaluate", subject="main") is state
    assert state == {"notice_fingerprints": retained, "unrelated": 1}
    assert resolve_notice_in_state(state, "advisor", "evaluate", subject="main") is None


@pytest.mark.parametrize("fix", ["", " ", "\t"])
def test_block_formatter_rejects_empty_fix(fix: str) -> None:
    format_block = block_formatter("test/hook")

    with pytest.raises(ValueError):
        format_block("blocked", fix=fix)


def test_block_formatter_adds_fix_tag_and_suffix() -> None:
    """blockタグ、次の操作の行、共通サフィックスを同時に付与する。"""
    format_block = block_formatter("test/hook")

    message = format_block("blocked", fix="retry")

    assert auto_message_opening_attributes(message) == {"source": "test/hook", "kind": "block"}
    assert "\nblocked\nretry\n" in message
    assert message.endswith("</atk-auto>")


@pytest.mark.parametrize("dedicated", [False, True])
def test_actual_blocks_are_preserved_on_repeated_operations(monkeypatch: pytest.MonkeyPatch, tmp_path, dedicated: bool) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    format_block = block_formatter("test/protection") if dedicated else formatter("test/protection", default_tag="block")
    messages = []
    for _ in range(2):
        with notice_cycle("protected-session", "pretooluse", "main"):
            messages.append(format_block("所有を確認できない終了操作", fix="自分が起動した対象を指定する"))
    assert messages[0] == messages[1]
    assert 'kind="block"' in messages[0]


def test_warning_formatter_never_escalates_repetition(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    format_warning = warning_formatter("test/hook")

    first = format_warning(
        "warning", fix="retry", cause="same-cause", session_id="session-1", removable_cause=True, escalate_on_repeat=True
    )
    first_blocks = consume_warning_blocks()
    record_delivery(first)
    second = format_warning(
        "warning", fix="retry", cause="same-cause", session_id="session-1", removable_cause=True, escalate_on_repeat=True
    )
    second_blocks = consume_warning_blocks()

    assert not first_blocks
    assert not second_blocks
    assert "retry" in first
    assert second == ""


def test_repetition_distinguishes_changes_after_the_display_limit() -> None:
    format_notice = formatter("improvement_status_advisor")
    report = "気付いた改善点: 対象の調査 " * 200
    with notice_cycle("notice-display-limit", "pretooluse", "main"):

        def warning(tail: str) -> str:
            return format_notice(improvement_uninvestigated(lines=[report + tail]), tag="warn", removable_cause=True)

        first = warning("first")
        record_delivery(first)
        second = warning("second")
        record_delivery(second)
        duplicate = warning("second")

    assert first
    assert first == second
    assert "残りは省略" in first
    assert "報告を更新してください" in first
    assert "first" not in first and "second" not in first
    assert duplicate == ""


@pytest.mark.parametrize("fix", ["", " ", "\t"])
def test_warning_formatters_reject_missing_or_empty_fix(fix: str) -> None:
    format_warning = warning_formatter("test/hook")
    format_notice = formatter("test/hook")

    with pytest.raises(ValueError):
        format_warning("警告本文", fix=fix, cause="empty", session_id="session-1", removable_cause=False)
    with pytest.raises(ValueError):
        format_notice("警告本文", tag="warn", fix=fix, removable_cause=False)
    with pytest.raises(ValueError):
        format_notice("警告本文", tag="warn", removable_cause=False)
    with pytest.raises(TypeError):
        format_warning(  # type: ignore[call-arg]
            "警告本文", cause="missing", session_id="session-1", removable_cause=False
        )


def test_repeated_warning_keeps_action_in_the_first_notice_only(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    set_warning_session_id("session-1")
    format_notice = formatter("test/hook")

    def _check_same() -> str:

        return format_notice(
            "警告本文\n対処は本文中の別の表記で書かれている。",
            tag="warn",
            fix="対象を直して再実行する。",
            removable_cause=True,
            escalate_on_repeat=True,
        )

    messages = []
    for _ in range(3):
        message = _check_same()
        messages.append(message)
        record_delivery(message)
    blocks = consume_warning_blocks()

    assert "\n対象を直して再実行する。\n" in messages[0]
    assert messages[1:] == ["", ""]
    assert not blocks


def test_warning_formatter_separates_causes_and_sessions(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    format_warning = warning_formatter("test/hook")

    for _ in range(3):
        record_delivery(
            format_warning("warning", fix="retry", cause="first-cause", session_id="session-1", removable_cause=True)
        )
        consume_warning_blocks()
    other_cause = format_warning("warning", fix="retry", cause="second-cause", session_id="session-1", removable_cause=True)
    other_session = format_warning("warning", fix="retry", cause="first-cause", session_id="session-2", removable_cause=True)
    record_delivery(other_cause)
    record_delivery(other_session)

    assert "この通知は同一セッションで" not in other_cause
    assert "この通知は同一セッションで" not in other_session
    assert len(read_state("session-1")["notice_fingerprints"]) == 2
    assert len(read_state("session-2")["notice_fingerprints"]) == 1


def test_warning_formatter_omits_repeat_note_for_irremovable_cause(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    format_warning = warning_formatter("test/hook")

    messages = []
    removable_messages = []
    for _ in range(3):
        message = format_warning("warning", fix="retry", cause="fixed-cause", session_id="session-1", removable_cause=False)
        messages.append(message)
        record_delivery(message)
    for _ in range(3):
        message = format_warning(
            "warning", fix="retry", cause="other-cause", session_id="session-1", removable_cause=True, escalate_on_repeat=True
        )
        removable_messages.append(message)
        record_delivery(message)

    assert "この通知は同一セッションで" not in messages[0]
    assert messages[1:] == ["", ""]
    assert "この通知は同一セッションで" not in removable_messages[0]
    assert removable_messages[1:] == ["", ""]
    assert not consume_warning_blocks()


def test_removable_warning_does_not_escalate_without_explicit_choice(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    consume_warning_blocks()
    format_warning = warning_formatter("test/hook")

    messages = []
    for _ in range(2):
        message = format_warning("警告本文", fix="retry", cause="same", session_id="session-1", removable_cause=True)
        messages.append(message)
        record_delivery(message)

    assert messages[1] == ""
    assert not consume_warning_blocks()


def test_formatter_rejects_warn_without_removability() -> None:
    format_notice = formatter("test/hook")

    with pytest.raises(ValueError):
        format_notice("warning", tag="warn", fix="retry")


def test_notice_lifecycle_separates_subjects_and_releases_resolved_causes() -> None:
    format_warning = warning_formatter("test/hook")

    def warn(body: str = "対象A") -> str:
        message = format_warning(body, fix="retry", cause="same", session_id="lifecycle", removable_cause=True)
        record_delivery(message)
        return message

    with notice_cycle("lifecycle", "event", "main"):
        assert warn()
        assert not warn()
    with notice_cycle("lifecycle", "event", "main"):
        assert not warn()
        assert warn("対象B")
    with notice_cycle("lifecycle", "event", "child"):
        assert warn()
    with notice_cycle("lifecycle", "event", "main"):
        assert not warn()
        resolve_notice("lifecycle", "test/hook", "same")
    with notice_cycle("lifecycle", "event", "main"):
        assert warn()


def test_identical_warning_text_keeps_distinct_operation_subjects() -> None:
    format_notice = formatter("test/operation")

    def warn(subject: str) -> str:
        message = format_notice("診断が破棄される", tag="warn", fix="診断を保持する", removable_cause=True, subject=subject)
        record_delivery(message)
        return message

    with notice_cycle("operation-subjects", "pretooluse", "main"):
        assert warn("test -e /repo/a 2>/dev/null")
        assert not warn("test -e /repo/a 2>/dev/null")
        assert warn("test -e /repo/b 2>/dev/null")


def test_formatting_is_not_delivery_but_system_message_is(capsys) -> None:
    warning = warning_formatter("pure")
    with notice_cycle("pure", "operation", "main"):
        text = warning("警告", fix="確認せよ", cause="cause", session_id="pure", removable_cause=True)
        assert not read_state("pure").get("notice_fingerprints")
        emit_response({"systemMessage": text})
        assert read_state("pure")["notice_fingerprints"]
        assert not warning("警告", fix="確認せよ", cause="cause", session_id="pure", removable_cause=True)
    assert not capsys.readouterr().err


def test_explicit_resolution_keeps_other_actor_and_cause() -> None:
    format_notice = formatter("pretooluse")

    def _deliver_documents(actor):
        text = format_notice("取得案内", subject=actor)
        record_delivery(text)
        return text

    def unrelated():
        text = format_notice("別の通知")
        record_delivery(text)
        return text

    for actor in ("main", "child"):
        with notice_cycle("resolved-actor", "pretooluse", actor):
            assert _deliver_documents(actor)
            assert unrelated()
    resolve_notice("resolved-actor", "pretooluse", "_deliver_documents", subject="main")
    with notice_cycle("resolved-actor", "pretooluse", "main"):
        assert _deliver_documents("main")
        assert not unrelated()
    with notice_cycle("resolved-actor", "pretooluse", "child"):
        assert not _deliver_documents("child")
        assert not unrelated()


def test_discarded_candidate_can_be_delivered_on_next_invocation(capsys) -> None:
    warning = warning_formatter("discarded-candidate")
    arguments = {"fix": "取得する", "cause": "unread", "session_id": "discarded-candidate", "removable_cause": True}
    begin_delivery()
    first = warning("取得案内", **arguments)
    begin_delivery()
    second = warning("取得案内", **arguments)
    assert first == second
    emit_response({"hookSpecificOutput": {"additionalContext": second}})
    assert not warning("取得案内", **arguments)
    assert not capsys.readouterr().err


def test_counted_warning_shows_repeat_count_until_the_cause_is_resolved() -> None:
    """同じ原因の警告は、配送した2回目以降に回数と未処置を示し、原因の解除で数え直す。  pyfltr: allow-comment"""
    session_id = "notice-repeat-count"
    format_warning = warning_formatter("test/repeat")

    def warn(target: str, *, counted: bool = True) -> str:
        text = format_warning(
            "警告本文",
            fix="対処の操作",
            cause="same-cause",
            session_id=session_id,
            removable_cause=True,
            fingerprint_input=target,
            count_repeats=counted,
        )
        record_delivery(text)
        return text

    first = warn("a")
    second = warn("b")
    third = warn("c")
    assert "回目" not in first
    assert "この原因の警告は2回目" in second and "処置を確認できない" in second
    assert second.index("処置を確認できない") < second.index("対処の操作")
    assert "この原因の警告は3回目" in third
    assert warn("c") == "", "配送済みの同じ警告は再送しない"
    resolve_notice(session_id, "test/repeat", "same-cause")
    assert "回目" not in warn("d")


def test_undelivered_warning_is_not_counted_and_uncounted_sources_keep_the_text() -> None:
    session_id = "notice-repeat-undelivered"
    format_warning = warning_formatter("test/repeat")

    def warn(target: str, *, counted: bool) -> str:
        return format_warning(
            "警告本文",
            fix="対処の操作",
            cause="other-cause",
            session_id=session_id,
            removable_cause=True,
            fingerprint_input=target,
            count_repeats=counted,
        )

    begin_delivery()
    warn("a", counted=True)
    begin_delivery()
    assert "回目" not in warn("b", counted=True), "配送しなかった警告は数えない"
    record_delivery(warn("b", counted=True))
    plain = warn("c", counted=False)
    assert "回目" not in plain


def test_repeat_count_ignores_the_subject_fingerprint_of_the_cause() -> None:
    """原因に付けた対象の指紋が違っても、同じ通知元・原因の反復として数える。  pyfltr: allow-comment"""
    format_notice = formatter("test/subject", count_repeats=True)
    with notice_cycle("notice-repeat-subject", "pretooluse", "main"):

        def _check_same_rule(subject: str) -> str:
            text = format_notice("警告本文", fix="対処の操作", tag="warn", subject=subject, removable_cause=True)
            record_delivery(text)
            return text

        assert "回目" not in _check_same_rule("command one")
        assert "この原因の警告は2回目" in _check_same_rule("command two")


def test_treated_cause_is_not_reported_as_untreated_on_the_next_repeat() -> None:
    session_id = "notice-repeat-reset"
    format_warning = warning_formatter("test/reset")

    def warn(target: str) -> str:
        text = format_warning(
            "警告本文",
            fix="対処の操作",
            cause="reset-cause",
            session_id=session_id,
            removable_cause=True,
            fingerprint_input=target,
            count_repeats=True,
        )
        record_delivery(text)
        return text

    warn("a")
    assert "2回目" in warn("b")
    mark_treated("test/reset", "reset-cause", session_id=session_id)
    assert warn("b") == "", "配送済みの同じ警告は処置の後も再送しない"
    third = warn("c")
    assert "3回目" in third and "処置したが" in third and "処置を確認できない" not in third
    fourth = warn("d")
    assert "4回目" in fourth and "処置を確認できない" in fourth


def test_block_formatter_distinguishes_mistakes_from_other_owners() -> None:
    block = block_formatter("test/owner")
    mistake = block("指定に誤り", fix="指定を直す", check=Check.MISTAKE)
    protected = block("所有者が異なる", fix="作業を止める", check=Check.OWNER)
    assert "うっかり防止" in mistake and "自分で進めて" in mistake
    assert "動かせない制約" in protected and "他の担当" in protected
    assert "自分で進めて" not in protected
