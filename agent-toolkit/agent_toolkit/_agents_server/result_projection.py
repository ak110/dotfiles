from __future__ import annotations

import datetime
import json
import logging
import pathlib
import re
from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict

from agent_toolkit._agents_server import logging_config, turn_state
from agent_toolkit._common import delivery_class, runtime_inserted, session_registry, task_documents
from agent_toolkit._common.diagnostic_redaction import redact_diagnostic_values
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.output_policy import guidance_text, guidance_variant, has_read_review_guidance
from agent_toolkit._common.session_layout import valid_session_id
from agent_toolkit._common.session_state import read_state

# 待機のコマンドも読むため、読み込むだけで配布物を保持する`plugin_root`は使わない。  pyfltr: allow-comment
_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[2]
CONTEXT_HANDOFF_CLASSIFICATION = "context_handoff"
"""委譲先が会話の容量の区切りで、再開情報を残して未完の単位を返した時の続行できない区分。  pyfltr: allow-comment"""
_CONTEXT_HANDOFF_ACTION = (
    "委譲先が会話の容量の区切りで未完の単位を返した（`context_handoff`）。"
    "同じsessionへ`send_message`で続けさせず、前任の終了を確かめてから`start`の`handoff_from`で後任へ"
    "返却の再開情報と残る工程を渡す。完了した単位はそのまま受領する"
)
RESEND_AFTER_WAIT_NEXT_ACTION = "`atk agents wait`で終了を観測してから`send_message`を再送する"


def resend_after_wait(message: str) -> ActionableError:
    """本文を渡す前に、実行中のturnの状態で拒否する例外。未配送の区分を付ける。  pyfltr: allow-comment"""
    return delivery_class.mark(ActionableError(message, next_action=RESEND_AFTER_WAIT_NEXT_ACTION), delivery_class.RESENDABLE)


CLAUDE_CHILD_COMPLETION_DELIVERY_ERROR = "claude_child_completion_delivery"
"""turnが中断中または未終了のため継続要求を受け付けない場合の次の操作。MCP層と各backendが共有する。"""
CLAUDE_REFUSAL_ERROR = "claude_refusal"
"""Claudeが依頼を拒否して終えたturn（`stop_reason`が`refusal`）のエラーの区分。  pyfltr: allow-comment"""
CLAUDE_REFUSAL_NEXT_ACTION = (
    "安全分類器が委譲先のClaudeの応答を止めた。ツールやAPIの失敗ではなく、終わっていなかったツール呼び出しは実行されていない。"
    "`agent_message`と、操作の対象の状態を確かめる。止められた内容は、言い換えても出し直さない。"
    "それを要しない残りだけを、同じセッションへの追送ではなく新しいセッションで進め、止められた部分を報告に書く"
)
CLAUDE_UNCHECKED_ERROR = "auto_mode_unchecked"
"""返却は届いたが、auto modeが確認できず実行されなかった呼び出しがあるturnの注記の区分。  pyfltr: allow-comment"""
CLAUDE_UNCHECKED_NEXT_ACTION = (
    "auto modeが確認できず実行されなかったツール呼び出しがある（ツール名は`error.message`）。"
    "担当が出し直して実行できたかは示されないため、返却の本文と操作の対象の状態を確かめる"
)


# レビューを目的とするsessionのlabelの末尾。`start`のlabelの凡例と、`<役割名>.subagent.md`から生成するlabelがこの末尾を持つ。
REVIEW_LABEL_SUFFIX = "-review"


REVIEW_RESULT_NEXT_ACTION = guidance_variant("review_receipt")
READER_FIT_REVIEW_RESULT_NEXT_ACTION = guidance_variant("reader_fit_receipt")

