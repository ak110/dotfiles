"""Claudeの週間上限のリセットから12時間後に、週次の作業の起動を判定する。  pyfltr: allow-comment

週次の作業は`review-session`のモードとして起動する。
回の完了の根拠は、その回の結果のUWIがキューに保存されていることとする。
結果のUWIは`weekly_slot`を持ち、全状態のどこかに同じ週枠があればその回を実行しない。
UWIの保存の直後、ローカルの記録の前に止まっても、同じ回の再実行・再課金・二重の通知は起きない。
保存の前に止まった回は未完了のまま残り、次の判定で再実行する。続けて失敗した回は1日1回だけ再実行する。

判定は最新の到来済みの週枠だけを対象にする。リセットを観測できない間、自動起動は見送る。
2回以上逃した場合も、過去の枠は対象にせず最新の枠だけを実行する。
"""

from __future__ import annotations

import datetime
import math
import pathlib
from typing import Any

from agent_toolkit._atk import config
from agent_toolkit._atk.wi import add_reports, frontmatter, layout
from agent_toolkit._common import private_notes, session_review, usage_observation, usage_settings, weekly_work
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.wi_layout import DATED_NAME

WORKS = tuple(weekly_work.DEFINITIONS)

SLOT_ENV = session_review.WEEKLY_SLOT_ENV

SLOT_KEY = "weekly_slot"

SLOT_WEEKDAY = 6

SLOT_TIME = datetime.time(14)

RESEARCH_FAILURE_REPORT_THRESHOLD = weekly_work.RESEARCH_FAILURE_REPORT_THRESHOLD

_SLOT_PATTERN = weekly_work.SLOT_PATTERN

_AUTO_START_KEYS = {work.mode: work.setting for work in weekly_work.DEFINITIONS.values()}

LEGACY_META_RECORD = "meta-start.json"

_WEEK = datetime.timedelta(days=7)
_RESET_DELAY = datetime.timedelta(hours=12)
_REPEATED_FAILURE_WAIT = datetime.timedelta(days=1)


def _reset_times(now: datetime.datetime) -> tuple[datetime.datetime, ...]:
    try:
        profile = usage_settings.read_metadata("claude")
        account = profile.get("account")
        if not isinstance(account, str) or not account:
            return ()
        contract = profile.get("contract")
        oldest = now - _WEEK - datetime.timedelta(days=1)
        history = usage_observation.claude_weekly_history(account, observed_since=(oldest - _WEEK).timestamp())
        resets: list[datetime.datetime] = []
        for window in history:
            if contract and not str(contract).startswith("unknown") and window.get("contract") != contract:
                continue
            timestamp = window.get("resets_at")
            if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
                continue
            reset = datetime.datetime.fromtimestamp(timestamp, datetime.UTC)
            # 同じ回の時刻が補正された場合は、最後に確認した時刻を使う。  # pyfltr: allow-comment
            if oldest <= reset <= now + _WEEK and all(abs(reset - previous).days >= 1 for previous in resets):
                resets.append(reset)
        # 他の窓の観測で履歴が埋まり、過去のリセットが消えたときだけ次回から逆算する。  pyfltr: allow-comment
        if resets and (upcoming := min(resets)) > now:
            resets.extend((upcoming - _WEEK, upcoming - 2 * _WEEK))
        return tuple(resets)
    except OSError, ValueError, OverflowError:
        return ()


def latest_scheduled_slot(now: datetime.datetime) -> datetime.datetime | None:
    return max((start for reset in _reset_times(now) if (start := reset + _RESET_DELAY) <= now), default=None)


def latest_slot(now: datetime.datetime) -> datetime.date:
    local = now.astimezone()
    days = (local.weekday() - SLOT_WEEKDAY) % 7
    sunday = local.date() - datetime.timedelta(days=days)
    if days == 0 and local.time() < SLOT_TIME:
        sunday -= datetime.timedelta(days=7)
    return sunday


def slot_start(slot: datetime.date) -> datetime.datetime:
    return datetime.datetime.combine(slot, SLOT_TIME).astimezone()


def manual_slot(now: datetime.datetime) -> datetime.date:
    return latest_scheduled_slot(now) or latest_slot(now)


def _encode_slot_id(work: str, day: datetime.date, *, utc: bool = False) -> str:
    prefix = "u" if utc else ""
    return work + "@" + prefix + day.isoformat()


def slot_id(work: str, slot: datetime.date) -> str:
    if work not in WORKS:
        raise ValueError(Check.MISTAKE.explain(f"週次の作業ではない: {work}"))
    if isinstance(slot, datetime.datetime):
        local = slot.astimezone()
        if local.weekday() == SLOT_WEEKDAY and local.time() == SLOT_TIME:
            return _encode_slot_id(work, local.date())
        return _encode_slot_id(work, slot.astimezone(datetime.UTC).date(), utc=True)
    return _encode_slot_id(work, slot)


def parse_slot_id(value: str) -> tuple[str, datetime.date]:
    match = _SLOT_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError(Check.MISTAKE.explain(f"週枠の識別子が不正: {value}"))
    return match["work"], datetime.date.fromisoformat(match["date"])


def work_of_scope(scope: str) -> str | None:
    for work in WORKS:
        if scope == weekly_work.DEFINITIONS[work].scope:
            return work
    return None


