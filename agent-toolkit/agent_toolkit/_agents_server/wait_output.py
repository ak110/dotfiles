from __future__ import annotations

import json
import os
import pathlib
import sys
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import (
    handoff_next_action,
    result_projection,
    session_handoff,
    state,
    wait_body_observation,
    wait_journal,
    wait_summary,
)
from agent_toolkit._agents_server.tool_descriptions import HANDOFF_MODEL_INPUTS
from agent_toolkit._atk import managed_temp as _managed_temp
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._common import delegated_session, private_directory, process_loop_session, session_state

_RECEIPT_ENTRY_LIMIT = 256

_NOTICE_NEXT_ACTION = "`notices`の通知を読んで対処し、終了を待つ場合は`atk agents wait`を再実行する"
_FAILED_RESULT_NEXT_ACTION = (
    "`agent_message`と`error`で失敗の種類を確かめる。作業を続けられる失敗なら同じsessionへ`send_message`で継続し、"
    "継続できなければ作業を巻き取る"
)
_INTERRUPTED_RESULT_NEXT_ACTION = "中断を要求していない場合は同じsessionへ`send_message`で継続するか、作業を巻き取る"


def api_retry_next_action(seconds: int) -> str:
    return (
        f"委譲先のAPI再試行が{seconds}秒続き、出力が止まっている。"
        "`show`で`api_error`と活動を確かめ、回復しなければ`kill`で止めてから`start`の`handoff_from`で後任を起動する。"
        + HANDOFF_MODEL_INPUTS
        + "待つ場合は`atk agents wait`を再実行する（同じ再試行は再通知しない）"
    )


def notice_next_action(label: object) -> str:
    if not isinstance(label, str) or not label.endswith(result_projection.REVIEW_LABEL_SUFFIX):
        return _NOTICE_NEXT_ACTION
    receipt = (
        "`agent-toolkit:delegate/roles/reader-fit-review.parent.md`「受領」"
        if label.endswith("reader-fit-review")
        else "`agent-basics:review-standards/references/reviewee.md`"
    )
    return (
        f"{_NOTICE_NEXT_ACTION}\n通知が指摘を含む場合は、採否を確定する前に`agent-basics:review-standards`を起動し、"
        f"{receipt}に従って採否と修正を確定する"
    )