_REVIEW_STANDARDS_DOCUMENT = "agent-basics:review-standards/SKILL.md"
_REVIEWEE_DOCUMENT = "agent-basics:reviewee-standards/SKILL.md"
_READER_FIT_RECEIPT_DOCUMENT = "agent-toolkit:delegate/roles/reader-fit-review.parent.md#「受領」"
_REVIEW_RECEIPT_DOCUMENTS = frozenset((_REVIEW_STANDARDS_DOCUMENT, _REVIEWEE_DOCUMENT, _READER_FIT_RECEIPT_DOCUMENT))
_LEGACY_REVIEW_RECEIPT = (
    "レビューの指摘を受領した。採否を確定する前に`agent-basics:review-standards`を起動し、"
    "`agent-basics:reviewee-standards/"
    "references/reviewee.md`に従って採否と修正を確定する。"
    "ユーザーの合意を見送りの根拠にする場合は、合意を示すユーザー発話を特定してから根拠にする",
    "読者別探索の指摘を受領した。採否を確定する前に`agent-basics:review-standards`を起動し、"
    "`reader-fit-review.parent.md`「受領」に従って、指摘ごとの採否と根拠を確定する",
)
_REVIEW_ACTION_NAMES = {
    REVIEW_RESULT_NEXT_ACTION: "review_receipt",
    READER_FIT_REVIEW_RESULT_NEXT_ACTION: "reader_fit_receipt",
    _LEGACY_REVIEW_RECEIPT[0]: "review_receipt",
    _LEGACY_REVIEW_RECEIPT[1]: "reader_fit_receipt",
}
FULL_REVIEW_RECEIPT_ACTIONS = frozenset(_REVIEW_ACTION_NAMES)
_LANE_RECEIPT_DOCUMENT = "agent-toolkit:process-wi/SKILL.md"
_LANE_RECEIPT_ACTION = guidance_variant("lane_receipt")


def improvement_result_next_action() -> str:
    return guidance_variant("wait_improvement")


RESULT_GUIDANCE_NAMES = {
    **_REVIEW_ACTION_NAMES,
    _LANE_RECEIPT_ACTION: "lane_receipt",
    improvement_result_next_action(): "wait_improvement",
}


def append_result_next_action(result: dict[str, Any], next_action: str) -> dict[str, Any]:
    result = dict(result)
    existing = result.get("next_action")
    if isinstance(existing, str) and existing:
        if next_action not in existing:
            result["next_action"] = f"{existing}\n{next_action}"
    else:
        result["next_action"] = next_action
    return result


def with_result_next_action(result: dict[str, Any], label: str | None) -> dict[str, Any]:
    if action := child_completion_next_action(result) or refusal_next_action(result):
        return {**result, "next_action": action}
    if is_finalized_wait_statement(result):
        result = _without_review_receipt(result)
    guidance = result_guidance(result, label)
    for action, _documents in guidance:
        result = append_result_next_action(result, action)
    documents = list(dict.fromkeys(document for _action, paths in guidance for document in paths))
    if documents:
        result["read_requirements"] = documents
    return result


def child_completion_next_action(result: Mapping[str, Any]) -> str | None:
    error = result.get("error")
    if (
        isinstance(error, dict)
        and error.get("type") == CLAUDE_CHILD_COMPLETION_DELIVERY_ERROR
        and isinstance(action := error.get("nextAction"), str)
    ):
        return action
    return None


def refusal_next_action(result: Mapping[str, Any]) -> str | None:
    error = result.get("error")
    if result.get("status") == "failed" and isinstance(error, dict) and error.get("type") == CLAUDE_REFUSAL_ERROR:
        return CLAUDE_REFUSAL_NEXT_ACTION
    return None


def result_guidance_presented(result: object) -> set[str]:
    if not isinstance(result, dict) or result.get("status") != "completed" or is_finalized_wait_statement(result):
        return set()
    action = result.get("next_action")
    if not isinstance(action, str):
        return set()
    return {RESULT_GUIDANCE_NAMES[line] for line in action.splitlines() if line in RESULT_GUIDANCE_NAMES}


def keeps_own_procedure(recipient: str | None) -> bool:
    """受け取る側が、使うスキルを宣言した役割の担当かを返す。  pyfltr: allow-comment

    その役割は採否の決め方を自分の手順に持ち、一覧に無いスキルを起動できないため、資料を開かせる案内を渡さない。
    """
    if recipient is None or not valid_session_id(recipient):
        return False
    info = session_registry.resolve_conversation(recipient).resume_info
    launch = info.launch_info if info is not None else None
    return launch is not None and task_documents.declared_role_skills(launch.prompt, _PACKAGE_ROOT) is not None


def concise_review_receipt(result: dict[str, Any], recipient: str | None) -> dict[str, Any]:
    action = result.get("next_action")
    if (
        recipient is None
        or not valid_session_id(recipient)
        or result.get("status") != "completed"
        or is_finalized_wait_statement(result)
        or child_completion_next_action(result)
        or not isinstance(action, str)
    ):
        return result
    actions = action.split("\n")
    if not RESULT_GUIDANCE_NAMES.keys() & set(actions):
        return result
    if keeps_own_procedure(recipient):
        short = [guidance_variant(name, short=True) if (name := RESULT_GUIDANCE_NAMES.get(line)) else line for line in actions]
        kept = {key: value for key, value in result.items() if key != "read_requirements"}
        return {**kept, "next_action": "\n".join(short)}
    state = read_state(recipient)
    requirements = result.get("read_requirements")
    review_documents = (
        tuple(item for item in requirements if isinstance(item, str) and item in _REVIEW_RECEIPT_DOCUMENTS)
        if isinstance(requirements, list)
        else ()
    )
    for index, line in enumerate(actions):
        name = RESULT_GUIDANCE_NAMES.get(line)
        if name is None or (
            line in _REVIEW_ACTION_NAMES
            and (not review_documents or not has_read_review_guidance(state, "main", review_documents))
        ):
            continue
        text, first = guidance_text(state, "main", name)
        if not first:
            actions[index] = text
    return {**result, "next_action": "\n".join(actions)}


