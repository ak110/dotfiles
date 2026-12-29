import sys

if __name__ == "__main__":
    sys.set_lazy_imports("all")

import contextlib
import importlib
import io
import json
import os
import pathlib
import time
import types
from typing import TYPE_CHECKING
lazy import datetime
lazy import logging

from agent_toolkit._common import inherited_venv
from agent_toolkit._common.next_action import recover_from_failure
lazy from agent_toolkit._common import delegated_session as _delegated_session
lazy from agent_toolkit._common import message_format as _common_message_format
lazy from agent_toolkit._common import session_launchers as _session_launchers
lazy from agent_toolkit._hooks import agent_id as _agent_id
lazy from agent_toolkit._hooks import notice as _notice
lazy from agent_toolkit._hooks import output_budget, timing
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._hooks.pretooluse.warning_context import CODEX_BLOCK_BYTES, CODEX_CONTEXT_BYTES, bounded_codex_context

if TYPE_CHECKING:
    from collections.abc import Sequence

_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "pretooluse",
        "posttooluse",
        "precompact",
        "stop",
        "subagent_stop_advisor",
        "session_end_cleanup",
        "stopfailure_notifier",
        "permissionrequest",
        "rules_context",
        "rules_context_codex",
        "user_prompt_submit",
        "session_activity",
        "antigravity",
    }
)


def _configure_standard_output() -> None:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _dump_payload(subcommand: str, payload_bytes: bytes) -> None:
    dump_directory = os.environ.get("AGENT_TOOLKIT_HOOK_PAYLOAD_DUMP", "")
    if not dump_directory:
        return
    timestamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S%f")
    dump_path = pathlib.Path(dump_directory) / f"{subcommand}-{timestamp}-{os.getpid()}.json"
    with contextlib.suppress(OSError):
        dump_path.write_bytes(payload_bytes)


def _record_activity(payload: object, *, output: str = "", returncode: int = 0) -> None:
    if not isinstance(payload, dict) or not payload.get("hook_event_name") or not payload.get("session_id"):
        return
    with contextlib.suppress(Exception):
        activity = importlib.import_module("agent_toolkit._common.session_activity")
        activity.record_activity(payload, output=output, returncode=returncode)
        if payload.get("hook_event_name") == "UserPromptSubmit":
            review = importlib.import_module("agent_toolkit._atk.run_skill_batch_hook")
            review.hook_request(payload, host="codex" if os.environ.get("CODEX_THREAD_ID") else "claude")


def main(argv: list[str]) -> int:
    started = time.monotonic()
    inherited_venv.strip_inherited_venv(os.environ)
    _configure_standard_output()
    _notice.begin_delivery()
    _notice.set_warning_session_id("")
    if not argv or argv[0] not in _SUBCOMMANDS:
        return 0
    payload_bytes = sys.stdin.buffer.read()
    _dump_payload(argv[0], payload_bytes)
    try:
        payload_text = payload_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return 0
    payload: object = None
    input_warning = ""
    with contextlib.suppress(Exception):
        payload = json.loads(payload_text)
    if isinstance(payload, dict):
        raw_session_id = payload.get("session_id")

        if raw_session_id not in (None, "") and _session_launchers.valid_launcher(raw_session_id) is None:
            input_warning = (
                f"フック入力のセッションIDが不正なため、セッションIDの無い入力として扱う: {repr(raw_session_id)[:80]}"
            )
            payload["session_id"] = ""
            payload_text = json.dumps(payload, ensure_ascii=False)
    if isinstance(payload, dict) and isinstance(payload.get("session_id"), str):
        session_id = payload["session_id"]
        _notice.set_warning_session_id(session_id)
        transcript_path = payload.get("transcript_path")
        if isinstance(transcript_path, str):
            session_state = importlib.import_module("agent_toolkit._common.session_state")
            session_state.inherit_state_from_transcript(session_id, transcript_path)
    warning_event = _warning_event(argv[0], payload)

    if argv[0] != "session_activity":
        _record_activity(payload, returncode=2 if argv[0] in {"stop", "subagent_stop_advisor"} else 0)
    if argv[0] == "antigravity" and len(argv) == 2 and isinstance(payload, dict):
        payload["hook_event_name"] = argv[1]
    try:
        module = importlib.import_module(f"agent_toolkit._hooks.{argv[0]}")
    except Exception as exc:  # noqa: BLE001 -- 読込障害でも操作を継続する
        timing.record(payload, argv[0], started, "import-error")
        _failure_response(argv, exc, payload=payload, warning_event=warning_event)
        return 0
    cycle: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
    if isinstance(payload, dict) and payload.get("session_id") and argv[0] != "pretooluse":
        cycle = _notice.notice_cycle(str(payload.get("session_id", "")), argv[0], _agent_id.resolve_hook_agent_id(payload))
    try:
        with cycle:
            extra = {"input_warning": input_warning} if input_warning else {}
            result = _invoke_module(module, payload_text, payload, argv, warning_event=warning_event, **extra)
        timing.record(payload, argv[0], started, "returned-zero" if result == 0 else "nonzero")
        return result
    except Exception as exc:  # noqa: BLE001 -- フック障害でも操作を継続する
        timing.record(payload, argv[0], started, "error")
        _failure_response(argv, exc, payload=payload, warning_event=warning_event)
        return 0


