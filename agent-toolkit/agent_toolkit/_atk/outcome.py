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
from agent_toolkit._common.rejection import Check

SUCCESS_PREFIX = "成功: "
FAILURE_PREFIX = "失敗: "
WARNING_PREFIX = _next_action.WARNING_PREFIX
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
        "atk wi reconcile-remote",
        "atk wi start-processing",
        "atk wi hold",
        "atk wi unhold",
        "atk wi return-to-inbox",
        "atk wi adopt",
        "atk wi reject",
        "atk wi rm",
        "atk wi edit",
        "atk wi set-dependencies",
        "atk wi answer",
        "atk wi reply",
        "atk wi commit",
        "atk wi pull",
        "atk wi process-loop tell",
        "atk wi process-loop handoff",
        "atk wi process-loop exec",
        "atk wi process-loop stop",
        "atk wi process-loop judgment",
        "atk wi process-loop periodic-done",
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
        "atk config approval-request",
        "atk review-table add",
        "atk review-table respond",
        "atk review-table recheck",
        "atk review-table validate",
        "atk wi glatasks update",
    }
)
"""状態変更報告型のリーフサブコマンド。成功行を標準出力の1行目へ書く。"""

VALUE_OUTPUT_COMMANDS = frozenset(
    {
        "atk ops",
        "atk config usage",
        "atk config allocation",
        "atk config temporary set",
        "atk config temporary clear",
        "atk config temporary show",
        "atk agents effort",
        "atk agents start",
        "atk agents start-submit",
        "atk agents send-message",
        "atk agents kill",
        "atk agents stop",
        "atk wi wait",
        "atk worktree-stash save",
        "atk worktree-stash drop",
        "atk review-table init",
        "atk review-audit mark",
        "atk agents-exit-session",
        "atk agents exit-session",
        "atk lane create",
        "atk lane report",
        "atk lane delete",
        "atk lane handoff",
        "atk lane integrate",
        "atk lane merge-release",
        "atk lane recover",
        "atk lane suspend",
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
        "atk wi glatasks check",
        "atk wi grep",
        "atk wi process-loop status",
        "atk wi process-loop logs",
        "atk wi process-loop snapshot",
        "atk wi process-loop candidates",
        "atk wi process-loop dotfiles-candidate",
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
        "atk wait-background",
        "atk lane list",
    }
)
"""読み取り専用型のリーフサブコマンド。成功行を書かない。"""

OUT_OF_SCOPE_COMMANDS = frozenset({"atk wi process-loop run", "atk serve", "atk run-script"})
"""結果行の規約の対象外。process-loop、サーバーおよび委譲先scriptが終了状態を表す。"""

NO_MATCH_COMMANDS = frozenset({"atk wi grep"})
"""該当0件で終了コード1を返し、該当0件の行を標準エラーへ書く読み取りのコマンド。"""


_WARNING_LINES = f"標準エラーに`{WARNING_PREFIX}`と`{_next_action.NEXT_ACTION_PREFIX}`の行を書く。"
_FAILURE_LINES = f"標準エラーに`{FAILURE_PREFIX}`と`{_next_action.NEXT_ACTION_PREFIX}`の行を書く。"
_LANE_FAILURE = f"処理の失敗は終了2で、{_FAILURE_LINES}"
_SUSPEND_RESULT = (
    "中断できない登録があれば終了1。標準出力のJSONのretainedに理由を示し、"
    f"標準エラーに`{WARNING_PREFIX}中断できない登録を保持した`と`{_next_action.NEXT_ACTION_PREFIX}`の行を書く。"
    f"{_LANE_FAILURE}"
)
_TRIAL_EXCEPTION = "処理の例外は終了1。標準出力なしで、標準エラーに接頭辞のない本文だけを書く。"

NONZERO_RESULT_HELP = {
    "atk lane delete": (
        "終了1で資源を保持したときは標準出力のJSONのretainedに理由を示し、"
        f"標準エラーに`{WARNING_PREFIX}未回収のレーン資源を保持した`と`{_next_action.NEXT_ACTION_PREFIX}`の行を書く。"
        "--repoなしの--listで登録を読み取れない場合は終了1で、標準出力のJSONのerrorsに示す（標準エラーなし）。"
        f"{_LANE_FAILURE}"
    ),
    "atk lane recover": _SUSPEND_RESULT,
    "atk lane suspend": _SUSPEND_RESULT,
    "atk lane integrate": (
        "統合先の前進（target_advanced）かmerge後の検証待ち（merge_verification_required）では終了1。"
        f"標準出力のJSONに該当するキーを示し、{_WARNING_LINES}{_LANE_FAILURE}"
    ),
    "atk run-skill": (
        "振り返りの起動保留は終了1で、標準出力なし。再開時に振り返りの子が実行中か、起動が回収と重なったときは"
        f"{_WARNING_LINES}通常起動で実行中の子を検出したときは標準エラーなし。"
        "別のbatchかmetaが実行中でロックを取れないときは標準エラーに接頭辞のない本文を書く。"
        f"セッションの異常終了や設定の誤りでは{_FAILURE_LINES}"
    ),
    "atk trial-worktree create": _TRIAL_EXCEPTION,
    "atk trial-worktree finish": (
        "回収できず保持した場合は終了1。標準出力のJSONにpath・removed（false）・保持の理由（reason）を示す。"
        f"標準エラーなし。{_TRIAL_EXCEPTION}"
    ),
}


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


def report_failure(message: str, *, next_action: str, check: Check | None = None) -> None:
    """非0で終了する理由を失敗行へ、次に行う操作を続く行へ標準エラーへ書く。

    受信側が理由だけから次の行動を推測せずに済むよう、次の操作を必須の引数とする。
    """
    if check is not None:
        message = check.explain(message)
    _next_action.report_failure(f"{FAILURE_PREFIX}{message}", next_action=next_action)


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

    警告の出力条件は`agent-basics:writing-standards/SKILL.md`「構成・構造」に従う。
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
