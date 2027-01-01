from __future__ import annotations

import contextlib
import dataclasses
import datetime
import importlib
import io
import json
import pathlib
import re
import shlex
from collections.abc import Collection, Mapping
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._common import (
    agy_records,
    message_format,
    next_action,
    record_rows,
    session_activity,
    session_ids,
    session_state,
)
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._common.rejection import Check
from agent_toolkit._hooks import notice, runner_followups
lazy from agent_toolkit._atk.managed_temp import auto_sweep

EVENTS = frozenset({"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "PostInvocation", "Stop"})
PENDING_CONTEXTS = "antigravity_pending_contexts"
LAST_USER_STEP = "antigravity_last_user_step"
STOP_CONTINUING = "antigravity_stop_continuing"
NATIVE_SUBAGENTS = "antigravity_subagent_ids"
_BACKGROUND_TASK_ID_RE = re.compile(r"^Tool is running as a background task with task id:\s*(\S+)", re.MULTILINE)


def _native_launch_result(value: object) -> object:
    original = value
    if isinstance(value, str) and "Created the following subagent:" in value:
        tail = value.split("Created the following subagent:", 1)[1].lstrip()
        try:
            value, _ = json.JSONDecoder().raw_decode(tail)
        except ValueError:
            return original
    if isinstance(value, dict) and isinstance(value.get("conversationId"), str):
        return {**value, "status": "async_launched", "agentId": value["conversationId"]}
    return original


def _background_task_result(value: object) -> object:
    if isinstance(value, str) and (match := _BACKGROUND_TASK_ID_RE.search(value)):
        return {"backgroundTaskId": match.group(1), "output": value}
    return value


def _tool_input(name: str, raw_args: object) -> tuple[str, dict[str, Any]]:
    canonical_name, normalized = agy_records.normalize_tool_call(name, raw_args)
    if name == "read_file" and isinstance(normalized.get("EndLine"), int):
        normalized["limit"] = normalized["EndLine"] - normalized.get("offset", 1) + 1
    if name in {"manage_task", "manage_subagents"}:
        action = normalized.get("Action", normalized.get("action"))
        if isinstance(action, str) and action.lower() in {"stop", "cancel", "terminate", "kill"}:
            for key in ("TaskId", "TaskID", "SubagentId"):
                if key in normalized:
                    normalized["task_id"] = normalized[key]
            if "SubagentId" in normalized:
                normalized["agent_id"] = normalized["SubagentId"]
            return "TaskStop", normalized
    return canonical_name, normalized


class NormalizedAgyPayload(TypedDict):
    runtime: Literal["agy"]
    session_id: str
    cwd: str
    transcript_path: str
    hook_event_name: str
    tool_name: str
    tool_input: dict[str, Any]
    tool_response: Any
    model: Any
    effort: Any
    error: NotRequired[Any]
    source: NotRequired[Any]
    prompt: NotRequired[str]
    last_assistant_message: NotRequired[str]
    stop_hook_active: NotRequired[bool]
    background_tasks: NotRequired[Any]


class EphemeralStep(TypedDict):
    ephemeralMessage: str


class UserStep(TypedDict):
    userMessage: str


class InjectStepsResponse(TypedDict, total=False):
    injectSteps: list[EphemeralStep | UserStep]


def normalize_payload(payload: dict[str, Any], event: str) -> NormalizedAgyPayload:
    workspace = payload.get("workspacePaths")
    cwd = next((value for value in workspace if isinstance(value, str)), "") if isinstance(workspace, list) else ""
    call = payload.get("toolCall")
    call = call if isinstance(call, dict) else {}
    name, args = _tool_input(str(call.get("name", "")), call.get("args"))
    result = agy_records.decoded(call.get("result", payload.get("toolResult")))
    if call.get("name") == "invoke_subagent":
        result = _native_launch_result(result)
    if call.get("name") in {"run_command", "schedule"}:
        result = _background_task_result(result)
    if name == "AskUserQuestion":
        result = agy_records.question_result(args.get("questions"), result) or result
    if isinstance(result, dict):
        result = dict(result)
        if "taskId" in result:
            result["backgroundTaskId"] = result["taskId"]
        if "subagentId" in result:
            result["agentId"] = result["subagentId"]
    normalized: NormalizedAgyPayload = {
        "runtime": "agy",
        "session_id": str(payload.get("conversationId", "")) if payload.get("conversationId") is not None else "",
        "cwd": cwd,
        "transcript_path": str(payload.get("transcriptPath", "")) if payload.get("transcriptPath") is not None else "",
        "hook_event_name": event,
        "tool_name": name,
        "tool_input": args,
        "tool_response": result,
        "model": payload.get("modelName", ""),
        "effort": payload.get("effort", ""),
    }
    if payload.get("error"):
        normalized["error"] = payload["error"]
    if event == "SessionStart":
        normalized["source"] = payload.get("source", "startup")
    return normalized


@dataclasses.dataclass(frozen=True)
class _Response:
    code: int
    body: dict[str, Any]
    diagnostic: str

    def contexts(self) -> list[str]:
        specific = self.body.get("hookSpecificOutput")
        context = specific.get("additionalContext") if isinstance(specific, dict) else None
        return [context] if isinstance(context, str) and context else []

    def block_reason(self) -> list[str]:
        reason = self.body.get("reason")
        return [reason] if self.body.get("decision") == "block" and isinstance(reason, str) else []


def _invoke(module_name: str, payload: Mapping[str, Any]) -> _Response:
    module = importlib.import_module(f"agent_toolkit._hooks.{module_name}")
    output, errors = io.StringIO(), io.StringIO()
    with notice.defer_delivery(), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        text = json.dumps(payload, ensure_ascii=False)
        code = module.main(text, host="agy") if module_name == "rules_context" else module.main(text)
    diagnostic = errors.getvalue()
    raw = output.getvalue().strip()
    body = json.loads(raw) if raw else {}
    return _Response(code, body if isinstance(body, dict) else {}, diagnostic)


def _enqueue(session_id: str, contexts: list[str]) -> None:
    if not contexts:
        return

    def append(state: dict) -> dict:
        prior = state.get(PENDING_CONTEXTS)
        pending = list(prior) if isinstance(prior, list) else []
        for text in contexts:
            item = {"text": text, "receipts": notice.delivery_receipts(text)}
            if item not in pending:
                pending.append(item)
        state[PENDING_CONTEXTS] = pending
        return state

    if not session_state.update_state(session_id, append):
        raise OSError("Antigravityの遅延通知を保存できない")


def _pending_texts(pending: object, *, recorded: Collection[str] = ()) -> list[str]:
    contexts: list[str] = []
    for item in pending if isinstance(pending, list) else []:
        if isinstance(item, str):
            contexts.append(item)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            contexts.append(item["text"])
            if item["text"] not in recorded:
                notice.restore_delivery_receipts(item.get("receipts"))
    return contexts


def _consume(session_id: str, *, recorded: Collection[str] = ()) -> list[str]:
    contexts: list[str] = []

    def take(state: dict) -> dict | None:
        pending = state.pop(PENDING_CONTEXTS, None)
        if pending is None:
            return None
        contexts.extend(_pending_texts(pending, recorded=recorded))
        return state

    if session_state.read_state(session_id).get(PENDING_CONTEXTS) is not None and not session_state.update_state(
        session_id, take
    ):
        raise OSError("Antigravityの遅延通知を取り出せない")
    return contexts


def _latest_steps(path: object) -> tuple[dict[str, Any] | None, str]:
    latest_user = None
    last_response = ""
    if not isinstance(path, str) or not path:
        return None, last_response
    record = pathlib.Path(path)
    if record.name == "transcript.jsonl" and (full := record.with_name("transcript_full.jsonl")).is_file():
        record = full
    try:
        with record.open("rb") as stream:
            for step in (row.entry for row in record_rows.rows(stream)):
                kind = str(step.get("type", "")).removeprefix("CORTEX_STEP_TYPE_")
                if kind == "USER_INPUT":
                    latest_user = step
                    last_response = ""
                elif kind == "PLANNER_RESPONSE" and isinstance(step.get("content"), str):
                    last_response = step["content"]
    except OSError as error:
        shown_path = str(record.absolute())
        next_action.report(
            f"Antigravityのセッション記録を読めない: {error}。復旧後のPreInvocationまたはStopでフックが再読する。",
            next_action=recover_from_failure(
                component="トランスクリプトの取得",
                evidence="診断と元のトランスクリプト",
                first_step=(
                    f"`{shown_path}` の所在と読取権限を確認してください。権限拒否でなければ許可済みの代替手段を試してください"
                ),
                retry="読取できる場合だけ処理を再開する。権限境界を守るため権限拒否は迂回しない",
            ),
        )
    return latest_user, last_response


def _user_prompt(step: dict[str, Any]) -> str:
    content = step.get("content")
    if not isinstance(content, str):
        return ""
    return agy_records.user_text(content)


def _claim_user_step(session_id: str, step: dict[str, Any]) -> bool:
    index = step.get("step_index", step.get("stepIndex"))
    if not isinstance(index, (int, str)) or isinstance(index, bool):
        return False
    claimed = False

    def claim(state: dict) -> dict | None:
        nonlocal claimed
        if state.get(LAST_USER_STEP) == index:
            return None
        claimed = True
        state[LAST_USER_STEP] = index
        state[STOP_CONTINUING] = False
        return state

    return session_state.update_state(session_id, claim) and claimed


def _native_subagent_context(payload: dict[str, Any]) -> dict[str, Any] | None:
    call = payload.get("toolCall")
    if not isinstance(call, dict) or call.get("name") != "invoke_subagent":
        return None
    raw = call.get("args")
    raw = agy_records.decoded(raw)
    if not isinstance(raw, dict):
        return None
    key = "Prompt" if "Prompt" in raw else "prompt"
    prompt = agy_records.decoded(raw.get(key))
    if not isinstance(prompt, str):
        return None
    module = importlib.import_module("agent_toolkit._hooks.rules_context")
    content = module.compose_subagent_start()
    rewritten = f"{prompt}\n\n{content}"

    value = json.dumps(rewritten, ensure_ascii=False) if agy_records.decoded(raw[key]) != raw[key] else rewritten
    return {key: value}


def _injections(contexts: list[str], followups: list[str]) -> InjectStepsResponse:
    steps: list[EphemeralStep | UserStep] = [{"ephemeralMessage": text} for text in contexts]
    steps += [{"userMessage": text} for text in followups]
    return {"injectSteps": steps} if steps else {}


def _native_children(payload: dict[str, Any], normalized: NormalizedAgyPayload) -> None:
    call = payload.get("toolCall")
    if not isinstance(call, dict) or payload.get("error"):
        return
    session_id = normalized["session_id"]
    result = normalized["tool_response"]
    launched = result.get("agentId") if isinstance(result, dict) else None
    active: set[str] | None = None
    if call.get("name") == "manage_subagents" and isinstance(result, str):
        match = re.search(r"You have (\d+) active subagent\(s\):\s*", result)
        if match is not None:
            try:
                listed, _ = json.JSONDecoder().raw_decode(result[match.end() :])
            except ValueError:
                listed = None
            if (
                isinstance(listed, list)
                and len(listed) == int(match[1])
                and all(isinstance(item, dict) and isinstance(item.get("conversationId"), str) for item in listed)
            ):
                active = {item["conversationId"] for item in listed}

    def update(state: dict) -> dict:
        children = state.get(NATIVE_SUBAGENTS, [])
        children = set(children) if isinstance(children, list) else set()
        if call.get("name") == "invoke_subagent" and isinstance(launched, str):
            children.add(launched)
        if active is not None:
            children.intersection_update(active)
        state[NATIVE_SUBAGENTS] = sorted(children)
        return state

    session_state.update_state(session_id, update)


def _dispatch(payload: dict[str, Any], event: str) -> Mapping[str, Any]:
    normalized = normalize_payload(payload, event)
    session_id = normalized["session_id"]
    if not isinstance(session_id, str) or not session_ids.valid_session_id(session_id):
        raise ValueError(Check.MISTAKE.explain("conversationIdは英数字・ハイフン・アンダースコアで指定する"))
    session_state.update_state(
        session_id,
        lambda state: {
            **state,
            "agy_cwd": normalized["cwd"],
            "agy_transcript_path": normalized["transcript_path"],
        },
    )
    if event == "SessionStart":
        response = _invoke("rules_context", normalized)
        identity = message_format.auto_message(
            "このセッションの原文が必要な場合は`atk run-script session-review-evidence -- --transcript "
            f"{shlex.quote(str(normalized['transcript_path']))} --user-events`で取得してください。",
            source="antigravity",
            kind="notice",
        )
        _enqueue(session_id, [*response.contexts(), identity])
        auto_sweep.schedule(datetime.datetime.now())
        session_activity.record_activity(normalized)
        return {}
    if event in {"PreInvocation", "PostInvocation"}:
        recorded: list[str] = []
        if event == "PreInvocation":
            step, _ = _latest_steps(normalized["transcript_path"])
            if step is not None and _claim_user_step(session_id, step):
                normalized.update(hook_event_name="UserPromptSubmit", prompt=_user_prompt(step))
                source = step.get("source")
                normalized["source"] = "user" if source in {None, "USER_EXPLICIT"} else str(source)
                # 発話の処理は、届けたものとの差を記録から求めるため、一緒に届ける保留中の通知を先に記録する。
                # 途中で止まっても次の機会に届くように、通知を取り出すのは出力の直前にする。
                # pyfltr: allow-comment(判断の理由)
                recorded = _pending_texts(session_state.read_state(session_id).get(PENDING_CONTEXTS))
                for text in recorded:
                    notice.record_delivery(text, immediate=True)
                _enqueue(session_id, _invoke("user_prompt_submit", normalized).contexts())
                session_activity.record_activity(normalized)
        contexts = _consume(session_id, recorded=recorded)
        return _injections(contexts, runner_followups.take(session_id) if event == "PreInvocation" else [])
    if event == "PreToolUse":
        response = _invoke("pretooluse", normalized)
        session_activity.record_activity(normalized)
        specific = response.body.get("hookSpecificOutput", {})
        specific = specific if isinstance(specific, dict) else {}
        _enqueue(session_id, response.contexts())
        if (
            response.code == 2
            or response.body.get("decision") in {"block", "deny"}
            or specific.get("permissionDecision") == "deny"
        ):
            reason = specific.get("permissionDecisionReason", response.body.get("reason"))
            return {
                "decision": "deny",
                "reason": response.diagnostic.strip()
                or (reason if isinstance(reason, str) and reason.strip() else "")
                or (
                    "内部のpretooluseフックが理由を返さずに操作を拒否した。"
                    "本題は認可の範囲内の別の手段で続け、フックの不具合は、直せる範囲ならその場で直し、"
                    "直せなければ`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」に従ってください。"
                ),
            }
        overwrite = _native_subagent_context(payload)
        # 公開契約でdecisionは必須。省略した空オブジェクトは実ホストで理由のないdenyになる。 pyfltr: allow-comment(外部制約)
        return {"decision": "allow", "overwrite": overwrite} if overwrite else {"decision": "allow"}
    if event == "PostToolUse":
        if payload.get("error"):
            normalized["hook_event_name"] = "PostToolUseFailure"
        response = _invoke("posttooluse", normalized)
        _native_children(payload, normalized)
        _enqueue(session_id, [*response.block_reason(), *response.contexts()])
        session_activity.record_activity(normalized)
        return {}
    if payload.get("terminationReason") in {"USER_CANCELED", "ERROR", "MAX_TOKEN_BUDGET_EXCEEDED"}:
        session_state.update_state(session_id, lambda state: {**state, STOP_CONTINUING: False})
        session_activity.record_activity(normalized)
        return {"decision": "allow"}
    _, assistant = _latest_steps(normalized["transcript_path"])
    normalized["last_assistant_message"] = assistant
    state = session_state.read_state(session_id)
    normalized["stop_hook_active"] = state.get(STOP_CONTINUING) is True
    children = state.get(NATIVE_SUBAGENTS, [])
    if isinstance(children, list) and children:
        if payload.get("fullyIdle") is True:
            session_state.update_state(session_id, lambda current: {**current, NATIVE_SUBAGENTS: []})
        else:
            normalized["background_tasks"] = [{"id": child, "type": "subagent", "status": "running"} for child in children]
    response = _invoke("stop", normalized)
    contexts = [*response.block_reason(), *_consume(session_id), *response.contexts()]
    continuing = bool(contexts)
    session_state.update_state(session_id, lambda state: {**state, STOP_CONTINUING: continuing})
    activity_response = {"decision": "block"} if continuing else {}
    session_activity.record_activity(normalized, output=json.dumps(activity_response))
    return {"decision": "continue", "reason": "\n\n".join(contexts)} if continuing else {"decision": "allow"}


def main(payload_text: str, *, event: str) -> int:
    if event not in EVENTS:
        raise ValueError(Check.MISTAKE.explain(f"未対応のAntigravityイベント: {event}"))
    payload = json.loads(payload_text)
    if not isinstance(payload, dict):
        raise ValueError(Check.MISTAKE.explain("Antigravityのフック入力はJSONオブジェクトで指定する"))
    notice.begin_delivery()
    response = _dispatch(payload, event)
    notice.emit_response(response)
    return 0