_WARNING_EVENTS = {"pretooluse": "PreToolUse", "posttooluse": "PostToolUse", "user_prompt_submit": "UserPromptSubmit"}
_CONTEXT_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure", "UserPromptSubmit"})


def _warning_event(subcommand: str, payload: object) -> str | None:
    if subcommand not in _WARNING_EVENTS:
        return None
    event = payload.get("hook_event_name") if isinstance(payload, dict) else None
    event = event if isinstance(event, str) and event else _WARNING_EVENTS[subcommand]
    return event if event in _CONTEXT_EVENTS else None


def _append_warning(result: dict, event: str | None, warning: str) -> None:
    if event is None:
        return
    specific = result.setdefault("hookSpecificOutput", {})
    specific["hookEventName"] = event
    specific["additionalContext"] = "\n\n".join(filter(None, (specific.get("additionalContext"), warning)))


def _failure_response(
    argv: list[str],
    error: Exception,
    response: dict | None = None,
    *,
    payload: object,
    warning_event: str | None,
) -> dict:
    subcommand = argv[0]
    agy_event = argv[1] if subcommand == "antigravity" and len(argv) == 2 else None
    result = response if response is not None else {}
    if warning_event is not None or agy_event in {"PreToolUse", "Stop", "PreInvocation", "PostInvocation"}:
        operation = f"{subcommand} {agy_event}" if agy_event else subcommand
        warning = _notice_formatter("hook")(
            f"agent-toolkitの自動処理{operation}で想定外のエラーが起きた: {type(error).__name__}: {error}。"
            "この診断は元の操作の成否を示さない。",
            tag="warn",
            fix=(
                "元の操作は、成否を確かめて続けてください。自動処理の不具合は、直せる範囲ならその場で直し、"
                "直せなければ`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」に従ってください。"
            ),
        )
        if agy_event in {"PreToolUse", "Stop"}:
            result = {"decision": "allow", "reason": warning}
        elif agy_event:
            result.setdefault("injectSteps", []).append({"ephemeralMessage": warning})
        else:
            _append_warning(result, warning_event, warning)
    if response is None and result:
        _bound_pretooluse_context(result, payload, subcommand, ())
        output_budget.bound_response(result, _budget_session(payload))
        _notice.emit_response(result)
    return result


