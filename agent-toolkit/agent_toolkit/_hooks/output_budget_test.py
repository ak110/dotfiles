import errno
import json
import pathlib
import re

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._common import message_format
from agent_toolkit._common.session_state import read_state
from agent_toolkit._hooks import agents_server_session_advisor, notice, notice_text, output_budget, user_prompt_submit
from agent_toolkit._hooks.message_format import llm_notice
from agent_toolkit._hooks.notice_render import git_bash_path, powershell_missing_bom
from agent_toolkit._hooks.pretooluse import dispatch, warning_context
from agent_toolkit._testing.hook_input_contract import build_hook_input
from agent_toolkit._testing.hook_output_contract import validate_hook_output
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_SESSION = "hook-budget-test"


@pytest.fixture(name="spill")
def _spill(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, condition: str) -> pathlib.Path:
    directory = tmp_path / ("x" * 2200) if condition == "long-path" else tmp_path
    monkeypatch.setattr(managed_temp, "resolve_session_temp", lambda _sid: directory)
    if condition == "disk-full":

        def fail_write(*_args, **_kwargs):
            raise OSError(errno.ENOSPC, "試験用の容量不足")

        monkeypatch.setattr(output_budget, "atomic_write", fail_write)
        monkeypatch.setattr(warning_context, "atomic_write", fail_write)
    return tmp_path


