"""atkの実行結果を表す行の接頭辞と出力先を決める共通処理。

`atk`の出力を受け取る主体が返却値または結果行の先頭の語で成否を確定し、終了コードの再確認と
状態の再取得を要さない状態にするため、成功・失敗・警告・該当0件・情報の5種の接頭辞を本モジュールへ集約する。
成功結果が値や構造化データに含まれる場合は、その出力を結果通知とする。
状態変更報告型は標準出力の1行目へ成功行を書く。
"""

from __future__ import annotations

import contextlib
import contextvars
import enum
import hashlib
import os
import sys
from collections.abc import Callable, Generator

from agent_toolkit._common import delegated_session, message_format, session_state
from agent_toolkit._common import next_action as _next_action

SUCCESS_PREFIX = "成功: "
FAILURE_PREFIX = "失敗: "
WARNING_PREFIX = "警告: "
NO_MATCH_PREFIX = "該当0件: "
INFO_PREFIX = "情報: "
"""成否と終了コードを変えず、受け取った主体が次の工程で判定する材料を示す行の接頭辞。警告と違い、除く対象を示さない。"""


class ResultKind(enum.Enum):
    STATE_CHANGE = "state-change"
    """標準出力が値・構造化データ・本文の表示を担わない状態変更報告型。成功行は標準出力へ書く。"""

    VALUE_OUTPUT = "value-output"
    """標準出力が値・構造化データの表示を担う値出力型。独立した成功行は書かない。"""


STATE_CHANGE_COMMANDS = frozenset(
    {
        "atk agents notify",
        "atk setup-project",
        "atk run-skill",
        "atk weekly",
        "atk wi add",
        "atk wi attach",
        "atk wi detach",
        "atk wi check-alerts",
        "atk wi start-processing",
        "atk wi hold",
        "atk wi unhold",
        "atk wi return-to-inbox",
        "atk wi adopt",
        "atk wi reject",
        "atk wi rm",
        "atk wi edit",
        "atk wi effect-check",
        "atk wi set-dependencies",
        "atk wi set-priority",
        "atk wi record-observation",
        "atk wi answer",
        "atk wi commit",
        "atk wi pull",
        "atk wi process-loop abort",
        "atk wi process-loop abort-cancel",
        "atk wi process-loop instruct",
        "atk wi process-loop instruct-cancel",
        "atk wi process-loop resume",
        "atk wi process-loop resume-cancel",
        "atk wi process-loop rotate",
        "atk wi-processing-lists checkout",
        "atk wi-processing-lists commit",
        "atk config set",
        "atk config update",
        "atk config add",
        "atk config remove",
        "atk config repos add",
        "atk config repos set",
        "atk config repos remove",
        "atk config engine-order",
        "atk review-table add",
        "atk review-table respond",
        "atk review-table recheck",
        "atk review-table validate",
    }
)
"""状態変更報告型のリーフサブコマンド。成功行を標準出力の1行目へ書く。"""

VALUE_OUTPUT_COMMANDS = frozenset(
    {
        "atk config usage",
        "atk config temporary set",
        "atk config temporary clear",
        "atk config temporary show",
        "atk agents effort",
        "atk agents start",
        "atk agents start-submit",
        "atk agents send-message",
        "atk agents kill",
        "atk agents stop",
        "atk wi submit",
        "atk wi wait",
        "atk wi process-loop wait",
        "atk wi process-loop decision-submit",
        "atk worktree-stash save",
        "atk worktree-stash drop",
        "atk review-table init",
        "atk review-audit mark",
        "atk agents-exit-session",
        "atk lane create",
        "atk lane report",
        "atk lane delete",
        "atk lane integrate",
        "atk lane merge-release",
        "atk lane verify-project",
        "atk lane recover",
        "atk trial-worktree create",
        "atk trial-worktree finish",
    }
)
"""値出力型のリーフサブコマンド。標準出力の値と構造化データを結果通知とする。"""

READ_ONLY_COMMANDS = frozenset(
    {
        "atk info",
        "atk status",
        "atk wi list",
        "atk wi show",
        "atk wi attachments",
        "atk wi verify-merge",
        "atk wi grep",
        "atk wi process-loop status",
        "atk wi-processing-lists list",
        "atk config",
        "atk config show",
        "atk config snapshot",
        "atk config list",
        "atk config repos list",
        "atk config get",
        "atk agents wait",
        "atk agents list",
        "atk agents logs",
        "atk agents show",
        "atk agents start-status",
        "atk review-table show",
        "atk review-audit list",
        "atk review-audit pending",
    }
)
"""読み取り専用型のリーフサブコマンド。成功行を書かない。"""

