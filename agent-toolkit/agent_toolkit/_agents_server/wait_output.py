from __future__ import annotations

import contextlib
import json
import os
import pathlib
import sys
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import (
    handoff_next_action,
    result_projection,
    state,
    unsettled_children,
    wait_journal,
    wait_summary,
)
from agent_toolkit._agents_server.tool_descriptions import HANDOFF_MODEL_INPUTS
from agent_toolkit._atk import managed_temp as _managed_temp
from agent_toolkit._atk import output_file
from agent_toolkit._atk.environment import is_agent_environment, is_antigravity_shell
from agent_toolkit._common import delegated_session, display_time, private_directory

_NOTICE_NEXT_ACTION = "`notices`の通知を読んで対処し、終了を待つ場合は`atk agents wait`を再実行する"
_FAILED_RESULT_NEXT_ACTION = (
    "`agent_message`と`error`で失敗の種類を確かめる。"
    "作業を続けられる失敗なら同じセッションへ`atk agents send-message`で継続し、"
    "継続できなければ作業を巻き取る"
)
_INTERRUPTED_RESULT_NEXT_ACTION = (
    "中断を要求していない場合は同じセッションへ`atk agents send-message`で継続するか、作業を巻き取る"
)


def api_retry_next_action(seconds: int) -> str:
    return (
        f"委譲先のAPI再試行が{seconds}秒続き、出力が止まっている。"
        "`atk agents show`で`api_error`と活動を確かめ、"
        "回復しなければ`atk agents kill`で止めてから`atk agents start --handoff-from`で後任を起動する。"
        + HANDOFF_MODEL_INPUTS
        + "待つ場合は`atk agents wait`を再実行する（同じ再試行は再通知しない）"
    )


def usage_limit_hold(engine: object, limit_type: object, resets_at: object) -> str:
    label = "Codex" if engine == "codex" else "Claude"
    window = limit_type if isinstance(limit_type, str) and limit_type else "種類不明"
    until = (
        f"{display_time.format_display_iso(resets_at)}に解除予定"
        if isinstance(resets_at, str) and resets_at
        else "解除予定は不明"
    )
    return f"{label}の利用上限（{window}、{until}）"


USAGE_LIMIT_WAIT = "同じセッションで解除を待つなら、`atk agents wait`を再実行する"
USAGE_LIMIT_HANDOFF = (
    "解除までの時間、従量課金とほかの枠の残り、引き継ぎで失うコンテキスト、急ぎの度合いから別の候補で続ける方がよければ、"
    "同じ作業を二重に動かさないよう`atk agents kill`で止めてから`atk agents start --handoff-from`で引き継ぐ。"
    + HANDOFF_MODEL_INPUTS
)


def usage_limit_next_action(limit_type: object, resets_at: object) -> str:
    return (
        f"委譲先が{usage_limit_hold('claude', limit_type, resets_at)}で保留に入った。"
        f"{USAGE_LIMIT_WAIT}（同じ保留は再通知しない）。{USAGE_LIMIT_HANDOFF}"
    )


def notice_next_action(label: object, recipient: str | None = None) -> str:
    if (
        not isinstance(label, str)
        or not label.endswith(result_projection.REVIEW_LABEL_SUFFIX)
        or result_projection.keeps_own_procedure(recipient)
    ):
        return _NOTICE_NEXT_ACTION
    receipt = (
        "`agent-toolkit:delegate/roles/reader-fit-review.parent.md`「受領」"
        if label.endswith("reader-fit-review")
        else "`agent-basics:reviewee-standards/SKILL.md`「レビューイーの採否と修正」"
    )
    return (
        f"{_NOTICE_NEXT_ACTION}\n通知が指摘を含む場合は、採否を確定する前に`agent-basics:review-standards`を起動し、"
        f"{receipt}に従って採否と修正を確定する"
    )