@pytest.mark.parametrize("condition", ["saved"])
@pytest.mark.parametrize("codex", [False, True], ids=["claude", "codex"])
def test_pretooluse_bounds_commit_warning(codex: bool, spill: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    messages = tuple(f"作業記録 20261130-010101-{index:03d}.md" for index in range(85))
    monkeypatch.setattr(dispatch, "_git_commit_messages", lambda *_args, **_kwargs: messages)
    monkeypatch.setattr(dispatch.commit_hook_environment, "commit_hook_installed", lambda **_kwargs: False)
    monkeypatch.setattr(dispatch.repository_protection, "check", lambda *_args: None)
    payload = build_hook_input(
        "PreToolUse",
        host="codex" if codex else "claude-code",
        tool_name="Bash",
        tool_input={"command": "git commit -m test"},
        session_id=_SESSION,
        **({"turn_id": "turn"} if codex else {}),
    )
    result = _run_hook_in_process("pretooluse", payload)
    assert result.returncode == 0 and not result.stderr
    response = json.loads(result.stdout)
    assert validate_hook_output("PreToolUse", response, host="codex" if codex else "claude-code") == []
    specific = response["hookSpecificOutput"]
    assert specific.get("permissionDecision") != "deny"
    text = notice.output_text(response)
    if codex:
        assert len(text.encode("utf-8")) <= warning_context.CODEX_CONTEXT_BYTES
    (saved,) = spill.glob("*.md")
    assert str(saved) in text
    assert messages[-1].split()[-1] in saved.read_text(encoding="utf-8")


@pytest.mark.parametrize("condition", ["disk-full", "long-path", "saved"])
def test_stop_bounds_completion_warning(condition: str, spill: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pending = "未回収: " + ", ".join(f"agent-{index:032d}" for index in range(85))
    monkeypatch.setattr(
        agents_server_session_advisor,
        "evaluate",
        lambda *_args, **_kwargs: (
            "block",
            notice.block_formatter("agents_server_session_advisor")(
                "未回収の委譲先がある。", fix="回収してから終える。", details=pending
            ),
        ),
    )
    payload = build_hook_input(
        "Stop",
        session_id=_SESSION,
        last_assistant_message="## 作業完了報告\n検証を終えた。",
    )
    result = _run_hook_in_process("stop", payload)
    assert result.returncode == 0 and not result.stderr
    response = json.loads(result.stdout)
    assert validate_hook_output("Stop", response) == []
    assert response["decision"] == "block"
    context = notice.output_text(response)
    if condition == "saved":
        assert pending in _read_reference(context)
    else:
        assert "出力上限を超過" in context and not list(spill.glob("*.md"))


def test_only_final_reference_is_written_and_reused(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(managed_temp, "resolve_session_temp", lambda _sid: tmp_path)
    lengths = (3001, 2200, 2200, 2200)
    with message_format.record_generated() as generated:
        texts = [llm_notice(char * length, "fixture") for char, length in zip("甲乙丙丁", lengths, strict=True)]
    original = "\n\n".join(texts)
    for _ in range(2):
        response = {"hookSpecificOutput": {"additionalContext": original}}
        assert output_budget.bound_response(response, _SESSION, generated)
        bounded = notice.output_text(response)
        assert texts[2] in bounded and texts[3] in bounded
        assert len(bounded) <= output_budget.HOOK_CONTEXT_CHARS
        assert _read_reference(bounded) == f"{texts[0]}\n\n{texts[1]}"
    (saved,) = tmp_path.glob("*.md")
    assert saved.read_text(encoding="utf-8") == f"{texts[0]}\n\n{texts[1]}"


def _read_reference(text: str) -> str:
    match = re.search(r"`([^`]+hook-context-[0-9a-f]+\.md)`", text)
    assert match is not None
    return pathlib.Path(match[1]).read_text(encoding="utf-8")


def test_operational_values_are_not_trimmed_before_the_output_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(managed_temp, "resolve_session_temp", lambda _sid: tmp_path)
    shared = "x" * (output_budget.NOTICE_BODY_CHARS + 1)
    first = f"{shared}/first.ps1"
    second = f"{shared}/second.ps1"
    cases = (
        (powershell_missing_bom(path=first), (first, "書き込んでください。")),
        (git_bash_path(entries=(first, second)), (first, second)),
    )
    for template, expected in cases:
        with message_format.record_generated() as generated:
            text = notice.block_formatter("fixture")(template)
        response = {"hookSpecificOutput": {"additionalContext": text}}
        assert output_budget.bound_response(response, _SESSION, generated)
        full = _read_reference(notice.output_text(response))
        assert all(value in full for value in expected)


@pytest.mark.parametrize("extra_chars", [0, 1])
def test_public_entry_bounds_notification_body(extra_chars: int, monkeypatch: pytest.MonkeyPatch) -> None:
    body = "高" * (output_budget.NOTICE_BODY_CHARS + extra_chars)
    sent: list[str] = []

    def handler(_payload: str) -> int:
        sent.append(llm_notice(body, "fixture"))
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": sent[0]}}))
        return 0

    monkeypatch.setattr(user_prompt_submit, "main", handler)
    result = _run_hook_in_process("user_prompt_submit", {"hook_event_name": "UserPromptSubmit", "session_id": _SESSION})
    assert result.returncode == 0
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    if extra_chars:
        assert notice_text.HOOK_OUTPUT_OVER_LIMIT_BODY in context
        assert _read_reference(context) == sent[0]
        assert context.startswith('<atk-auto source="fixture" kind="notice">')
        assert len(context) < output_budget.NOTICE_BODY_CHARS
    else:
        assert context == sent[0]


def test_total_limit_across_output_fields_preserves_decision_and_full_text() -> None:
    with message_format.record_generated() as generated:
        contexts = [llm_notice(char * 2100, "fixture") for char in "甲乙"]
        reason = notice.block_formatter("fixture")("処理が残る。", fix="続きを実行する。")
        detail = llm_notice("丙" * 2100, "fixture")
    joined = "\n".join(contexts)
    specific = {"hookEventName": "Stop", "additionalContext": joined}
    response = {
        "decision": "block",
        "reason": reason + "\n\n" + detail,
        "hookSpecificOutput": specific,
    }
    assert len(notice.output_text(response)) > output_budget.HOOK_CONTEXT_CHARS
    assert output_budget.bound_response(response, _SESSION, generated)
    assert response["decision"] == "block"
    assert len(notice.output_text(response)) <= output_budget.HOOK_CONTEXT_CHARS
    bounded_reason = response["reason"]
    assert isinstance(bounded_reason, str) and reason in bounded_reason
    assert _read_reference(bounded_reason) == detail
    assert specific["additionalContext"] == joined


def test_oversized_delayed_notifications_use_one_reference() -> None:
    messages = [f"{index}:" + "文" * 2000 for index in range(4)]
    response = {"injectSteps": [{"ephemeralMessage": item} for item in messages]}
    assert output_budget.bound_response(response, _SESSION)
    assert len(response["injectSteps"]) == 1
    text = notice.output_text(response)
    assert len(text) <= output_budget.HOOK_CONTEXT_CHARS
    assert _read_reference(text) == "\n\n".join(messages)


@pytest.mark.parametrize("can_save", [True, False])
def test_reference_counts_as_delivery_only_when_the_full_body_is_available(can_save: bool) -> None:
    notice.begin_delivery()
    with notice.notice_cycle(_SESSION, "fixture", "main"), message_format.record_generated() as generated:
        text = notice.formatter("fixture")("原" * (output_budget.NOTICE_BODY_CHARS + 1), repeat_identity="バージョン")
    response = {"hookSpecificOutput": {"additionalContext": text}}
    assert output_budget.bound_response(response, _SESSION if can_save else "", generated)
    context = notice.output_text(response)
    assert notice_text.HOOK_OUTPUT_OVER_LIMIT_BODY in context
    if not can_save:
        assert "セッションID" in context
    notice.record_delivery(context)
    assert bool(read_state(_SESSION).get("notice_fingerprints")) is can_save


@pytest.mark.parametrize("condition", ["disk-full", "saved"])
def test_user_copy_does_not_confirm_model_delivery(
    condition: str, spill: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(output_budget, "HOOK_CONTEXT_CHARS", 400)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "0")
    body = "原" * (output_budget.NOTICE_BODY_CHARS + 1)

    def handler(_payload: str) -> int:
        text = notice.formatter("fixture")(body)
        notice.emit_response({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}})
        return 0

    monkeypatch.setattr(user_prompt_submit, "main", handler)
    result = _run_hook_in_process("user_prompt_submit", build_hook_input("UserPromptSubmit", session_id=_SESSION))
    assert result.returncode == 0 and not result.stderr
    response = json.loads(result.stdout)
    assert body in response["systemMessage"]
    context = response["hookSpecificOutput"]["additionalContext"]
    if condition == "disk-full":
        assert "保存できなかった" in context and "原" * 10 not in context and not list(spill.glob("*.md"))
    else:
        assert _read_reference(context) == response["systemMessage"]
    assert bool(read_state(_SESSION).get("notice_fingerprints")) is (condition == "saved")


@pytest.mark.parametrize(
    ("subcommand", "payload", "max_chars"),
    [
        (
            "rules_context",
            build_hook_input("SessionStart", session_id=_SESSION, source="startup"),
            2_000,
        ),
        (
            "user_prompt_submit",
            build_hook_input("UserPromptSubmit", session_id=_SESSION, prompt="hello"),
            600,
        ),
        (
            "pretooluse",
            build_hook_input("PreToolUse", session_id=_SESSION, tool_name="Bash", tool_input={"command": "ls"}),
            0,
        ),
        (
            "posttooluse",
            build_hook_input(
                "PostToolUse",
                session_id=_SESSION,
                tool_name="Bash",
                tool_input={"command": "ls"},
                tool_response={"stdout": "a", "stderr": "", "interrupted": False},
            ),
            0,
        ),
        (
            "stop",
            build_hook_input(
                "Stop",
                session_id=_SESSION,
                last_assistant_message="確認しました。",
                stop_hook_active=False,
            ),
            len('{"terminalSequence": "\\u0007"}'),
        ),
    ],
    ids=["session_start", "user_prompt_submit", "pretooluse", "posttooluse", "stop"],
)
def test_normal_hook_invocations_stay_within_output_budget(
    tmp_path: pathlib.Path, subcommand: str, payload: dict[str, object], max_chars: int
) -> None:
    full_payload = {"cwd": str(tmp_path), "transcript_path": str(tmp_path / "none.jsonl"), **payload}
    result = _run_hook_in_process(subcommand, full_payload)
    assert result.returncode == 0
    assert len(result.stdout.strip()) <= max_chars, (
        f"{subcommand}の通常出力が{len(result.stdout.strip())}文字で予算{max_chars}文字を超えた"
    )


@pytest.mark.parametrize("total_over", [False, True], ids=["notice-over", "total-over"])
def test_oversized_notice_keeps_guidance_and_next_action_and_short_notice_stays(total_over: bool) -> None:
    guidance = "進捗点検で完成条件の根拠と残工程を照合してください。"
    listing = "\n".join(f"- /保持候補/{index:03d}（理由）" + "長" * 40 for index in range(80))
    with message_format.record_generated() as generated:
        long_notice = llm_notice(f"{guidance}\n{listing}\n次の操作: 記録を更新して報告する", "progress-self-check")
        short_notice = llm_notice("短い通知の案内。", "rules_context")
        extra = [llm_notice("他" * 2900, "fixture") for _ in range(2)] if total_over else []
    field = "\n\n".join([long_notice, short_notice])
    specific = {"hookEventName": "PostToolUse", "additionalContext": field}
    response: dict = {"hookSpecificOutput": specific}
    if total_over:
        response.update(decision="continue", reason="\n\n".join(extra))
    assert output_budget.bound_response(response, _SESSION, generated)
    bounded = specific["additionalContext"]
    assert guidance in bounded
    assert "次の操作: 記録を更新して報告する" in bounded
    assert short_notice in bounded
    assert "/保持候補/079" not in bounded
    assert listing in _read_reference(bounded)
    assert len(notice.output_text(response)) <= output_budget.HOOK_CONTEXT_CHARS


def test_guidance_after_a_long_value_on_the_first_line_is_kept() -> None:
    identifiers = ", ".join(f"session-{index:04d}" for index in range(400))
    with message_format.record_generated() as generated:
        text = llm_notice(f"待機の再開が必要: {identifiers}。自セッションから `atk agents wait` で回収してください。", "hook")
    specific = {"hookEventName": "PostToolUse", "additionalContext": text}
    assert output_budget.bound_response({"hookSpecificOutput": specific}, _SESSION, generated)
    bounded = specific["additionalContext"]
    assert "待機の再開が必要: session-0000" in bounded
    assert "で回収してください。" in bounded
    assert identifiers in _read_reference(bounded)


@pytest.mark.parametrize("total_over", [False, True], ids=["notice-over", "total-over"])
def test_only_details_are_saved_and_every_notice_keeps_body_and_next_action(
    total_over: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(managed_temp, "resolve_session_temp", lambda _sid: tmp_path)
    body = "要確認: 報告前に次を確かめる。" + "根" * 300
    action = "次の操作: 不足した証拠を追加する。" + "操" * 150
    diagnosis = "診" * (output_budget.NOTICE_BODY_CHARS + 400)
    with message_format.record_generated() as generated:
        separated = notice.formatter("fixture")(body, fix=action, details=diagnosis)
        mixed = llm_notice(f"{body}\n{diagnosis}\n{action}", "fixture")
        shorts = [llm_notice(f"短い通知{index}。" + "短" * 430, "fixture") for index in range(2)]
        extra = llm_notice("固定欄" + "E" * 2990, "fixture") if total_over else ""
    specific = {"hookEventName": "PostToolUse", "additionalContext": "\n\n".join([shorts[0], separated, shorts[1]])}
    response: dict = {"hookSpecificOutput": specific}
    if total_over:
        specific["additionalContext"] = "\n\n".join([shorts[0], mixed, shorts[1]])
        response.update(decision="continue", reason=extra + "F" * 2400)
    assert output_budget.bound_response(response, _SESSION, generated)
    bounded = specific["additionalContext"]
    assert all(short in bounded for short in shorts)
    assert body in bounded and action in bounded and diagnosis not in bounded
    saved = "\n".join(path.read_text(encoding="utf-8") for path in tmp_path.glob("*.md"))
    assert diagnosis in saved and body not in saved and action not in saved
    assert len(notice.output_text(response)) <= output_budget.HOOK_CONTEXT_CHARS
    if total_over:
        assert response["reason"].startswith(extra)


def test_split_notice_counts_as_delivered_when_the_details_are_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(managed_temp, "resolve_session_temp", lambda _sid: tmp_path)
    notice.begin_delivery()
    with notice.notice_cycle(_SESSION, "fixture-split", "main"), message_format.record_generated() as generated:
        text = notice.formatter("fixture")("本文。", fix="次の操作: 確かめる。", details="詳" * 3200)
    response = {"hookSpecificOutput": {"additionalContext": text}}
    assert output_budget.bound_response(response, _SESSION, generated)
    context = notice.output_text(response)
    assert "本文。\n次の操作: 確かめる。" in context
    notice.record_delivery(context)
    fingerprints = read_state(_SESSION).get("notice_fingerprints", {})
    assert any(key.startswith("fixture-split|main|") for key in fingerprints)


@pytest.mark.parametrize("recorded", [True, False], ids=["generated", "parsed"])
def test_codex_context_keeps_body_and_next_action_of_every_notice(
    recorded: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(managed_temp, "resolve_session_temp", lambda _sid: tmp_path)
    body = "要確認: 報告前に次を確かめる。"
    action = "次の操作: 不足した証拠を追加する。"
    with message_format.record_generated() as generated:
        short = llm_notice("作業ツリーを確認する。" + "短" * 100, "fixture", tag="warn")
        long = llm_notice(f"{body}\n{'長' * 3400}\n{action}", "fixture", tag="warn")
    context = warning_context.bounded_codex_context(
        f"{short}\n\n{long}", session_id=_SESSION, generated=generated if recorded else ()
    )
    assert len(context.encode("utf-8")) <= warning_context.CODEX_CONTEXT_BYTES
    assert short in context and body in context and action in context
    (saved,) = tmp_path.glob("codex-pretooluse-notices-*.md")
    content = saved.read_text(encoding="utf-8")
    assert "長" * 3400 in content and body not in content and action not in content
    assert str(saved) in context


@pytest.mark.parametrize("condition", ["saved", "disk-full", "long-path", "no-session"])
def test_codex_context_keeps_bodies_when_details_cannot_be_saved(
    condition: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    directory = tmp_path / ("x" * 2200) if condition == "long-path" else tmp_path
    monkeypatch.setattr(managed_temp, "resolve_session_temp", lambda _sid: directory)
    if condition == "disk-full":

        def fail_write(*_args, **_kwargs):
            raise OSError(errno.ENOSPC, "試験用の容量不足")

        monkeypatch.setattr(warning_context, "atomic_write", fail_write)
    session = f"{_SESSION}-{condition}"
    notice.begin_delivery()
    with notice.notice_cycle(session, "fixture-codex", "main"), message_format.record_generated() as generated:
        long = notice.formatter("fixture")(
            "確認: 実行状況を確認する。",
            tag="warn",
            fix="保存済みの状態を読み戻す。",
            details="診断" * 1300,
        )
        short = llm_notice("別件: 作業ツリーの状態を確認する。", "fixture")
    context = warning_context.bounded_codex_context(
        f"{long}\n\n{short}", session_id="" if condition == "no-session" else session, generated=generated
    )
    assert len(context.encode("utf-8")) <= warning_context.CODEX_CONTEXT_BYTES
    assert "確認: 実行状況を確認する。\n保存済みの状態を読み戻す。" in context
    assert short in context and "診断" * 10 not in context
    notice.record_delivery(context)
    fingerprints = read_state(session).get("notice_fingerprints", {}) if condition != "no-session" else {}
    assert any(key.startswith("fixture-codex|main|fixture|") for key in fingerprints) is (condition == "saved")


@pytest.mark.parametrize(("codex", "length"), [(False, 1065), (False, 1080), (True, 1280), (True, 1320)])
def test_explicit_fix_stays_when_notices_are_merged_over_the_total(
    codex: bool, length: int, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(managed_temp, "resolve_session_temp", lambda _sid: tmp_path)
    body = "この是正の処置前の記録がありません。必要な応急処置は止めません。"
    fix = "原因と再発防止の方針を、既存の作業記録に残してください。処置後に確認する点は、予定を記入してください。"
    with message_format.record_generated() as generated:
        correction = notice.formatter("fixture")(body, fix=fix, tag="warn")
        others = [llm_notice(f"同じ欄の別の通知{index}:" + "X" * length, "fixture") for index in range(1 if codex else 5)]
    merged = "\n\n".join([*others, correction])
    if codex:
        result = warning_context.bounded_codex_context(merged + "\n" + "外" * 850, session_id=_SESSION, generated=generated)
        assert len(result.encode("utf-8")) <= warning_context.CODEX_CONTEXT_BYTES
    else:
        response = {"decision": "continue", "reason": merged + "\n" + "外" * 1550}
        assert output_budget.bound_response(response, _SESSION, generated)
        result = response["reason"]
        assert len(result) <= output_budget.HOOK_CONTEXT_CHARS
    assert f"{body}\n{fix}" in result