def _without_review_receipt(result: dict[str, Any]) -> dict[str, Any]:
    """保存済みの待機表明に付いたレビュー受領案内だけを、回復して出力するときにも除く。"""
    result = dict(result)
    action = result.get("next_action")
    if isinstance(action, str):
        remaining = [line for line in action.split("\n") if line not in FULL_REVIEW_RECEIPT_ACTIONS]
        if remaining:
            result["next_action"] = "\n".join(remaining)
        else:
            result.pop("next_action", None)
    reading = result.get("read_requirements")
    if isinstance(reading, list):
        other = [item for item in reading if not isinstance(item, str) or item not in _REVIEW_RECEIPT_DOCUMENTS]
        if other:
            result["read_requirements"] = other
        else:
            result.pop("read_requirements", None)
    return result


def is_finalized_wait_statement(result: Mapping[str, Any]) -> bool:
    """完了の形で公開された結果が、再開結果ではなく保留していた待機表明か返す。"""
    error = result.get("error")
    return (
        result.get("status") == "completed"
        and isinstance(error, dict)
        and error.get(turn_state.HELD_RESULT_FINALIZED_KEY) is True
    )


def has_unobserved_children(result: Mapping[str, Any]) -> bool:
    error = result.get("error")
    return (
        result.get("status") in ("completed", "failed", "interrupted")
        and not is_finalized_wait_statement(result)
        and isinstance(error, dict)
        and isinstance(children := error.get("unobservedSessions"), list)
        and bool(children)
    )


def visible_result_lines(message: str) -> list[str]:
    """返却本文の行を、コードブロックの中の行だけ空にして返す。  pyfltr: allow-comment"""
    lines: list[str] = []
    fence = ""
    for line in message.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
            lines.append("")
        elif match:
            fence = match[1]
            lines.append("")
        else:
            lines.append(line)
    return lines


RESULT_MARKER = re.compile(
    r"状態[:：][ \t]*`?completed\b"
    r"|(?:判定|続行できない区分|続行できない理由)[:：][ \t]*[^\s<]"
    r"|待機中?[:：][^\n]*[0-9A-Za-z]"
    r"|\A\s*(?:完了[:：]|不?合格\s*$)",
    re.MULTILINE,
)
"""完了・判定・続行不能・待機のどれかを書いた所。行の中の位置は問わず、雛形の`<値>`は数えない。  pyfltr: allow-comment"""


def result_lines(message: str) -> list[str]:
    """結果を読む行を、箇条書きや強調の記号を除いて返す。  pyfltr: allow-comment

    コードブロックの外に結果の行があれば外だけを、なければ囲んだ中も読む。
    囲みの中は引用のこともあるが、返却の全体を囲んで書く担当もいるためである。
    """
    lines = visible_result_lines(message)
    if not RESULT_MARKER.search("\n".join(lines)):
        lines = message.splitlines()
    return [re.sub(r"^[\s>#・-]+", "", line.replace("*", "").replace("`", "")).rstrip() for line in lines]


def reported_classifications(message: str) -> set[str]:
    """続行不能の申告の区分を返す。区分のない理由だけの申告は空文字列で示し、申告がなければ空とする。  pyfltr: allow-comment"""
    lines = result_lines(message)
    found = {match[1] for line in lines if (match := re.match(r"続行できない区分[:：]\s*([A-Za-z_]+)", line))}
    if not found and any(re.match(r"続行できない理由[:：]\s*(?!なし|<)\S", line) for line in lines):
        found.add("")
    return found


def has_context_handoff(message: object) -> bool:
    return isinstance(message, str) and CONTEXT_HANDOFF_CLASSIFICATION in reported_classifications(message)


