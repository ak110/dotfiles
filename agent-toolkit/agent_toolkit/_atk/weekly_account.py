from __future__ import annotations

import datetime
import pathlib
import subprocess
import time

from agent_toolkit._atk import outcome, place
from agent_toolkit._atk.wi import add, layout, notices
from agent_toolkit._atk.wi.constants import NOTICE_ACTION, QUESTION_TYPE_REPORT, WI_TYPE_UWI
from agent_toolkit._atk.wi.repo import resolve_repo_id_or_raise
from agent_toolkit._common import plugin_manifest, private_notes, process_tree, session_review
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import for_error

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]
_SKIP_REPORT_SECONDS = 24 * 60 * 60
_SKIP_REPORT_COUNT = 3
_REFRESH = "`atk config usage --refresh`でClaudeの週間利用枠を取得してください"


def subscription_connection():
    from agent_toolkit._atk import claude_connection  # noqa: PLC0415

    return next(
        item for item in claude_connection.candidates("delegate").connections if item.kind in {"subscription", "inherit"}
    )


def confirm_current_account() -> bool:
    from agent_toolkit._atk import claude_usage_refresh  # noqa: PLC0415

    try:
        connection = subscription_connection()
        if not claude_usage_refresh.claude_account_matches(connection, None):
            claude_usage_refresh.refresh_claude(connection, None)
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError, process_tree.ReclaimError) as error:
        warn_reset_unavailable(error)
        return False
    end_skips()
    return True


def warn_reset_unavailable(error: Exception) -> None:
    reason = redact_secrets(str(error)) or "Claudeのサブスクリプション接続が無い"
    skip(f"Claudeの週間上限を確認できない: {reason}")


def _skips_path() -> pathlib.Path:
    return session_review.directory() / "weekly" / "skipped.json"


def end_skips() -> None:
    _skips_path().unlink(missing_ok=True)


def skip(reason: str) -> None:
    outcome.report_warning(f"週次の自動起動を見送った。{reason}", next_action=_REFRESH)
    now = time.time()
    path = _skips_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        record = session_review.read(path) if path.exists() else {"since": now, "count": 0, "reported": False}
        record["count"] += 1
        session_review.write(path, record)
        if record["reported"] or record["count"] < _SKIP_REPORT_COUNT or now - record["since"] < _SKIP_REPORT_SECONDS:
            return
        since = datetime.datetime.fromtimestamp(record["since"]).astimezone()
        notes = private_notes.default_private_notes()
        written = [*layout.iter_entry_paths(notes), *(notes / notices.DIRECTORY).glob("*.md")]
        marker = f"<!-- weekly-skip:{place.current()}:{int(record['since'])} -->"
        if not any(marker in item.read_text(encoding="utf-8", errors="replace") for item in written):
            repo = plugin_manifest.required_text(_PLUGIN_ROOT, "repository")
            now_utc = datetime.datetime.now(datetime.UTC)
            message = (
                f"# 報告: 週次の作業が1日以上始まっていない（{place.current()}）\n\n"
                f"{place.current()}で、{since:%Y-%m-%d %H:%M}から週次の作業の自動起動を見送り続けています。\n\n"
                f"理由: {reason}\n\n"
                f"次の操作（{place.current()}で行う）: {_REFRESH}。取得できれば、次の判定から自動で始まります。\n"
                "取得できない時は、`claude auth status`でログインの状態を確かめてください。\n"
                "週次の作業を使わない時は、有効な`weekly_*_auto_start`を`false`にすると、全部の端末で止まります"
                "（例: `atk config set weekly_meta_auto_start false`）。\n\n"
                f"同じ見送りが続く間は、この報告を1回だけ出します。\n\n{marker}\n"
            )
            if not notices.held_here() or not notices.hold(
                notes, [(resolve_repo_id_or_raise(repo), message)], kind=NOTICE_ACTION, now=now_utc
            ):
                add.add_entries(
                    notes,
                    messages=[message],
                    target_repo=repo,
                    source="weekly",
                    entry_type=WI_TYPE_UWI,
                    question_type=QUESTION_TYPE_REPORT,
                    now=now_utc,
                )
        session_review.write(path, {**record, "reported": True})
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        outcome.report_warning(
            f"週次の見送りを報告できない: {redact_secrets(str(error))}",
            next_action=for_error(error, known="次の見送りで再試行します。操作は不要です"),
        )
