"""点検に使うレビュー・受領・公開と稼働の証拠を読み取る。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
from collections.abc import Callable
from functools import cache, partial
from typing import TYPE_CHECKING

from agent_toolkit._agents_server.progress_history import (
    checked,
    evidence_field,
    read_timestamp,
    review_requests,
)
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git

if TYPE_CHECKING:
    from agent_toolkit._agents_server.progress_evidence import Assignments
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot
    from agent_toolkit._common.session_registry import ResumeInfo

MAX_RECORD_BYTES = 512 * 1024
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def read_evidence(path: pathlib.Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(Check.MISTAKE.explain("点検資料が通常ファイルではない"))
    with path.open("rb") as stream:
        data = stream.read(MAX_RECORD_BYTES + 1)
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError(Check.MISTAKE.explain("点検資料の読取上限を超えた"))
    return data.decode("utf-8")


def read_owned_evidence(root: pathlib.Path, raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError(Check.MISTAKE.explain("証拠の参照がない"))
    source = pathlib.Path(raw)
    if not source.is_absolute() or not source.resolve().is_relative_to(root.resolve()):
        raise ValueError(Check.OWNER.explain("対象一覧が所有する証拠ではない"))
    return read_evidence(source)


_COUNT = re.compile(r"[0-9]{1,6}(?![0-9])")
"""件数の後に、指摘管理表のパスなどの補足が続く返却もある。  pyfltr: allow-comment"""


def _review_fields(session: str, response: str) -> tuple[str, int] | None:
    from agent_toolkit._atk.managed_temp import find_session_temp

    lines = response.splitlines()
    if source := evidence_field(lines, "正式原本", bullet=False):
        root = find_session_temp(session)
        review = checked(partial(read_owned_evidence, root, source), None) if root is not None else None
        lines = review.splitlines() if review is not None else []
    head = evidence_field(lines, "レビューHEAD", bullet=False) or ""
    count = evidence_field(lines, "未解決の指摘数", bullet=False) or ""
    if not OID.fullmatch(head) or (found := _COUNT.match(count)) is None:
        return None
    return head, int(found[0])


def read_review(
    result: Assignments,
    session: str,
    info: ResumeInfo,
    inputs: dict[str, str],
    active: bool,
    now: float,
    *,
    conversation: str | None = None,
    lane: str | None = None,
) -> None:
    """作業ディレクトリごとに、最後に頼んだレビューの結果を残す。  pyfltr: allow-comment

    `conversation`は、`session`が担当のIDの時に、担当の一時領域を持つ会話である。
    `lane`は、レビューを頼んだレーンの担当である。
    """
    cwd = pathlib.Path(info.cwd)
    when = checked(partial(read_timestamp, info.session_updated_at, now), None)
    if not cwd.is_absolute() or when is None:
        return
    requests = review_requests(inputs.get("対象HEAD", ""), inputs.get("round", "1"), info.launch_info.followup_prompts)
    # 動作中のturnへ足した補足はturnを増やさないため、数が合わない時は今のturnを最後の依頼とする。  # pyfltr: allow-comment
    exact = len(requests) == info.turn_seq
    turn = max(number for number, request in enumerate(requests, 1) if request) if exact else info.turn_seq
    expected_head, round_number = next(request for request in reversed(requests) if request)
    repeated = inputs.get("レビュー種別") in {"再レビュー", "引き継ぎ再レビュー"} or sum(map(bool, requests)) > 1
    response = dict(info.launch_info.final_responses).get(turn)
    current = turn == info.turn_seq
    fields = None if response is None or current and active else _review_fields(conversation or session, response)
    problem = None
    if fields is not None:
        expected_head, remaining = fields
        if remaining and repeated:
            problem = f"実行レビュー第{round_number}回の未解決{remaining}件"
    elif not current:
        return
    elif not active and info.status in {"failed", "interrupted"}:
        problem = "実行レビューの終了を確認（結果なし）"
    previous = result.latest_review.get(cwd)
    if previous is None or previous[0] < when:
        result.latest_review[cwd] = (when, expected_head, problem, lane)


def _review_input_is_current(cwd: pathlib.Path, head: str) -> bool:
    if not OID.fullmatch(head):
        return False
    result = git.run(
        ["rev-parse", "--verify", "HEAD"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=2.0,
        recover_stale_lock=False,
    )
    return result.returncode == 0 and result.stdout.strip() == head


def review_problems(assigned: Assignments) -> tuple[tuple[str, str, str], ...]:
    # レーンは、自分の作業ツリーとは別の作業ツリーでもレビューを頼む。  # pyfltr: allow-comment
    return tuple(
        (target, session, fact)
        for (target, session), worktree in sorted(assigned.lane_worktrees.items())
        for cwd, (_, head, fact, lane) in sorted(assigned.latest_review.items())
        if fact is not None
        and (lane == session or (lane is None and cwd == worktree))
        and checked(partial(_review_input_is_current, cwd, head), False)
    )


def terminal_handoff(result_waiting: Callable[[], bool], info: ResumeInfo, now: float) -> str | None:
    stamp = checked(partial(read_timestamp, info.session_updated_at, now), None)
    responses = info.launch_info.final_responses
    if info.status != "completed" or stamp is None or now - stamp < 1800.0 or not responses:
        return None
    first = responses[-1][1].split("\n", 1)[0]
    if first != "実装完了":
        return None
    if result_waiting():
        return "完了返却が未回収"
    return "次工程の担当未確認"


def record_publication(assigned: Assignments, info: ResumeInfo, terminal: bool, now: float) -> None:
    cwd = pathlib.Path(info.cwd)
    stamp = checked(partial(read_timestamp, info.session_updated_at, now), None)
    if not cwd.is_absolute() or stamp is None:
        return
    responses = info.launch_info.final_responses
    lines = responses[-1][1].splitlines() if responses and responses[-1][0] == info.turn_seq else []
    head = evidence_field(lines, "ベースbranchのHEAD", bullet=False)
    previous = assigned.publication_results.get(cwd)
    if previous is not None and previous[0] >= stamp:
        return
    issue = None
    if terminal and (evidence_field(lines, "CIの結果", bullet=False) == "CI修正待ち" or lines[:1] == ["状態: incomplete"]):
        issue = "公開CIの修正待ち"
    elif terminal and (info.status in {"failed", "interrupted"} or evidence_field(lines, "続行できない理由", bullet=False)):
        issue = "公開工程が中断。CI・反映の完了と再開位置を確認する"
    elif not terminal and now - stamp >= 1800:
        issue = "公開担当は稼働中。CI・反映の進行や待機は担当の記録を確認する"
    assigned.publication_results[cwd] = stamp, issue, head if head and OID.fullmatch(head) else None


def publication_problems(snapshot: ProgressWiSnapshot, assigned: Assignments) -> tuple[tuple[str, str], ...]:
    if not any(issue for _, issue, _ in assigned.publication_results.values()):
        return ()
    latest: dict[str, tuple[float, str | None]] = {}
    for cwd, (stamp, issue, head) in assigned.publication_results.items():
        scopes = [row.repository for row in snapshot.repositories if row.repository.worktree == cwd]
        if not scopes and (common := publication_common(cwd)) is not None:
            scopes = [row.repository for row in snapshot.repositories if row.repository.common_dir == common]
        if not scopes:
            continue
        if len(scopes) != 1:
            exact = [
                scope
                for scope in scopes
                if head and scope.branch and checked(partial(_matches_branch_head, scope.worktree, scope.branch, head), False)
            ]
            if len(exact) == 1:
                scopes = exact
            elif issue:
                key = "、".join(sorted(scope.key for scope in scopes))
                latest[key] = stamp, f"公開結果の系統を未確認（{issue}）"
                continue
            else:
                continue
        key = scopes[0].key
        if key not in latest or latest[key][0] < stamp:
            latest[key] = stamp, issue
    return tuple((key, issue) for key, (_, issue) in sorted(latest.items()) if issue is not None)


def _matches_branch_head(cwd: pathlib.Path, branch: str, head: str) -> bool:
    result = git.run(
        ["rev-parse", "--verify", f"refs/heads/{branch}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=2.0,
        recover_stale_lock=False,
    )
    return result.returncode == 0 and result.stdout.strip() == head


def verification_problems(assigned: Assignments) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        (target, session, issue)
        for (target, session), (cwd, head, issue) in sorted(assigned.lane_verification.items())
        if not head or checked(partial(_review_input_is_current, cwd, head), False)
    )


def publication_common(cwd: pathlib.Path) -> pathlib.Path | None:
    try:
        output = git.run(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=2.0,
            recover_stale_lock=False,
        )
        common = pathlib.Path(output.stdout.strip())
        return common.resolve() if output.returncode == 0 and common.is_absolute() else None
    except OSError, ValueError, subprocess.SubprocessError:
        return None


def _last_commit(worktree: pathlib.Path, now: float) -> float | None:
    result = git.run(
        ["log", "-1", "--format=%ct", "HEAD", "--"],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=2.0,
        env=git.repository_environment(GIT_NO_LAZY_FETCH="1"),
        recover_stale_lock=False,
    )
    value = result.stdout.strip()
    if result.returncode or not value.isdecimal():
        return None
    stamp = float(value)
    return stamp if stamp <= now else None


def worktree_activity(assigned: Assignments) -> dict[tuple[str, str], bool]:
    import psutil

    if not assigned.lane_worktrees:
        return {}
    paths = {key: path.resolve() for key, path in assigned.lane_worktrees.items()}
    active = dict.fromkeys(paths, False)
    for process in psutil.process_iter(("cwd",), ad_value=None):
        if process.pid in assigned.executor_pids or process.pid == os.getpid():
            continue
        if not (cwd := process.info["cwd"]):
            continue
        for key, path in paths.items():
            if not active[key] and pathlib.Path(cwd).is_relative_to(path):
                active[key] = True
    return active


def stalled_lanes(
    assigned: Assignments,
    now: float,
    interval: float,
    *,
    active_commands: dict[tuple[str, str], bool] | None = None,
) -> tuple[tuple[str, str, float, float], ...]:
    if assigned.live_sessions is None:
        return ()
    last_commit = cache(_last_commit)
    items = []
    for (key, session), worktree in assigned.lane_worktrees.items():
        activity = checked(partial(read_timestamp, assigned.last_activity.get(session), now), None)
        if activity is None or now - activity < interval:
            continue
        latest = checked(partial(last_commit, worktree, now), None)
        if latest is not None and now - latest >= interval:
            items.append((key, session, activity, latest))
    if not items:
        return ()
    activity_by_lane = worktree_activity(assigned) if active_commands is None else active_commands
    return tuple(sorted(item for item in items if activity_by_lane.get(item[:2]) is False))