def enabled(work: str) -> bool:
    if config.resolve_mutable_setting(_AUTO_START_KEYS[work]) != "true":
        return False
    return work != "meta" or config.resolve_mutable_setting("session_review_auto_start") != "false"


def record_path(work: str) -> pathlib.Path:
    if work not in WORKS:
        raise ValueError(Check.MISTAKE.explain(f"週次の作業ではない: {work}"))
    return session_review.directory() / "weekly" / f"{work}.json"


def read_record(work: str) -> dict[str, Any]:
    path = record_path(work)
    if work == "meta":
        migrate_legacy_record()
    try:
        return session_review.read(path)
    except FileNotFoundError:
        return {}


def retry_waiting(record: dict[str, Any], identifier: str, *, now: float) -> bool:
    """続けて失敗した回が、次の自動の再実行を待つ間かを返す。  pyfltr: allow-comment

    判定は15分ごとに動き、再実行のたびに会話1回分の費用が掛かるため、原因が残る失敗では間隔を空ける。
    """
    failed_at = record.get("failed_at")
    if (
        record.get("slot") != identifier
        or int(record.get("failures", 0)) < RESEARCH_FAILURE_REPORT_THRESHOLD
        or not isinstance(failed_at, str)
    ):
        return False
    return now < (datetime.datetime.fromisoformat(failed_at) + _REPEATED_FAILURE_WAIT).timestamp()


def write_record(work: str, value: dict[str, Any]) -> None:
    path = record_path(work)
    path.parent.mkdir(parents=True, exist_ok=True)
    session_review.write(path, value)


def migrate_legacy_record() -> None:
    legacy = session_review.directory() / LEGACY_META_RECORD
    if not legacy.is_file():
        return
    target = record_path("meta")
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        session_review.write(target, session_review.read(legacy))
    legacy.unlink(missing_ok=True)


def saved_slot(slot: str, *, notes: pathlib.Path | None = None) -> pathlib.Path | None:
    match = _saved_slots((slot,), notes)
    return None if match is None else match[0]


def _saved_slots(identifiers: tuple[str, ...], notes: pathlib.Path | None) -> tuple[pathlib.Path, str] | None:
    root = private_notes.default_private_notes() if notes is None else notes
    if not root.is_dir():
        return None
    date = min(parse_slot_id(identifier)[1] for identifier in identifiers)
    earliest = (date - datetime.timedelta(days=1)).strftime("%Y%m%d")
    for path in layout.iter_entry_paths(root):
        if DATED_NAME.fullmatch(path.name) is not None and path.name[:8] < earliest:
            continue
        try:
            parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError:
            continue
        if parsed is not None and (identifier := parsed[0].get(SLOT_KEY)) in identifiers:
            return path, identifier
    return None


def committed_result(work: str, slot: str, *, run_id: str | None = None) -> bool:
    return (
        add_reports.check_run_report_sync(
            private_notes.default_private_notes(),
            run_id=run_id,
            scope=weekly_work.DEFINITIONS[work].scope,
            local_only=True,
            weekly_slot=slot,
        )
        is None
    )


def _completed(work: str, identifiers: tuple[str, ...]) -> str | None:
    record = read_record(work)
    completed = record.get("completed_slot")
    if isinstance(completed, str) and completed in identifiers:
        return completed
    match = _saved_slots(identifiers, None)
    if match is None:
        return None
    _, identifier = match
    if weekly_work.DEFINITIONS[work].require_saved_result:
        # 排他の外の予定判定は、実行中に読み書きされる週枠の状態を更新しない。  # pyfltr: allow-comment
        return identifier if committed_result(work, identifier) else None
    write_record(work, {**record, "completed_slot": identifier})
    return identifier


def _legacy_utc_day(legacy: datetime.date) -> datetime.date:
    return slot_start(legacy).astimezone(datetime.UTC).date()


def _legacy_slot_for_utc_day(day: datetime.date) -> datetime.date:
    sunday = day - datetime.timedelta(days=(day.weekday() - SLOT_WEEKDAY) % 7)
    return sunday - _WEEK if day < _legacy_utc_day(sunday) else sunday


def completed_slot(work: str, slot: datetime.date) -> str | None:
    identifier = slot_id(work, slot)
    if not isinstance(slot, datetime.datetime):
        # 旧日曜の境界をUTCの日付へそろえ、1日が隣接する旧枠の両方に入らないようにする。  # pyfltr: allow-comment
        first, end = _legacy_utc_day(slot), _legacy_utc_day(slot + _WEEK)
        dates = (first + datetime.timedelta(days=offset) for offset in range((end - first).days))
        return _completed(work, (identifier, *(_encode_slot_id(work, date, utc=True) for date in dates)))
    utc_date = slot.astimezone(datetime.UTC).date()
    legacy = slot_id(work, _legacy_slot_for_utc_day(utc_date))
    # アカウントの時差変更で同じ回の観測日時がUTCの日付をまたいでも、同じ回を再実行しない。  # pyfltr: allow-comment
    adjusted = tuple(_encode_slot_id(work, utc_date + datetime.timedelta(days=days), utc=True) for days in (-1, 0, 1))
    return _completed(work, (identifier, legacy, *adjusted))