class BodyFileWriter:
    def __init__(self, conversation_session_id: str | None = None, *, provisional: contextlib.ExitStack | None = None) -> None:
        self._provisional = provisional
        self._directory: pathlib.Path | None = None
        self._conversation_session_id = conversation_session_id

    def _resolve_directory(self) -> pathlib.Path:
        if self._directory is None:
            session_id = self._conversation_session_id or delegated_session.current_conversation_session_id(os.environ)
            if session_id:
                directory = _managed_temp.resolve_session_temp(session_id) / wait_journal.BODY_DIRECTORY
                directory.mkdir(mode=private_directory.MODE, exist_ok=True)
            else:
                directory = _managed_temp.create_managed_temp(wait_journal.BODY_DIRECTORY)
            self._directory = directory
        return self._directory

    def write(self, session_id: str, text: str) -> pathlib.Path:
        directory = self._resolve_directory()
        for index in range(1, 10_000):
            path = directory / (f"{session_id}.md" if index == 1 else f"{session_id}-{index}.md")
            try:
                with path.open("x", encoding="utf-8", newline="") as stream:
                    if self._provisional is not None:
                        self._provisional.callback(path.unlink, missing_ok=True)
                    stream.write(text)
            except FileExistsError:
                continue
            return path
        raise OSError(f"結果本文のファイル名を確保できない: {directory / session_id}")


def public_wait_response(payload: Mapping[str, Any]) -> dict[str, Any]:
    response = result_projection.public_result(payload)
    for key in ("seconds_since_activity", "agent_message_path", "summary", "usage_limit"):
        if key in payload:
            response[key] = payload[key]
    if isinstance(payload.get("api_error"), Mapping):
        response["api_error"] = {
            key: payload["api_error"][key] for key in result_projection.API_ERROR_PUBLIC_KEYS if key in payload["api_error"]
        }
    if payload.get("notices"):
        response["notices"] = [result_projection.public_notice(notice, include_identity=True) for notice in payload["notices"]]
    return response


def print_rows(rows: list[dict[str, Any]]) -> None:
    public = [
        public_wait_response(row) | ({"agent_message": row["agent_message"]} if "agent_message" in row else {}) for row in rows
    ]
    if not is_agent_environment():
        _write_rows("\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in public) + "\n")
        return
    others = "".join(
        json.dumps(
            {key: value for key, value in row.items() if key not in {"notices", "agent_message"}},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
        for row in public
        if row.get("status") not in state.TERMINAL_STATUSES
    )
    notices_reference, warning = wait_summary.prepare_notices_reference(public, _write_notices)
    if warning is not None:
        print(warning, file=sys.stderr, flush=True)
    summary = wait_summary.render(public, reserved_bytes=len(others.encode("utf-8")), notices_reference=notices_reference)
    _write_rows(summary + others)


def _write_rows(text: str) -> None:
    if is_antigravity_shell() and len(text.encode("utf-8")) > output_file.auto_save_threshold_bytes():
        text = output_file.saved_report_text(BodyFileWriter().write("summary", text))
    sys.stdout.write(text)
    sys.stdout.flush()


def _write_notices(text: str) -> pathlib.Path:
    try:
        return BodyFileWriter().write("notices", text)
    except _managed_temp.ManagedTempError as error:
        raise OSError(str(error)) from error


def with_result_next_action(result: dict[str, Any], state_root: pathlib.Path | None = None) -> dict[str, Any]:
    parent = result.get("session_id")
    if (successor := handoff_next_action.successor_next_action(parent, state_root)) is not None:
        result = result_projection.with_result_next_action(result, result.get("label"))
        result = result_projection.append_result_next_action(result, successor)
        return unsettled_children.with_guidance(result, parent, ())
    children = unsettled_children.of(result, parent, state_root)
    return unsettled_children.with_guidance(_with_own_next_action(result, state_root), parent, children)


def _with_own_next_action(result: dict[str, Any], state_root: pathlib.Path | None) -> dict[str, Any]:
    result = result_projection.with_result_next_action(result, result.get("label"))
    if (
        (status := result.get("status")) == "failed"
        and not result_projection.child_completion_next_action(result)
        and not result_projection.stopped_next_action(result)
    ):
        result = result_projection.append_result_next_action(
            result,
            handoff_next_action.result_next_action(result, state_root=state_root) or _FAILED_RESULT_NEXT_ACTION,
        )
    elif status == "interrupted":
        result = result_projection.append_result_next_action(result, _INTERRUPTED_RESULT_NEXT_ACTION)
    return result
