from __future__ import annotations

import contextlib
import contextvars
import enum
import sys
from collections.abc import Callable, Generator

from agent_toolkit._common import message_format
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.rejection import Check

SUCCESS_PREFIX = "成功: "
FAILURE_PREFIX = "失敗: "
WARNING_PREFIX = _next_action.WARNING_PREFIX
NO_MATCH_PREFIX = "該当0件: "
INFO_PREFIX = "情報: "


class ResultKind(enum.Enum):
    STATE_CHANGE = "state-change"

    VALUE_OUTPUT = "value-output"


STATE_CHANGE_COMMANDS = frozenset(
    {
        "atk agents notify",
        "atk agents review-unavailable",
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
        "atk wi check-after-release",
        "atk wi set-dependencies",
        "atk wi answer",
        "atk wi reply",
        "atk wi commit",
        "atk wi pull",
        "atk wi process-loop tell",
        "atk wi process-loop handoff",
        "atk wi process-loop stop",
        "atk wi process-loop glatasks",
        "atk wi process-loop judgment",
        "atk wi process-loop periodic-done",
        "atk review-records checkout",
        "atk review-records commit",
        "atk config set",
        "atk config update",
        "atk config add",
        "atk config remove",
        "atk config repos add",
        "atk config repos set",
        "atk config repos remove",
        "atk config approval-request",
        "atk review-table add",
        "atk review-table respond",
        "atk review-table recheck",
        "atk wi glatasks update",
    }
)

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
        "atk agents transfer-ownership",
        "atk wi wait",
        "atk worktree-stash save",
        "atk worktree-stash drop",
        "atk review-table init",
        "atk review-audit mark",
        "atk agents-exit-session",
        "atk lane create",
        "atk lane delete",
        "atk lane land",
        "atk lane submit",
        "atk lane unqueue",
        "atk trial-worktree create",
        "atk trial-worktree finish",
    }
)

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
        "atk wi process-loop surveys",
        "atk wi process-loop dotfiles-candidate",
        "atk review-records list",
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
        "atk review-table list",
        "atk review-table show",
        "atk review-table validate",
        "atk review-audit list",
        "atk review-audit pending",
        "atk wait-background",
        "atk lane list",
        "atk lane queue",
    }
)

OUT_OF_SCOPE_COMMANDS = frozenset({"atk wi process-loop run", "atk serve", "atk run-script"})

_WARNING_LINES = f"標準エラーに`{WARNING_PREFIX}`と`{_next_action.NEXT_ACTION_PREFIX}`の行を書く。"
_FAILURE_LINES = f"標準エラーに`{FAILURE_PREFIX}`と`{_next_action.NEXT_ACTION_PREFIX}`の行を書く。"
_LANE_FAILURE = f"処理の失敗は終了2で、{_FAILURE_LINES}"
_AGENT_OPERATION_FAILURE = (
    f"操作を断るか失敗した時は終了1で、標準エラーに理由と`{_next_action.NEXT_ACTION_PREFIX}`の行を書く"
    f"（`{FAILURE_PREFIX}`の行は出ない）。"
)
_CONFIG_LIST_FAILURE = f"実効値を決められない項目は表示せずに終了2で、項目ごとに{_WARNING_LINES}ほかの失敗では{_FAILURE_LINES}"
_TRIAL_EXCEPTION = "処理の例外は終了1。標準出力なしで、標準エラーに接頭辞のない本文だけを書く。"

SUCCESS_RESULT_HELP = {
    "atk review-table validate": (
        f"違反がなければ標準出力に`{SUCCESS_PREFIX}`で始まる行を書く（`--for-repair`では何も書かない）。"
    ),
    "atk wi process-loop tell": (
        f"伝言を受け付けた時は標準出力の1行目へ`{SUCCESS_PREFIX}`で始まる行を書く。"
        "受け付けても、private-notesにリモートがないかプッシュできていない時は、終了0のまま"
        f"{_WARNING_LINES}"
        "`--status`は伝言と状態の行を、`--status --wait`は`結果: `で始まる行を標準出力に書く。"
    ),
}

