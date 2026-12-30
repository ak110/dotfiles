"""判定はコードブロック、インラインコードおよび引用行を除いた本文の部分文字列の一致だけで行い、範囲語の有無は判定に含め
ない（範囲語は「など」「とか」のような一般的な語で表され、条件に加えても発火がほとんど減らないため）。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import json
import os
import re

from agent_toolkit._hooks.agent_id import resolve_hook_agent_id
from agent_toolkit._hooks.notice import (
    begin_delivery,
    emit_response,
    informational,
    new_notices,
    resolve_notice,
    set_warning_session_id,
)
from agent_toolkit._hooks.notice import formatter as _notice_formatter  # noqa: E402
from agent_toolkit._hooks.posttooluse import content_notices  # noqa: E402
lazy from agent_toolkit._common import (
    automated_prompt,  # noqa: E402
    skill_modes,  # noqa: E402
)
lazy from agent_toolkit._common.delegated_session import (
    is_delegated,  # noqa: E402
)
lazy from agent_toolkit._common.runtime_inserted import is_machine_turn
lazy from agent_toolkit._common.session_state import (  # noqa: E402
    COMPLETION_DIALOGUE_KEY,
    set_process_wi_invoked,
    update_state,
)
lazy from agent_toolkit._common.transcript import scheduled_prompt
lazy from agent_toolkit._hooks import (
    notice_render,
    provisional,
    queued_utterances,
    session_title,
)
lazy from agent_toolkit._hooks import progress_self_check as _progress_self_check
lazy from agent_toolkit._hooks.background_task_outputs import remember_completion_prompt
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload  # noqa: E402
lazy from agent_toolkit._hooks.notice_text import TASK_COMPLETION_RESUMED, UNDERSTAND_UTTERANCE
lazy from agent_toolkit._hooks.response_language_advisor import deferred_language_notice

_SKILL_COMMAND_PATTERN = re.compile(r"\A(?:agent-toolkit:)?([A-Za-z0-9][A-Za-z0-9_-]*)\b")
_HARNESS_MESSAGE_RE = re.compile(r"^\s*(?:\[SYSTEM NOTIFICATION - NOT USER INPUT\]\s*)?<task-notification\b", re.ASCII)
_USER_PROMPT_SOURCE_KEY = "source"
_USER_PROMPT_SOURCE_USER = "user"
_llm_notice = _notice_formatter("user_prompt_submit")


def _is_harness_message(prompt: str) -> bool:
    return _HARNESS_MESSAGE_RE.search(prompt) is not None


def _is_machine_injected(payload: dict, prompt: str) -> bool:
    """ユーザーが発話していないターンかを判定する。

    判定入力は次の5系統とし、いずれかが成立したターンを機械注入とする。

    1. ペイロードの`source`が存在し、値が`user`以外であること
    2. 委譲先として起動されていること
    3. `prompt`がハーネスの挿入する包みで始まること
    4. `prompt`の1行目が機械生成の本文を示す`atk-auto`（旧形式を含む）の開始タグを含むこと
    5. `prompt`が、この会話で予約した文であること

    Claude Code 2.1.274の時点で`source`は配送されないため、残る4系統で判定する。
    監査記録は`docs/development/audit-records-hooks-lifecycle.md`の
    「agent-toolkit/agent_toolkit/_hooks/user_prompt_submit.py：UserPromptSubmitの出所欄：2026年9月17日」にある。
    出所を判定入力に持たないと、機械が投入したターンが通常発話として処理され、
    実ユーザー発話が受け取るべき発話の内容を現物で確かめる手順を示す注記をそのターンが消費する。
    第4の系統は、process-loopが子セッションの最初の入力として渡す本文を対象とする。
    生成側が付ける`atk-auto`の開始タグだけを判定入力とし、本文の文言をコピーした別の判定を持たない。
    pyfltr: allow-comment(判断の理由)
    """
    source = payload.get(_USER_PROMPT_SOURCE_KEY)
    if isinstance(source, str) and source and source != _USER_PROMPT_SOURCE_USER:
        return True
    if is_delegated(os.environ):
        return True
    if automated_prompt.contains(prompt):
        return True
    if _is_harness_message(prompt) or is_machine_turn(prompt):
        return True
    path = payload.get("transcript_path")
    return isinstance(path, str) and bool(path) and not is_codex_payload(payload) and scheduled_prompt(path, prompt)


def _emit_hook_output(*, additional_context: str | None, title: str | None = None) -> None:
    hook_specific_output: dict[str, str] = {"hookEventName": "UserPromptSubmit"}
    if additional_context is not None:
        hook_specific_output["additionalContext"] = additional_context
    if title is not None:
        hook_specific_output["sessionTitle"] = title
    emit_response({"hookSpecificOutput": hook_specific_output})


def _utterance_notice() -> str:
    """発話への初動の案内を、同じコンテキスト（セッションの開始か会話の圧縮の後）で最初の実ユーザー入力にだけ届ける。
    同じ文面を入力ごとに届けると注意を引かなくなり、警告を含む通知全体が軽く扱われた（2026年11月25日の分析）。
    pyfltr: allow-comment(判断の理由)
    """
    return informational(_llm_notice(UNDERSTAND_UTTERANCE))


def _entry_work_notice(session_id: str, full_name: str, arguments: str | None) -> str:
    resolve_notice(session_id, "user_prompt_submit", "_entry_work_notice")
    work = full_name.removeprefix("agent-toolkit:")
    mode, _ = skill_modes.split_mode(full_name, arguments)
    return informational(_llm_notice(notice_render.entry_work(work=work, mode=mode)))


def main(payload_text: str) -> int:
    begin_delivery()
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError, ValueError:
        return 0

    if not isinstance(payload, dict):
        return 0

    session_id = payload.get("session_id", "")
    if not isinstance(session_id, str) or not session_id:
        return 0

    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        return 0

    is_codex = is_codex_payload(payload)
    delegated = is_delegated(os.environ)
    is_normal_prompt = not _is_machine_injected(payload, prompt)
    command_text = prompt.lstrip(" \t")
    first_line = command_text.split("\n", 1)[0].strip()
    prefix = "$" if is_codex else "/"
    match = _SKILL_COMMAND_PATTERN.match(first_line[1:]) if first_line.startswith(prefix) else None
    typed_name = f"agent-toolkit:{match.group(1)}" if match is not None else ""
    arguments = command_text[1 + match.end() :] if match is not None else None
    full_name, arguments = skill_modes.resolve_work(typed_name, arguments) if not delegated else (typed_name, arguments)
    named_by_entry = full_name != typed_name
    named_work = (
        full_name.removeprefix("agent-toolkit:")
        if named_by_entry
        else None
        if delegated
        else skill_modes.entry_work(typed_name)
    )

    set_warning_session_id(session_id)
    initial_notices: list[str] = []
    policy = provisional.changes(session_id, resolve_hook_agent_id(payload), payload, "user_prompt_submit")
    if is_normal_prompt and (language_notice := deferred_language_notice(payload)):
        initial_notices.append(language_notice)

    with contextlib.suppress(OSError, ValueError):
        queued_utterances.start_turn(payload, session_id)

    wait_return = not is_codex_payload(payload) and not payload.get("agent_id") and prompt.startswith("<task-notification>")
    self_check_notice = _progress_self_check.claim_notice(payload, wait_return=wait_return)

    # 公式契約では`prompt`はユーザーの送信本文である。Claude Code 2.1.221で観測した
    # `<task-notification>`通知がユーザー発話として届く場合だけを防御的に除外し、一般的な入力契約とは扱わない。
    # pyfltr: allow-comment(外部制約)
    if _is_harness_message(prompt):
        harness_notices: list[str] = list(initial_notices)
        if not is_codex and not is_antigravity_payload(payload):
            remember_completion_prompt(payload, prompt)
        if not is_codex_payload(payload):
            harness_notices.append(informational(_llm_notice(TASK_COMPLETION_RESUMED, tag="notice")))
        harness_notices = new_notices(session_id, resolve_hook_agent_id(payload), "user_prompt_submit", harness_notices)
        if policy:
            harness_notices.append(policy)
        if self_check_notice is not None:
            harness_notices.append(self_check_notice)
        if harness_notices:
            _emit_hook_output(additional_context="\n".join(harness_notices))
        return 0

    notices: list[str] = list(initial_notices)
    if policy:
        notices.append(policy)
    if is_normal_prompt:
        notices.extend(content_notices(prompt, "user_prompt_submit"))
        notices.append(_utterance_notice())
    if self_check_notice is not None:
        notices.append(self_check_notice)

    if match is not None:
        if is_normal_prompt and not delegated and (named_work or typed_name == "agent-toolkit:atk-mode"):
            update_state(session_id, lambda state: {**state, "wi_source": named_work})
        if named_by_entry:
            session_title.observe_add_awi(session_id, full_name)
            if is_normal_prompt:
                notices.append(_entry_work_notice(session_id, full_name, arguments))
        if not is_codex:
            session_title.observe_skill(session_id, full_name, arguments)

        if is_normal_prompt and (dialogue := skill_modes.ends_with_report(typed_name, full_name)) is not None:
            update_state(session_id, lambda state: {**state, COMPLETION_DIALOGUE_KEY: dialogue})
        if named_work in skill_modes.AUTONOMOUS_WORKS:
            update_state(session_id, set_process_wi_invoked)

    additional_context = "\n".join(notice for notice in notices if notice) or None
    title = None if is_codex else session_title.proposed_title(session_id, payload.get("session_title"))
    if additional_context is not None or title is not None:
        _emit_hook_output(additional_context=additional_context, title=title)

    return 0