def result_guidance(result: Mapping[str, Any], label: str | None) -> list[tuple[str, tuple[str, ...]]]:
    """結果に添える受領時の案内を返す。  pyfltr: allow-comment

    結果を返す処理はどれも`with_result_next_action`からこの判定を共有し、新しい状態やホスト別の判定は加えない。
    """
    guidance: list[tuple[str, tuple[str, ...]]] = []
    if is_finalized_wait_statement(result):
        guidance.append((guidance_variant("finalized_wait"), ()))
    elif result.get("status") == "completed" and isinstance(label, str) and label.endswith(REVIEW_LABEL_SUFFIX):
        reader_fit = label.endswith("reader-fit-review")
        guidance.append(
            (
                READER_FIT_REVIEW_RESULT_NEXT_ACTION if reader_fit else REVIEW_RESULT_NEXT_ACTION,
                (
                    _REVIEW_STANDARDS_DOCUMENT,
                    *((_READER_FIT_RECEIPT_DOCUMENT,) if reader_fit else ()),
                ),
            )
        )
    elif result.get("status") == "completed" and isinstance(label, str) and re.fullmatch(r"lane-[0-9]+-exec", label):
        guidance.append((_LANE_RECEIPT_ACTION, (_LANE_RECEIPT_DOCUMENT,)))
    error = result.get("error")
    if result.get("status") == "completed" and isinstance(error, dict) and error.get("type") == CLAUDE_UNCHECKED_ERROR:
        guidance.append((CLAUDE_UNCHECKED_NEXT_ACTION, ()))
    message = result.get("agent_message")
    if result.get("status") == "completed" and has_context_handoff(message):
        guidance.append((_CONTEXT_HANDOFF_ACTION, ()))
    if has_unobserved_children(result):
        guidance.append(
            (
                guidance_variant("unobserved_children"),
                (),
            )
        )
    if isinstance(message, str) and runtime_inserted.reported_improvement_lines(message):
        guidance.append((improvement_result_next_action(), ("agent-toolkit:delegate/SKILL.md#「受領後の扱い」",)))
    return guidance