NONZERO_RESULT_HELP = {
    **dict.fromkeys(
        (
            "atk agents start",
            "atk agents start-submit",
            "atk agents start-status",
            "atk agents send-message",
            "atk agents kill",
            "atk agents stop",
            "atk agents transfer-ownership",
        ),
        _AGENT_OPERATION_FAILURE,
    ),
    "atk agents effort": (
        "変更できない時は終了1。段を変えられない時は標準出力のJSONのerrorに理由を示す。"
        f"対象を決められない時などは、{_FAILURE_LINES}"
    ),
    "atk ops": (
        "一部でも読み取れなければ終了1で、標準出力のJSONのうち読めなかった元のstatusが`失敗`になる（標準エラーなし）。"
        f"点検を始められない時は終了1で、{_FAILURE_LINES}"
    ),
    "atk status": (
        "WIの一覧を取得できない時は終了1で、理由を標準出力の報告の未確認の範囲に示す（標準エラーなし）。"
        f"ほかの失敗では{_FAILURE_LINES}"
    ),
    **dict.fromkeys(("atk config", "atk config show", "atk config list"), _CONFIG_LIST_FAILURE),
    "atk wi wait": f"時間切れでは標準エラーに接頭辞のない1行を書く。ほかの非0では{_FAILURE_LINES}",
    "atk lane list": (
        "登録を読み取れない時は終了1で、標準出力のJSONのerrorsに示す（標準エラーなし）。"
        "`--summary`で扱いを判定できない割当がある時も終了1で、その行のdelete_actionが`indeterminate`になる（標準エラーなし）。"
        f"{_LANE_FAILURE}"
    ),
    "atk lane delete": (
        "終了1で資源を保持したときは標準出力のJSONのretainedに理由を示し、"
        f"標準エラーに`{WARNING_PREFIX}未回収のレーン資源を保持した`と`{_next_action.NEXT_ACTION_PREFIX}`の行を書く。"
        "--repoなしの--listで登録を読み取れない場合は終了1で、標準出力のJSONのerrorsに示す（標準エラーなし）。"
        "--list --summaryで扱いを判定できない割当がある場合も終了1で、"
        "その行のdelete_actionが`indeterminate`になる（標準エラーなし）。"
        f"{_LANE_FAILURE}"
    ),
    "atk lane submit": (
        "統合先を取り込んだ後の検証待ち（merge_verification_required）と、統合先が進み続けた時（target_advanced）は終了1。"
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
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def report_success(message: str, kind: ResultKind = ResultKind.STATE_CHANGE) -> None:
    if kind is ResultKind.STATE_CHANGE:
        print(f"{SUCCESS_PREFIX}{message}")


def report_failure(message: str, *, next_action: str, check: Check | None = None) -> None:
    if check is not None:
        message = check.explain(message)
    _next_action.report_unprefixed_failure(f"{FAILURE_PREFIX}{message}", next_action=next_action)


_stderr_warning_record: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "_stderr_warning_record", default=None
)


@contextlib.contextmanager
def recording_stderr_warnings(record: Callable[[str], None]) -> Generator[None]:
    token = _stderr_warning_record.set(record)
    try:
        yield
    finally:
        _stderr_warning_record.reset(token)


def report_warning(message: str, *, next_action: str, to_stderr: bool = True, source: str | None = None) -> None:
    text = _next_action.with_next_action(f"{WARNING_PREFIX}{message}", next_action)
    if to_stderr and (record := _stderr_warning_record.get()) is not None:
        record(text + "\n")
    print(
        message_format.auto_message(text, source=source, kind="warn") if source else text,
        file=sys.stderr if to_stderr else sys.stdout,
    )


def report_info(message: str) -> None:
    print(f"{INFO_PREFIX}{message}")


def report_no_match(message: str) -> None:
    print(f"{NO_MATCH_PREFIX}{message}", file=sys.stderr)
