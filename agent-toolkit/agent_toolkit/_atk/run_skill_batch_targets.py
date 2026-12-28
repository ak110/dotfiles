from __future__ import annotations

import pathlib
import sys
from collections.abc import Sequence
from typing import NotRequired, TypedDict
lazy import collections
lazy import datetime

lazy from agent_toolkit._atk import (
    run_skill_batch_failures,
    run_skill_batch_records,
)
lazy from agent_toolkit._atk.wi import filenames, frontmatter, layout, uwi_scan, uwi_thread
lazy from agent_toolkit._atk.wi.constants import (
    WI_TYPE_AWI,
    WI_TYPE_UWI,
)
lazy from agent_toolkit._common import (
    markdown_headings,
    private_notes,
    session_activity,
    session_review,
    session_review_storage,
    skill_modes,
)
lazy from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
lazy from agent_toolkit._common.wi_layout import DATED_NAME
lazy from agent_toolkit._git import command as git_command


def eligible_targets(*, manual: bool, attempted: set[str]) -> list[session_review_storage.PendingTarget]:
    selected: list[session_review_storage.PendingTarget] = []
    for target in session_review.pending():
        if target["key"] in attempted:
            continue
        if session_activity.review_activity({target["session_id"]}).has_activity:
            continue
        if run_skill_batch_records.lacks_record(target):
            if session_review.discard_pending(target):
                print(f"記録ファイルの無い対象を振り返りの待ちから外した: {target['session_id']}", file=sys.stderr)
            continue
        blocked = run_skill_batch_failures.target_blocked(target)
        if not manual and (blocked or target.get("failure_unreported")):
            continue
        if run_skill_batch_records.waiting_for_rollout(target):
            continue
        selected.append(target.copy())
    return selected if any(not target.get("review_batch") for target in selected) else []


class _ReportTarget(TypedDict):
    target_repo: NotRequired[str | None]
    cwd: NotRequired[str | None]


def report_target(targets: Sequence[_ReportTarget]) -> tuple[str, pathlib.Path]:
    counts = collections.Counter(name for target in targets if (name := target.get("target_repo")))
    chosen = min(counts, key=lambda item: (-counts[item], item)) if counts else run_skill_batch_failures.plugin_repository()
    cwd = next(
        (
            pathlib.Path(directory)
            for target in targets
            if target.get("target_repo") == chosen and (directory := target.get("cwd")) and pathlib.Path(directory).is_dir()
        ),
        run_skill_batch_failures.PLUGIN_ROOT,
    )
    return chosen, cwd


def batch_work_dir(preferred: pathlib.Path, notes: pathlib.Path) -> pathlib.Path:
    for path in dict.fromkeys((preferred, run_skill_batch_failures.PLUGIN_ROOT, notes)):
        if not path.is_dir():
            continue
        inside = git_command.query(["rev-parse", "--is-inside-work-tree"], path, absent=(128,), timeout=5)
        if inside is not None and inside.strip() == "true":
            return path.resolve()
    raise ValueError("振り返りの実行cwdに使えるGit作業ツリーが無い。対象かprivate-notesの作業ツリーを確認する")


def meta_report_target(*, now: datetime.datetime) -> str:
    first = filenames.timestamp_prefix(now - datetime.timedelta(days=7))
    last = filenames.timestamp_prefix(now)
    batch_scopes = skill_modes.accepted_scopes("review-session", "batch")
    targets: list[_ReportTarget] = []
    for path in layout.iter_entry_paths(private_notes.default_private_notes()):
        if DATED_NAME.fullmatch(path.name) is None or not first <= path.name[:15] <= last:
            continue
        parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        if parsed is None:
            continue
        data, body = parsed
        kind = data.get("type")
        scope = data.get("scope")
        if (
            (
                (
                    kind == WI_TYPE_AWI
                    and data.get("source") in (None, "add-awi-by-user", run_skill_batch_failures.FAILURE_SOURCE)
                )
                or (kind == WI_TYPE_UWI and (data.get("run_skill_report") != "true" or scope in batch_scopes))
                or (kind == WI_TYPE_UWI and uwi_thread.is_thread(body) and uwi_scan.has_user_post(body))
                or (
                    not uwi_thread.is_thread(body)
                    and any(
                        name in {"ユーザーコメント", "回答", QUOTATION_HEADING} and nonempty
                        for name, nonempty in markdown_headings.h2_sections(body)
                    )
                )
            )
            and isinstance(target := data.get("target_repo"), str)
            and target
        ):
            targets.append({"target_repo": target})
    return report_target(targets)[0]
