import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

from agent_toolkit._atk import git_sync, outcome, sync_record
from agent_toolkit._atk.wi import background_sync, entries, repo, snapshot, sync, uwi_scan
from agent_toolkit._atk.wi.constants import WI_PROCESSABLE_STATES, WI_STATES, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import display_time
from agent_toolkit._common.next_action import ActionableError, for_error, with_next_action
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command

_POLL_SECONDS = 1.0
_SYNC_SECONDS = 60.0
_STALE_SECONDS = 3 * _SYNC_SECONDS
_UNCONFIRMED = 5


def index_path(notes: Path) -> Path:
    result = command.run(["rev-parse", "--git-path", "index"], cwd=notes, check=True, capture_output=True, text=True)
    return notes / result.stdout.rstrip("\r\n")


def index_stamp(path: Path) -> str | None:
    try:
        stat = path.stat()
        with path.open("rb") as handle:
            tail_bytes = min(stat.st_size, 32)
            if tail_bytes > 0:
                handle.seek(-tail_bytes, os.SEEK_END)
            tail = handle.read(tail_bytes).hex()
    except OSError:
        return None
    return f"{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{tail}"


def prepare_args(args: argparse.Namespace) -> None:
    if not math.isfinite(args.timeout) or args.timeout < 0:
        args.subparser.error("--timeoutには有限の0以上の秒数を指定してください。")
    if not args.uwi and args.new_since is None:
        args.subparser.error("--uwiか--new-sinceを指定してください。")
    if (args.new_since is None) != (args.target_repo is None):
        args.subparser.error("--new-sinceと--target-repoは組み合わせて指定してください。")
    if args.target_repo is not None:
        try:
            args.target_repo = repo.resolve_repo_id_or_raise(args.target_repo)
        except WebInputError as error:
            args.subparser.error(with_next_action(error.reason, error.next_action))
    for name in args.uwi:
        if not name.endswith(".md") or name == ".md" or any(char in name for char in "/\\:\0"):
            args.subparser.error(f"--uwiにはパスを含まない正式ファイル名を指定してください: {name!r}")


def _matches(
    notes: Path, names: set[str], target_repo: str | None, baseline: frozenset[snapshot.Identifier]
) -> list[tuple[str, str]]:
    rows = tuple(entries.iter_entries(notes, WI_STATES, None, archive_states=()))
    matches = {
        (WI_TYPE_UWI, path.name)
        for path, _, body, _, kind in rows
        if kind == WI_TYPE_UWI and path.name in names and uwi_scan.has_pending_user_post(body)
    }
    if target_repo is not None:
        cache: dict[str, str | None] = {}
        matches.update(
            (WI_TYPE_AWI, path.name)
            for path, entry_repo, _, state, kind in snapshot.new_entries(rows, baseline)
            if kind == WI_TYPE_AWI
            and state in WI_PROCESSABLE_STATES
            and entries.canonical_repo(entry_repo, cache) == target_repo
        )
    return sorted(matches)


def _reports(notes: Path, names: set[str]) -> list[str]:
    return sorted(
        path.name
        for path, _, body, _, kind in entries.iter_entries(
            notes, WI_STATES, None, archive_states=WI_STATES, archive_filter=lambda name, _: name in names
        )
        if kind == WI_TYPE_UWI and path.name in names and uwi_scan.is_report(body)
    )


def _unconfirmed_reason(notes: Path, waited: float) -> str | None:
    target = git_sync.sharing(notes)
    if target is None:
        return None
    if isinstance(target, git_sync.SharingUndecidedError):
        return target.reason
    status = background_sync.read_status(notes)
    fetched = sync.last_pull_time(notes)
    if fetched is not None and time.time() - fetched < _STALE_SECONDS:
        return None
    failed = status.get("state") in sync_record.UNRESOLVED
    if not failed and waited < _STALE_SECONDS:
        return None
    cause = (failed and status.get("reason")) or "取得が終わらない"
    return f"private-notesを取得できていない（最後の成功: {display_time.format_display_time(fetched)}）: {cause}"


def cmd_wait(args: argparse.Namespace, notes: Path) -> int:
    try:
        baseline = snapshot.read(args.new_since) if args.new_since is not None else frozenset()
    except ActionableError as error:
        outcome.report_failure(str(error), next_action=error.next_action)
        return 2
    try:
        reports = _reports(notes, set(args.uwi))
    except (OSError, ValueError) as error:
        outcome.report_failure(str(error), next_action=for_error(error))
        return 1
    if reports:
        outcome.report_failure(
            f"{', '.join(reports)}は回答を求めない報告のため、回答を待てない",
            next_action="ユーザーの回答が要る時は、質問のUWIを作って--uwiに指定してください",
            check=Check.MISTAKE,
        )
        return 2

    started = time.monotonic()
    deadline = started + args.timeout
    names = set(args.uwi)
    try:
        index = index_path(notes)
        previous = None
        next_sync = 0.0
        failures = 0
        while True:
            stamp = index_stamp(index)
            if stamp is None:
                remaining = deadline - time.monotonic()
                if failures >= 3 or remaining <= 0:
                    raise OSError(f"Gitインデックスの変更目印を取得できない: {index}")
                time.sleep(min(0.05 * 2**failures, remaining))
                failures += 1
                continue
            failures = 0
            if stamp != previous:
                matches = _matches(notes, names, args.target_repo, baseline)
                if matches:
                    kind, name = matches[0]
                    print(json.dumps({"type": kind, "filename": name}, ensure_ascii=False))
                    return 0
                previous = stamp
            now = time.monotonic()
            if now >= deadline:
                if (reason := _unconfirmed_reason(notes, now - started)) is not None:
                    outcome.report_failure(
                        f"回答や新着の有無を確かめられない: {reason}",
                        next_action="未回答と判断せず、`atk wi pull`で取得し、失敗の理由を解消してから同じ待機を再実行する",
                    )
                    return _UNCONFIRMED
                print("WIの待機時間が終了した（条件に一致する項目は未検知）。", file=sys.stderr)
                return 3
            if now >= next_sync:
                if not next_sync:
                    background_sync.warn_if_unhealthy(notes)
                background_sync.schedule(notes)
                next_sync = now + _SYNC_SECONDS
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(_POLL_SECONDS, remaining))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        outcome.report_failure(str(error), next_action=for_error(error))
        return 1
