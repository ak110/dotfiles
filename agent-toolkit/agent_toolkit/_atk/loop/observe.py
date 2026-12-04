"""常駐スケジューラーの観測。外部（WIキュー、Git、稼働中のサービス）を読むのはこのモジュールだけである。  pyfltr: allow-comment

公開・リリース・バージョンの不一致の判定は旧統括と同じ`process_loop_schedule`の関数を使う（撤去の段S7でここへ移す）。
WIの所有の読み取りは`read_queue`の1か所に閉じ込め、processingのリース（w3）の統合時にここだけを差し替える。
"""

from __future__ import annotations

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.wi import background_sync, listing, process_loop_schedule, uwi_scan
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_STATE_PROCESSING, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.formatters import body_summary, parse_source
from agent_toolkit._atk.wi.priority import priority_of
from agent_toolkit._common.next_action import ActionableError

_ERRORS = (OSError, ValueError, ActionableError)


def observe(now: float, version_mismatches: tuple[str, ...]) -> m.Observed:
    queue = read_queue()
    merges = tuple(
        m.Item(
            id=f"merge:{row.file}",
            kind="merge",
            target=row.repo,
            text=f"取り込み前のマージ用AWI {row.file}（{row.repo}）",
        )
        for row in queue.rows
        if row.merge_branch and row.state == WI_STATE_INBOX
    )
    items, problems = _repository_items(now, version_mismatches)
    return m.Observed(
        queue=queue.model_copy(update={"problems": (*queue.problems, *problems)}),
        items=(*items, *merges),
    )


def read_queue() -> m.QueueSnapshot:
    notes = uwi_scan.private_notes_root()
    if notes is None:
        return m.QueueSnapshot(problems=("private-notesを解決できない",))
    background_sync.schedule(notes)
    try:
        snapshots = listing.configured_repo_snapshot(notes, partial_results=True)
    except _ERRORS as error:
        return m.QueueSnapshot(problems=(f"WIキューを読めない: {error}",))
    rows: list[m.QueueRow] = []
    problems = [f"{snapshot.repository.repo_id}: {snapshot.problem}" for snapshot in snapshots if snapshot.problem]
    for snapshot in snapshots:
        branch = snapshot.repository.branch
        for path, repo, text, state, kind in snapshot.entries:
            if state not in (WI_STATE_INBOX, WI_STATE_PROCESSING) or kind is None:
                continue
            metadata = (parse_frontmatter(text) or ({}, ""))[0]
            answered = kind != WI_TYPE_UWI or uwi_scan.is_uwi_answered(text)
            merge_branch = metadata.get("merge_branch") if kind == WI_TYPE_AWI else None
            rows.append(
                m.QueueRow(
                    file=path.name,
                    repo=repo,
                    branch=branch,
                    type=kind,
                    state=state,
                    ready=state == WI_STATE_INBOX and answered and path.name in snapshot.readiness.ready,
                    priority=priority_of(metadata),
                    source=parse_source(text),
                    merge_branch=str(merge_branch) if merge_branch and parse_source(text) == "implement" else None,
                    summary=body_summary(text, 300)[:300],
                    owner=None,
                )
            )
    unique = {(row.repo, row.file): row for row in rows}
    return m.QueueSnapshot(rows=tuple(sorted(unique.values(), key=lambda row: row.file)), problems=tuple(problems))


def _repository_items(now: float, version_mismatches: tuple[str, ...]) -> tuple[tuple[m.Item, ...], tuple[str, ...]]:
    try:
        repositories = config_settings.resolve_configured_repositories()
    except _ERRORS as error:
        return (), (f"登録リポジトリを解決できない: {error}",)
    observations = []
    problems = []
    for repository in repositories:
        try:
            observations.append(process_loop_schedule.observe_repository(repository))
        except _ERRORS as error:
            problems.append(f"{repository.repo_id}: 公開状況を観測できない: {error}")
    context = process_loop_schedule.Context(
        segment_started_at=now,
        supports_rotation=False,
        repositories=tuple(observations),
        version_mismatches=version_mismatches,
    )
    items = tuple(
        m.Item(id=item.id, kind=item.kind, target=item.target, text=item.text)
        for item in process_loop_schedule.evaluate(now, context)
    )
    return items, tuple(problems)


def service_versions() -> tuple[str, ...]:
    return process_loop_schedule.observe_service_versions()