def _budget_session(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    return _session_launchers.valid_launcher(payload.get("session_id") or payload.get("conversationId")) or ""


def _bound_pretooluse_context(
    response: dict,
    payload: object,
    subcommand: str,
    generated: Sequence[_common_message_format.GeneratedMessage],
) -> bool:
    if subcommand != "pretooluse" or not isinstance(payload, dict) or not is_codex_payload(payload):
        return False
    specific = response.get("hookSpecificOutput")
    if not isinstance(specific, dict):
        return False
    context = specific.get("additionalContext", "")
    reason = specific.get("permissionDecisionReason", "")
    context = context if isinstance(context, str) else ""
    reason = reason if isinstance(reason, str) else ""
    separator = 2 if context and reason else 0
    if len(context.encode("utf-8")) + len(reason.encode("utf-8")) + separator <= CODEX_CONTEXT_BYTES:
        return False
    denied = specific.get("permissionDecision") == "deny"
    short_reason, detail = output_budget.split_block(reason, generated, limit=CODEX_BLOCK_BYTES, utf8=True)
    full = "\n\n".join(part for part in (detail, context) if part)
    specific["additionalContext"] = bounded_codex_context(
        full,
        session_id=_budget_session(payload),
        reserved_bytes=len(short_reason.encode("utf-8")) + (2 if short_reason else 0),
        agent_id=_agent_id.resolve_hook_agent_id(payload),
        operation_denied=denied,
        generated=generated,
    )
    if reason:
        specific["permissionDecisionReason"] = short_reason
    if not specific.get("additionalContext"):
        specific.pop("additionalContext", None)
        if set(specific) <= {"hookEventName"}:
            response.pop("hookSpecificOutput")
    return True


_USER_COPY_SUBCOMMANDS: frozenset[str] = frozenset({"pretooluse", "posttooluse", "user_prompt_submit"})


def _add_user_copy(
    response: dict, payload: object, subcommand: str, generated: list[_common_message_format.GeneratedMessage]
) -> bool:
    """PreToolUseの警告とUserPromptSubmitの通知は画面に出ず、拒否の理由も先頭の1行しか出ないため、ユーザーはエージェント
    が何を指摘されたかを読めない。 pyfltr: allow-comment(外部制約)
    """
    if subcommand not in _USER_COPY_SUBCOMMANDS or not isinstance(payload, dict):
        return False
    if is_codex_payload(payload) or is_antigravity_payload(payload) or payload.get("agent_id"):
        return False
    if _delegated_session.is_delegated(os.environ):
        return False
    copy = _notice.user_copy(response, generated)
    if not copy:
        return False
    existing = response.get("systemMessage")
    response["systemMessage"] = "\n\n".join(filter(None, (existing if isinstance(existing, str) else "", copy)))
    return True


def _invoke_module(
    module: types.ModuleType,
    payload_text: str,
    payload: object,
    argv: list[str],
    *,
    warning_event: str | None,
    input_warning: str = "",
) -> int:
    started = time.monotonic()
    output = io.StringIO()
    error = None
    result = 0
    _notice.reset_informational()

    with _common_message_format.record_generated() as generated, _notice.defer_delivery(), contextlib.redirect_stdout(output):
        try:
            if argv[0] == "antigravity":
                if len(argv) != 2:
                    raise ValueError("antigravityにはイベント名を1個渡す")
                result = module.main(payload_text, event=argv[1])
            else:
                result = module.main(payload_text)
        except Exception as exc:  # noqa: BLE001 -- 部分出力の後も単一JSONを保つ
            error = exc
    raw = output.getvalue()
    response = None
    with contextlib.suppress(ValueError):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            response = parsed
    if error is not None:
        with _common_message_format.record_generated() as failure_notices:
            response = _failure_response(argv, error, response or {}, payload=payload, warning_event=warning_event)
        generated.extend(failure_notices)
        raw = json.dumps(response, ensure_ascii=False) if response else ""
    if input_warning and warning_event is not None:
        with _common_message_format.record_generated() as input_notices:
            warning = _notice_formatter("hook")(
                input_warning,
                tag="warn",
                fix=recover_from_failure(
                    component="ホストが渡すセッションID",
                    evidence="フック入力の診断",
                    first_step="この入力はセッションIDなしとして処理済みなので、ホストが渡す識別情報を確認する",
                    retry="元の操作を再発行せず、修復は次のフック入力で確かめる",
                ),
            )
        generated.extend(input_notices)
        response = response if response is not None else {}
        _append_warning(response, warning_event, warning)
        raw = json.dumps(response, ensure_ascii=False)
    original_system_message = response.get("systemMessage") if response is not None else None
    changed = False
    if response is not None:
        with contextlib.suppress(Exception):
            changed = _add_user_copy(response, payload, argv[0], generated)
        codex_bounded = _bound_pretooluse_context(response, payload, argv[0], generated)
        bounded = output_budget.bound_response(response, _budget_session(payload), generated)
        if changed or bounded or codex_bounded:
            raw = (json.dumps(response, ensure_ascii=False) + ("\n" if raw.endswith("\n") else "")) if response else ""
    if raw:
        try:
            sys.stdout.write(raw)
            sys.stdout.flush()
        except OSError as exc:
            if response is not None:
                _notice.release_delivery_reservations(response)
            logging.getLogger(__name__).error("フックの応答を標準出力へ書き出せません: %s", exc)
            return 1
        if response is not None:
            with contextlib.suppress(Exception):
                _notice.record_delivery(_notice.output_text(response))
                if isinstance(original_system_message, str):
                    _notice.record_delivery(original_system_message)
    if argv[0] in {"stop", "subagent_stop_advisor"}:
        _record_activity(payload, output=raw, returncode=result)
    timing.record(
        payload, argv[0], started, "error" if error is not None else "ok" if result == 0 else "nonzero", stage="handler"
    )
    return result


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