OUT_OF_SCOPE_COMMANDS = frozenset({"atk wi process-loop", "atk wi process-loop run", "atk serve", "atk run-script"})
"""結果行の規約の対象外。process-loop、サーバーおよび委譲先scriptが終了状態を表す。"""

NO_MATCH_COMMANDS = frozenset({"atk wi grep"})
"""該当0件で終了コード1を返し、該当0件の行を標準エラーへ書く読み取りのコマンド。"""


def force_utf8_stdio() -> None:
    """結果行を書く前に標準出力と標準エラーをUTF-8へ切り替える。

    接頭辞と本文が日本語のため、Windowsのcp932・cp1252環境では符号化を指定せずに送出すると失敗する。
    結果行を出力する処理はこの関数を呼んでから`report_*`を使う。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def report_success(message: str, kind: ResultKind = ResultKind.STATE_CHANGE) -> None:
    if kind is ResultKind.STATE_CHANGE:
        print(f"{SUCCESS_PREFIX}{message}")


def report_failure(message: str, *, next_action: str) -> None:
    """非0で終了する理由を失敗行へ、次に行う操作を続く行へ標準エラーへ書く。

    受信側が理由だけから次の行動を推測せずに済むよう、次の操作を必須の引数とする。
    """
    print(_next_action.with_next_action(f"{FAILURE_PREFIX}{message}", next_action), file=sys.stderr)
    record = _stderr_failure_record.get()
    if record is not None:
        record(message, next_action)


_stderr_failure_record: contextvars.ContextVar[Callable[[str, str], None] | None] = contextvars.ContextVar(
    "_stderr_failure_record", default=None
)


@contextlib.contextmanager
def recording_stderr_failures(record: Callable[[str, str], None]) -> Generator[None]:
    token = _stderr_failure_record.set(record)
    try:
        yield
    finally:
        _stderr_failure_record.reset(token)


_stderr_warning_record: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "_stderr_warning_record", default=None
)


@contextlib.contextmanager
def recording_stderr_warnings(record: Callable[[str], None]) -> Generator[None]:
    """現在の操作が標準エラーへ出す警告を、画面表示と別に記録する。  pyfltr: allow-comment"""
    token = _stderr_warning_record.set(record)
    try:
        yield
    finally:
        _stderr_warning_record.reset(token)


def report_warning(message: str, *, next_action: str, to_stderr: bool = True, source: str | None = None) -> None:
    """警告行と次に行う操作の行を書く。出力先はその警告を発生させた処理の現在の出力先を呼び出し側が指定する。

    警告の出力条件は`agent-basics:writing-standards/references/writing.md`「構成・構造」に従う。
    """
    text = _next_action.with_next_action(f"{WARNING_PREFIX}{message}", next_action)
    if to_stderr and (record := _stderr_warning_record.get()) is not None:
        record(text + "\n")
    print(
        message_format.auto_message(text, source=source, kind="warn") if source else text,
        file=sys.stderr if to_stderr else sys.stdout,
    )


def report_info(message: str) -> None:
    """情報行を標準出力へ書く。成否、終了コード、警告の有無は変えない。"""
    print(f"{INFO_PREFIX}{message}")


def claim_persistent_warning(message: str, *, session_id: str | None = None) -> bool:
    session_id = session_id or next(
        (
            os.environ[key]
            for key in (delegated_session.OWNER_SESSION_ENV, *delegated_session.CURRENT_CONVERSATION_ENVS)
            if os.environ.get(key)
        ),
        None,
    )
    if not session_id:
        return True
    fingerprint = hashlib.sha256(message.encode()).hexdigest()
    claimed = True

    def claim(current: dict) -> dict | None:
        nonlocal claimed
        fingerprints = current.setdefault("persistent_warning_fingerprints", [])
        if fingerprint in fingerprints:
            claimed = False
            return None
        fingerprints.append(fingerprint)
        claimed = True
        return current

    session_state.update_state(session_id, claim)
    return claimed


def report_persistent_warning(message: str, *, next_action: str) -> None:
    if not delegated_session.is_delegated(os.environ) and claim_persistent_warning(message):
        report_warning(message, next_action=next_action)


def report_no_match(message: str) -> None:
    print(f"{NO_MATCH_PREFIX}{message}", file=sys.stderr)
