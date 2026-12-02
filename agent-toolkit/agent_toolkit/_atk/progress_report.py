from __future__ import annotations

import argparse
import math
import os
import pathlib
import re
import subprocess
import sys
import time

from agent_toolkit._atk.config_settings import parse_progress_report_argv
from agent_toolkit._common import delegated_session, session_state

_SUCCESS_KEY = "progress_report_success"
_OPERATION = "atk run-script progress-report-send --"


def _settings() -> tuple[int, tuple[str, ...]]:
    from agent_toolkit._atk.config_resolution import resolve_mutable_setting  # pylint: disable=import-outside-toplevel

    minutes = int(resolve_mutable_setting("progress_report_minutes"))
    if minutes <= 0:
        return 0, ()
    return minutes, parse_progress_report_argv(resolve_mutable_setting("progress_report_argv"))


def _run_start(state: dict) -> float | None:
    value = state.get(session_state.PROCESS_WI_STARTED_AT_KEY)
    if (
        state.get(session_state.PROCESS_WI_STATE_KEY)
        and isinstance(value, (float, int))
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return float(value)
    return None


def due_notice(session_id: str, now: float) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id) or delegated_session.is_delegated(os.environ):
        return ""
    state = session_state.read_state(session_id)
    if (started := _run_start(state)) is None:
        return ""
    try:
        minutes, argv = _settings()
    except OSError, ValueError:
        return "進捗報告の端末設定を取得できない。報告間隔と送信操作を`atk config get <キー>`で確認する。"
    if not argv:
        return ""
    saved = state.get(_SUCCESS_KEY)
    sent = saved.get("sent_at") if isinstance(saved, dict) and saved.get("started_at") == started else None
    last = float(sent) if isinstance(sent, (float, int)) and not isinstance(sent, bool) and math.isfinite(sent) else started
    elapsed = now - last
    if elapsed < minutes * 60:
        return ""
    return (
        f"進捗報告の起点から{int(elapsed // 60)}分経過した。完了・残り・遅れへの対処を記したMarkdownを"
        f"作成し、`{_OPERATION} --session-id {session_id} --body-file <本文の絶対パス>`で送る。"
    )


def send_report(session_id: str, body: str) -> int:
    if delegated_session.is_delegated(os.environ):
        raise ValueError("委譲先は進捗報告の送信操作を実行しない")
    active = delegated_session.current_conversation_session_id(os.environ)
    if active and active != session_id:
        raise ValueError("この会話で実行したprocess-wiではない。自分のセッションIDを指定する")
    state = session_state.read_state(session_id)
    if (started := _run_start(state)) is None:
        raise ValueError("進行中のprocess-wiの実行を特定できない")
    minutes, argv = _settings()
    if not minutes or not argv:
        raise ValueError("進捗報告の間隔と送信操作を両方設定する")
    if not body.strip() or "\0" in body:
        raise ValueError("送信する本文に有効な文章を入れる")
    result = subprocess.run([*argv, body], check=False)  # noqa: S603 -- メインが明示実行した端末設定のargv。フックでは起動しない
    if result.returncode != 0:
        return result.returncode
    sent_at = time.time()

    def record(current: dict) -> dict | None:
        if _run_start(current) != started:
            return None
        current[_SUCCESS_KEY] = {"started_at": started, "sent_at": sent_at}
        return current

    if not session_state.update_state(session_id, record):
        raise ValueError("送信操作は終了0だが、この実行へ成功時刻を保存できない。重複送信を避けるため送信先で確認する")
    print("進捗報告を送信し、成功時刻を記録した。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="端末に設定した操作でWI処理の進捗報告を送る。")
    parser.add_argument("--session-id", required=True, help="進行中のWI処理を担うメインのセッションID")
    parser.add_argument("--body-file", required=True, type=pathlib.Path, metavar="PATH", help="送信するUTF-8のMarkdown本文")
    args = parser.parse_args(argv)
    try:
        return send_report(args.session_id, args.body_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"進捗報告: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