def progress_excerpt(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    if len(normalized) <= 80:
        return normalized
    return f"…{normalized[-80:]}"


_ACTION_DETAIL_LIMIT = 200
"""statuslineは表示幅で再度切り詰めるが、`show`の応答には停滞の切り分けに足りる長さを残す。  pyfltr: allow-comment"""


def action_detail(payload: Any, exclude: tuple[str, ...] = ()) -> str:
    if not isinstance(payload, Mapping):
        return ""
    parts: list[str] = []
    for key, value in payload.items():
        if key in exclude:
            continue
        rendered = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        parts.append(f"{key}={rendered}")
    normalized = " ".join(" ".join(parts).split())
    if len(normalized) <= _ACTION_DETAIL_LIMIT:
        return normalized
    return f"{normalized[:_ACTION_DETAIL_LIMIT]}…"


def elapsed_seconds(value: str | None) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    if timestamp.utcoffset() is None:
        return None
    return max(0, int((datetime.datetime.now(datetime.UTC) - timestamp).total_seconds()))


API_ERROR_USAGE_LIMIT_KEYS = ("limit_type", "resets_at", "connection_failures", "payg_reason", "payg_check_at")


API_ERROR_PUBLIC_KEYS = ("type", "http_status", "elapsed_seconds", "retry_at", *API_ERROR_USAGE_LIMIT_KEYS)


class ApiError(TypedDict):
    type: object
    http_status: object
    elapsed_seconds: int
    limit_type: NotRequired[object]
    resets_at: NotRequired[object]
    connection_failures: NotRequired[object]
    payg_reason: NotRequired[object]
    payg_check_at: NotRequired[object]
    retry_at: NotRequired[object]


class Activity(TypedDict, total=False):
    seconds_since_activity: int
    api_error: NotRequired[ApiError]


class Interruption(TypedDict):
    heldRepliesNotDelivered: NotRequired[object]
    heldRepliesMessage: NotRequired[object]
    message: str
    interruptionReason: session_registry.InterruptionReason
    diagnostics: logging_config.DiagnosticReference


class InterruptedTurn(TypedDict):
    turn_seq: int
    interruptionReason: session_registry.InterruptionReason
    diagnostics: Mapping[str, object]


class ErrorField(TypedDict):
    error: NotRequired[object]


def activity_projection(
    *,
    updated_at: str | None,
    output_updated_at: str | None,
    started_at: str | None,
    api_error: Mapping[str, Any] | None = None,
) -> Activity:
    """最後の活動からの経過とAPI失敗を公開項目へ射影する。

    停滞の判定入力は活動時刻とする。テキスト出力の時刻を判定入力にすると、
    ツール呼び出しだけを長時間続ける正常なsessionを停滞と判定し、
    委譲元が不要な催促と巻き取りへ進む。
    `show`・`list`・`atk agents wait`・`atk agents list`は本関数を共有する。
    呼び出し手段ごとに判定入力が分かれると、同じsessionへ異なる停滞の印が返る。
    """
    del output_updated_at
    seconds_since_activity = elapsed_seconds(updated_at or started_at)
    if seconds_since_activity is None:
        return {}
    projection: Activity = {"seconds_since_activity": seconds_since_activity}
    if api_error is not None:
        first_at = api_error.get("first_at")
        elapsed = elapsed_seconds(first_at) if isinstance(first_at, str) else None
        if elapsed is not None:
            projection["api_error"] = {
                "type": api_error.get("type"),
                "http_status": api_error.get("http_status"),
                "elapsed_seconds": elapsed,
            }
            # 利用上限の解除待ちでは、種類と解除予定時刻を加えてAPI再試行と区別できるようにする。
            for key in (*API_ERROR_USAGE_LIMIT_KEYS, "retry_at"):
                if api_error.get(key) is not None:
                    projection["api_error"][key] = api_error[key]
    return projection


def nonempty_error(error: Any) -> bool:
    return error is not None and error != "" and error != {}


def public_result(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = {
        key: payload[key]
        for key in (
            "session_id",
            "status",
            "label",
            "agent_message",
            "next_action",
            "read_requirements",
            "recovery",
            "engine",
            "model",
            "effort",
            "model_type",
        )
        if key in payload
    }
    if nonempty_error(payload.get("error")):
        result["error"] = refresh_error_diagnostics(payload["error"])
    if is_finalized_wait_statement(result) or child_completion_next_action(result) or refusal_next_action(result):
        return with_result_next_action(result, result.get("label"))
    return result


def interruption_error(
    reason: session_registry.InterruptionReason,
    *,
    server_instance: str | None,
    turn_seq: int,
    state_root: pathlib.Path | None = None,
) -> Interruption:
    return {
        "message": session_registry.interruption_error(reason)["message"],
        "interruptionReason": reason,
        "diagnostics": logging_config.diagnostics_reference(
            logging_config.InstanceReference(server_instance, turn_seq), state_root=state_root
        ),
    }


def resolution_interruption_error(
    resolution: session_registry.SessionResolution, *, state_root: pathlib.Path | None = None
) -> Interruption | None:
    info = resolution.resume_info
    if resolution.interruption is None or info is None:
        return None
    recorded = next((turn for turn in resolution.interrupted_turns if turn.turn_seq == info.turn_seq), None)
    return interruption_error(
        resolution.interruption,
        server_instance=recorded.server_instance if recorded is not None else resolution.server_instance,
        turn_seq=info.turn_seq,
        state_root=state_root,
    )


def interrupted_turns_projection(
    turns: tuple[session_registry.InterruptedTurn, ...], *, state_root: pathlib.Path | None = None
) -> list[InterruptedTurn]:
    return [
        {
            "turn_seq": turn.turn_seq,
            "interruptionReason": turn.reason,
            "diagnostics": logging_config.diagnostics_reference(
                logging_config.InstanceReference(turn.server_instance, turn.turn_seq), state_root=state_root
            ),
        }
        for turn in turns
    ]


def refresh_error_diagnostics(error: Any) -> Any:
    if not isinstance(error, Mapping) or not isinstance(error.get("diagnostics"), Mapping):
        return error
    return {**error, "diagnostics": logging_config.refresh_diagnostics_reference(error["diagnostics"])}


def terminal_error_field(status: str | None, error: Any) -> ErrorField:
    """CLIの`atk agents show`が状態ファイルから失敗の原因を読めるよう、終了したsessionの`error`を伏せて残す欄。

    pyfltr: allow-comment
    """
    if status not in turn_state.TERMINAL_STATUSES or not nonempty_error(error):
        return {}
    return {"error": refresh_error_diagnostics(redact_diagnostic_values(error))}


def recorded_error_field(status: str | None, recorded: str | None) -> ErrorField:
    """結果の回収と解放の後に残る登録簿の`terminal_error`から、`atk agents show`の`error`を作る。  pyfltr: allow-comment"""
    if recorded is None:
        return {}
    try:
        error = json.loads(recorded)
    except ValueError:
        error = {"message": recorded}
    return terminal_error_field(status, error)


def public_notice(payload: Mapping[str, str], *, include_identity: bool = False) -> dict[str, str]:
    result = {"body": payload["body"]}
    identifier = payload.get("notice_id")
    if include_identity and isinstance(identifier, str) and re.fullmatch(r"[0-9]{8}T[0-9]{12}\.[0-9a-f]{16}", identifier):
        result["notice_id"] = identifier
    return result


_LOG = logging.getLogger("agent-toolkit.agents-server.state")