class BodyFileWriter:
    """終了時の本文を、受け取る会話のmanaged-tempへ1件1ファイルで書く。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self._directory: pathlib.Path | None = None

    def _resolve_directory(self) -> pathlib.Path:
        if self._directory is None:
            session_id = delegated_session.current_conversation_session_id(os.environ)
            if session_id:
                directory = _managed_temp.resolve_session_temp(session_id) / wait_body_observation.BODY_DIRECTORY
                directory.mkdir(mode=private_directory.MODE, exist_ok=True)
            else:
                directory = _managed_temp.create_managed_temp(wait_body_observation.BODY_DIRECTORY)
            self._directory = directory
        return self._directory

    def write(self, session_id: str, text: str) -> pathlib.Path:
        directory = self._resolve_directory()
        for index in range(1, 10_000):
            path = directory / (f"{session_id}.md" if index == 1 else f"{session_id}-{index}.md")
            try:
                with path.open("x", encoding="utf-8", newline="") as stream:
                    stream.write(text)
            except FileExistsError:
                continue
            return path
        raise OSError(f"結果本文のファイル名を確保できない: {directory / session_id}")


def public_wait_response(payload: Mapping[str, Any]) -> dict[str, Any]:
    response = result_projection.public_result(payload)
    for key in ("seconds_since_activity", "agent_message_path"):
        if key in payload:
            response[key] = payload[key]
    if isinstance(payload.get("api_error"), Mapping):
        response["api_error"] = {
            key: payload["api_error"][key] for key in result_projection.API_ERROR_PUBLIC_KEYS if key in payload["api_error"]
        }
    if payload.get("notices"):
        response["notices"] = [result_projection.public_notice(notice, include_identity=True) for notice in payload["notices"]]
    return response


def print_rows(rows: list[dict[str, Any]], *, journal: pathlib.Path | None) -> None:
    """待機の行を前景へ書く。  pyfltr: allow-comment

    エージェント環境では、通知・終了の内訳と上限内の本文の要約を書き、終了以外の行を1行のJSONとして続ける。
    人の端末では本文を含むJSON Linesを書く。
    """
    public = [
        public_wait_response(row) | ({"agent_message": row["agent_message"]} if "agent_message" in row else {}) for row in rows
    ]
    if not is_agent_environment():
        print("\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in public), flush=True)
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
    notices_reference, warning = wait_summary.prepare_notices_reference(public, _write_notices, journal)
    if warning is not None:
        print(warning, file=sys.stderr, flush=True)
    summary = wait_summary.render(public, reserved_bytes=len(others.encode("utf-8")), notices_reference=notices_reference)
    sys.stdout.write(summary + others)
    sys.stdout.flush()


def _write_notices(text: str) -> pathlib.Path:
    try:
        return BodyFileWriter().write("notices", text)
    except _managed_temp.ManagedTempError as error:
        raise OSError(str(error)) from error


def remember_progress_receipts(recipient: str | None, journal: pathlib.Path, rows: list[tuple[dict[str, Any], int]]) -> None:
    """統括が受け取った担当の受領WIを、案内した記録の行への参照とともに会話の状態へ残す。  pyfltr: allow-comment"""
    if recipient is None or recipient != process_loop_session.identified_process_loop_session_id(os.environ):
        return
    receipts: dict[str, dict[str, str]] = {}
    for row, seq in rows:
        if not isinstance(session_id := row.get("session_id"), str):
            continue
        bodies = (
            [row["agent_message"]] if row.get("status") == "completed" and isinstance(row.get("agent_message"), str) else []
        )
        bodies.extend(
            wait_journal.assignment_notice_body(session_id, notice["body"])
            for notice in row.get("notices") or ()
            if isinstance(notice, dict) and isinstance(notice.get("body"), str)
        )
        for body in bodies:
            for name in wait_journal.assignment_wis(body):
                receipts.setdefault(session_id, {})[name] = wait_journal.reference(journal, seq)
    if not receipts:
        return

    def remember(value: dict) -> dict | None:
        tracked = value.get("agents_server_sessions")
        if not isinstance(tracked, dict):
            return None
        changed = False
        for session, names in receipts.items():
            record = tracked.get(session)
            if not isinstance(record, dict) or record.get("owner_agent_id") != "main" or record.get("kill_requested"):
                continue
            previous = record.get("progress_receipt")
            previous = previous if isinstance(previous, dict) else {}
            saved = previous.get("wis")
            saved = saved if isinstance(saved, dict) else {}
            selected = {name: val for name, val in saved.items() if name not in names}
            selected.update(sorted(names.items()))
            next_receipts = {**previous, "wis": dict(list(selected.items())[-_RECEIPT_ENTRY_LIMIT:])}
            if next_receipts != previous:
                record["progress_receipt"] = next_receipts
                changed = True
        return value if changed else None

    session_state.update_state(recipient, remember)


def with_result_next_action(result: dict[str, Any], state_root: pathlib.Path | None = None) -> dict[str, Any]:
    """委譲先が失敗または中断で終了した結果へ、受領した主体の次の操作を加える。  pyfltr: allow-comment

    後任が確定した前任の結果は、本文を保ったまま既存の後任を示し、継続や引き継ぎの案内を出さない。
    """
    result = result_projection.with_result_next_action(result, result.get("label"))
    if (successor := handoff_next_action.successor_next_action(result.get("session_id"), state_root)) is not None:
        return result_projection.append_result_next_action(result, successor)
    if (status := result.get("status")) == "failed" and not result_projection.child_completion_next_action(result):
        result = result_projection.append_result_next_action(
            result,
            session_handoff.result_next_action(result, state_root=state_root) or _FAILED_RESULT_NEXT_ACTION,
        )
    elif status == "interrupted":
        result = result_projection.append_result_next_action(result, _INTERRUPTED_RESULT_NEXT_ACTION)
    return result
