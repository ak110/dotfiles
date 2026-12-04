"""点検に使うレビュー・受領・公開と稼働の証拠を読み取る。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
from collections.abc import Callable
from functools import cache, partial
from typing import TYPE_CHECKING, Literal

from agent_toolkit._agents_server.progress_history import (
    checked,
    evidence_field,
    read_timestamp,
    review_requests,
    review_response_times,
)
from agent_toolkit._common import json_lines
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

if TYPE_CHECKING:
    from agent_toolkit._agents_server.progress_evidence import Assignments, RepositoryIdentity
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, RepositorySnapshot
    from agent_toolkit._common.session_registry import ResumeInfo, SessionResolution

MAX_RECORD_BYTES = 512 * 1024
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")

type Publication = Literal["published", "not_covered", "unknown"]
type Reflection = tuple[bool | None, bool | None, float | None]
_UNKNOWN_REFLECTION: Reflection = (None, None, None)


def read_evidence(path: pathlib.Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError("点検資料が通常ファイルではない")
    with path.open("rb") as stream:
        data = stream.read(MAX_RECORD_BYTES + 1)
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError("点検資料の読取上限を超えた")
    return data.decode("utf-8")


def read_owned_evidence(root: pathlib.Path, raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("証拠の参照がない")
    source = pathlib.Path(raw)
    if not source.is_absolute() or not source.resolve().is_relative_to(root.resolve()):
        raise ValueError("対象一覧が所有する証拠ではない")
    return read_evidence(source)


def _published(repo: pathlib.Path, integrated: str | None, public: str | None) -> Publication:
    if integrated is None or public is None:
        return "unknown"
    result = git.run(
        ["merge-base", "--is-ancestor", integrated, public],
        cwd=repo,
        capture_output=True,
        timeout=2.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    if result.returncode == 0:
        return "published"
    return "not_covered" if result.returncode == 1 else "unknown"


def _wait_receipt_names(path: pathlib.Path, session: str, current: SessionResolution, root: pathlib.Path) -> frozenset[str]:
    from agent_toolkit._agents_server import shared_layout, wait_delivery, wait_run  # pylint: disable=import-outside-toplevel

    owner = current.owner_root_session_id
    if owner is None or not path.is_absolute() or path.is_symlink() or not path.is_file():
        return frozenset()
    wait_root = shared_layout.status_directory(owner) / "wait-results"
    if path.resolve().parent.parent != wait_root.resolve() or path.stat().st_size > MAX_RECORD_BYTES:
        return frozenset()
    run = wait_run.read_run(path)
    if (
        not isinstance(run, (wait_run.ForegroundDeliveredRun, wait_run.ConsumedRun))
        or run.exit_code != 0
        or run.stream != "stdout"
        or session not in run.targets
    ):
        return frozenset()
    names: set[str] = set()
    for line in json_lines.split_lines(run.output):
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("session_id") != session:
            continue
        for notice in row.get("notices") or ():
            if not isinstance(notice, dict) or not isinstance(body := notice.get("body"), str):
                continue
            names.update(wait_delivery.assignment_wis(wait_delivery.assignment_notice_body(session, body)))
        if row.get("status") == "completed" and (receipt := row.get("agent_message_path")):
            body = read_owned_evidence(root, receipt)
            info = current.resume_info or current.handoff_info
            if info is not None and any(
                n == run.result_turns.get(session) and text.strip() == body.strip()
                for n, text in info.launch_info.final_responses
            ):
                names.update(wait_delivery.assignment_wis(body))
    return frozenset(names)


def _review_fields(session: str, response: str) -> tuple[str, int] | None:
    from agent_toolkit._atk.managed_temp import find_session_temp  # pylint: disable=import-outside-toplevel

    lines = response.splitlines()
    if source := evidence_field(lines, "正式原本", bullet=False):
        root = find_session_temp(session)
        review = checked(partial(read_owned_evidence, root, source), None) if root is not None else None
        lines = review.splitlines() if review is not None else []
    head = evidence_field(lines, "レビューHEAD", bullet=False) or ""
    count = evidence_field(lines, "未解決の指摘数", bullet=False) or ""
    if not OID.fullmatch(head) or not re.fullmatch(r"[0-9]{1,6}", count):
        return None
    return head, int(count)


def read_review(result: Assignments, session: str, info: ResumeInfo, inputs: dict[str, str], active: bool, now: float) -> None:
    cwd = pathlib.Path(info.cwd)
    when = checked(partial(read_timestamp, info.session_updated_at, now), None)
    if not cwd.is_absolute() or when is None:
        return
    previous = result.latest_review.get(cwd)
    if "\n## 前任からの引き継ぎ\n" in info.launch_info.prompt:
        result.handoffs[session] = info.launch_info.created_at
    problem = None
    rounds, requests, (expected_head, round_number) = review_requests(
        inputs.get("対象HEAD", ""), inputs.get("round", "1"), info.launch_info.followup_prompts
    )
    inherited_review = inputs.get("レビュー種別") in {"再レビュー", "引き継ぎ再レビュー"}
    repeat_requests = {item for item in requests[0 if inherited_review else 1 :] if item is not None}
    if not inherited_review and (initial := requests[0]) is not None:
        repeat_requests.discard(initial)
    exact = len(requests) == info.turn_seq
    latest = max(turn for turn, request in enumerate(requests, 1) if request) if exact else info.turn_seq
    if latest == info.turn_seq and not active and info.status in {"failed", "interrupted"}:
        problem = "実行レビューの終了を確認（結果なし）"
    history: set[int] = set()
    earlier_result: tuple[str, str | None] | None = None
    for turn, response in info.launch_info.final_responses:
        candidate = requests[turn - 1] if exact and 1 <= turn <= info.turn_seq else None
        if (exact and candidate is None) or (fields := _review_fields(session, response)) is None:
            continue
        reviewed_head, remaining = fields
        review_round = candidate[1] if candidate else round_number
        failure = f"実行レビュー第{review_round}回の未解決{remaining}件"
        repeated = (turn > 1 or inherited_review) if candidate else (reviewed_head, review_round) in repeat_requests
        if turn == info.turn_seq and not active and info.status == "completed":
            expected_head = reviewed_head
            if remaining and repeated and re.fullmatch(r"[0-9]{1,6}", review_round):
                problem = failure
                result.review_failures[(session, turn)] = when
        elif turn < info.turn_seq:
            candidates = (
                ({review_round} if candidate[0] == reviewed_head else set()) if candidate else rounds.get(reviewed_head, set())
            )
            later = {
                value
                for value in candidates
                if re.fullmatch(r"[0-9]{1,6}", value) and (repeated if candidate else (reviewed_head, value) in repeat_requests)
            }
            if remaining and later and candidates == later:
                history.add(turn)
            elif remaining and (later or not candidates):
                result.review_history_missing = True
            if turn == latest and candidates:
                earlier_result = reviewed_head, failure if remaining and later else None
    if history or earlier_result is not None:
        wanted = history | {latest} if earlier_result is not None else history
        timestamps = review_response_times(session, info.engine, wanted, info.launch_info.final_responses, now)
        result.review_failures.update({(session, turn): timestamps[turn] for turn in history & timestamps.keys()})
        result.review_history_missing |= not history <= timestamps.keys()
        if earlier_result is not None and latest in timestamps:
            when, (expected_head, problem) = timestamps[latest], earlier_result
        elif latest != info.turn_seq:
            return
    elif latest != info.turn_seq:
        return
    if previous is None or previous[0] < when:
        result.latest_review[cwd] = (when, expected_head, problem)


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
    return tuple(
        (target, session, fact)
        for (target, session), cwd in sorted(assigned.lane_worktrees.items())
        if (review := assigned.latest_review.get(cwd)) is not None
        and (fact := review[2]) is not None
        and checked(partial(_review_input_is_current, cwd, review[1]), False)
    )


def terminal_handoff(owner: str, session: str, info: ResumeInfo, now: float) -> str | None:
    from agent_toolkit._agents_server import retained_results  # pylint: disable=import-outside-toplevel

    stamp = checked(partial(read_timestamp, info.session_updated_at, now), None)
    responses = info.launch_info.final_responses
    if info.status != "completed" or stamp is None or now - stamp < 1800.0 or not responses:
        return None
    first = responses[-1][1].split("\n", 1)[0]
    if first not in {"実装完了", "統合準備完了"}:
        return None
    if retained_results.read_retained_result(owner, session, expected_turn_seq=info.turn_seq) is not None:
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
    if terminal and head and OID.fullmatch(head):
        _record_priority_publication(assigned, cwd, lines, stamp, head)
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


def _record_priority_publication(assigned: Assignments, cwd: pathlib.Path, lines: list[str], stamp: float, head: str) -> None:
    raw = evidence_field(lines, "先行公開の証拠", bullet=False)
    if raw is None:
        return
    try:
        evidence = json.loads(raw)
    except ValueError:
        return
    if not isinstance(evidence, dict):
        return
    repo, branch = evidence.get("repository"), evidence.get("branch")
    if not isinstance(repo, str) or not repo or not isinstance(branch, str) or not branch:
        return
    ci_result = evidence_field(lines, "CIの結果", bullet=False)
    ci_commit = evidence_field(lines, "CIで検証したcommit", bullet=False)
    if not ci_commit or not re.fullmatch(r"[0-9a-f]{7,40}", ci_commit) or not head.startswith(ci_commit):
        return
    if ci_result == "CI修正待ち":
        stage = "ci_failed"
    elif ci_result == "CI成功":
        stage = "awaiting_reflection"
    else:
        return
    key = repo, branch, head
    previous = assigned.priority_publication.get(key)
    if previous is None or previous[0] < stamp:
        assigned.priority_publication[key] = stamp, stage, str(cwd)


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


def priority_reflection_verified(root: pathlib.Path, source: str, repo: str, branch: str, head: str) -> bool:
    body = checked(partial(read_owned_evidence, root, source), "")
    raw = evidence_field(body.splitlines(), "先行公開の反映検収", bullet=False)
    evidence = checked(partial(json.loads, raw), None) if raw is not None else None
    if not isinstance(evidence, dict) or (evidence.get("repository"), evidence.get("branch"), evidence.get("head")) != (
        repo,
        branch,
        head,
    ):
        return False
    required, publications = evidence.get("required_hosts"), evidence.get("publications")
    hosts, runtime = evidence.get("hosts"), evidence.get("runtime")
    if (
        not isinstance(required, dict)
        or not required
        or not all(host and isinstance(target, str) and target for host, target in required.items())
        or not isinstance(publications, dict)
        or publications.keys() != {branch, *required.values()}
        or not isinstance(hosts, dict)
        or required.keys() != hosts.keys()
        or not isinstance(runtime, dict)
    ):
        return False
    for expected in publications.values():
        if not isinstance(expected, dict):
            return False
        oid, version = expected.get("head"), expected.get("version")
        if not isinstance(oid, str) or not OID.fullmatch(oid) or not isinstance(version, str) or not version.strip():
            return False
    if publications[branch]["head"] != head:
        return False

    def matches(host: str, observed: object) -> bool:
        if not isinstance(observed, dict) or host not in required:
            return False
        target = required[host]
        expected = publications[target]
        if (observed.get("branch"), observed.get("head"), observed.get("version")) != (
            target,
            expected["head"],
            expected["version"],
        ):
            return False
        record = observed.get("record")
        if not isinstance(record, str):
            return False
        path = pathlib.Path(record)
        return path.is_absolute() and not path.is_symlink() and checked(path.is_file, False)

    runtime_host = runtime.get("host")
    return (
        isinstance(runtime_host, str)
        and matches(runtime_host, runtime)
        and all(matches(host, result) for host, result in hosts.items())
    )


def priority_publication(
    scope: RepositorySnapshot,
    assigned: Assignments,
    name: str,
    lane: str,
    branch: str,
    *,
    expected_head: str | None = None,
    reflection_record: tuple[pathlib.Path, str] | None = None,
) -> tuple[str, str]:
    repo = scope.repository
    identity = repo.key, name
    known = assigned.integrations.get(identity)
    retired = assigned.retired_priority_integrations.get((repo.key, branch, name))
    if known is None and retired is None:
        if identity in assigned.integrated_marks:
            return "unknown", "レーンの統合レシートから公開単位を照合する"
        if name in scope.readiness.blocked_reasons:
            return "blocked", f"起動せず解除条件を確認する（{scope.readiness.blocked_reasons[name]}）"
        if identity in assigned.wis:
            return "running", f"{lane} の進捗を確認する"
        if name in scope.readiness.ready:
            return "ready", f"{lane} の起動可否を確認する"
        return "unknown", "選定原本とレーンの受領・統合記録を照合する"
    if known is None and retired is not None:
        integrated, integrated_at = retired
    else:
        assert known is not None
        integrated = known[0]
        integrated_at = assigned.integration_times.get(identity)
    if expected_head is not None and (result := assigned.priority_publication.get((repo.repo_id, branch, expected_head))):
        stamp, stage, cwd = result
        if (
            integrated_at is not None
            and stamp >= integrated_at
            and checked(partial(publication_common, pathlib.Path(cwd)), None) == repo.common_dir
            and checked(partial(_published, repo.worktree, integrated, expected_head), "unknown") == "published"
        ):
            if (
                stage == "awaiting_reflection"
                and reflection_record
                and priority_reflection_verified(*reflection_record, repo.repo_id, branch, expected_head)
            ):
                stage = "reflected"
            next_action = {
                "ci_failed": "公開担当の同じOIDのCI記録を確認し、修正から公開を再開する",
                "awaiting_reflection": "同じOIDのホスト別反映と後任が使う配布バージョンの証拠を回収する",
                "reflected": "後続担当が使うバージョンと接続を確認する",
            }[stage]
            return stage, f"{expected_head}: {next_action}"
    return "unknown", "公開担当から同じ公開単位・系統のCIと反映の証拠を回収する"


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


def read_deferred_observations(
    result: Assignments, info: ResumeInfo, inputs: dict[str, str], by_wi: dict[str, list[RepositoryIdentity]]
) -> None:
    if info.status != "completed" or not info.launch_info.final_responses:
        return
    _, response = info.launch_info.final_responses[-1]
    if not response.startswith("公開完了\n") or len(response) > MAX_RECORD_BYTES:
        return
    lines = response.splitlines()
    try:
        offered = json.loads(inputs.get("延期adopt", "[]"))
        returned = json.loads(evidence_field(lines, "反映後の観測だけが残るAWI") or "{}")
    except ValueError:
        return
    if (
        not isinstance(offered, list)
        or not isinstance(returned, dict)
        or not isinstance(target := returned.get("対象"), str)
        or not isinstance(observations := returned.get("AWI"), list)
    ):
        return
    names = {row["awi"] for row in offered if isinstance(row, dict) and isinstance(row.get("awi"), str)}
    accepted = {name for name in observations if isinstance(name, str) and DATED_NAME.fullmatch(name)} & names
    cwd = pathlib.Path(info.cwd)
    if not cwd.is_absolute():
        return
    cwd = cwd.resolve()
    common = cache(publication_common)
    for name in accepted:
        possible = [(path, directory) for path, directory, key in by_wi.get(name, ()) if key == target]
        if len(possible) == 1 and (cwd == possible[0][0] or common(cwd) == possible[0][1]):
            result.observation_only.add((target, name))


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


def integrated_receipt(lines: list[str], cwd: pathlib.Path) -> tuple[str, frozenset[str]] | None:
    if lines[:1] != ["統合完了"]:
        return None
    short = evidence_field(lines, "統合後のHEAD", bullet=False)
    adopted = evidence_field(lines, "adoptしたWI", bullet=False)
    deferred = evidence_field(lines, "adoptを延期したAWIとcommit", bullet=False)
    if not short or not re.fullmatch(r"[0-9a-f]{7,64}", short) or adopted is None or deferred is None:
        return None
    pending = json.loads(deferred)
    if not isinstance(pending, list):
        return None
    names = {name.strip() for name in adopted.split(",") if DATED_NAME.fullmatch(name.strip())}
    names.update(
        row["awi"]
        for row in pending
        if isinstance(row, dict) and isinstance(row.get("awi"), str) and DATED_NAME.fullmatch(row["awi"])
    )
    if not names:
        return None
    result = git.run(
        ["rev-parse", "--verify", f"{short}^{{commit}}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=2.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    head = result.stdout.strip()
    if result.returncode != 0 or not OID.fullmatch(head):
        return None
    return head, frozenset(names)


def read_receipt(
    record: dict, session: str, current: SessionResolution, root: pathlib.Path, wanted: frozenset[str]
) -> frozenset[str]:
    raw = record.get("progress_receipt")
    bindings = raw.get("wis") if isinstance(raw, dict) else None
    if not isinstance(bindings, dict):
        return frozenset()
    by_source: dict[str, set[str]] = {}
    for name in wanted:
        if isinstance(path := bindings.get(name), str):
            by_source.setdefault(path, set()).add(name)
    names: set[str] = set()
    for path, expected in by_source.items():
        received: frozenset[str] = checked(
            partial(_wait_receipt_names, pathlib.Path(path), session, current, root), frozenset()
        )
        names.update(received & expected)
    return frozenset(names)


def _upstream(worktree: pathlib.Path, branch: str) -> str | None:
    reference = f"refs/heads/{branch}"
    result = git.run(
        ["for-each-ref", "--format=%(refname) %(upstream)", "--", reference],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=2.0,
        recover_stale_lock=False,
    )
    if result.returncode:
        return None
    for line in result.stdout.splitlines():
        name, _, remote = line.partition(" ")
        if name == reference and remote.startswith("refs/remotes/"):
            return remote
    return None


def awaiting_push(scope: RepositorySnapshot, assigned: Assignments, names: frozenset[str]) -> tuple[str, ...]:
    needs_push = []
    upstream = cache(_upstream)
    contains = cache(_published)
    for wi in sorted(names):
        if (location := assigned.integrations.get((scope.repository.key, wi))) is None:
            continue
        head, branch = location
        worktree = scope.repository.worktree
        remote = checked(partial(upstream, worktree, branch), None)
        publication = checked(partial(contains, worktree, head, remote), "unknown")
        if publication == "not_covered":
            needs_push.append(wi)
    return tuple(needs_push)


def _last_commit(worktree: pathlib.Path, now: float) -> float | None:
    result = git.run(
        ["log", "-1", "--format=%ct", "HEAD", "--"],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=2.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    value = result.stdout.strip()
    if result.returncode or not value.isdecimal():
        return None
    stamp = float(value)
    return stamp if stamp <= now else None


def worktree_activity(assigned: Assignments) -> dict[tuple[str, str], bool]:
    import psutil  # pylint: disable=import-outside-toplevel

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


def reflection(
    scope: RepositorySnapshot, text: str, now: float, ancestry: Callable[[pathlib.Path, str, str], Publication]
) -> Reflection:
    from agent_toolkit._atk.wi import observation_record  # pylint: disable=import-outside-toplevel

    lines = observation_record.latest_lines(text) or ()
    waiting = evidence_field(lines, "観測待機")
    wait_until = checked(partial(read_timestamp, evidence_field(lines, "観測できる最も早い時刻"), now, future=True), None)
    if wait_until is not None and wait_until > now:
        return None, True, None
    waiting_flag = False if waiting == "なし" else None
    raw = evidence_field(lines, "観測先への反映")
    if raw is None:
        return None, waiting_flag, None
    evidence = json.loads(raw)
    if not isinstance(evidence, dict) or not all(
        isinstance(evidence.get(field), str) and evidence[field].strip() for field in ("環境", "結果")
    ):
        return None, waiting_flag, None
    if evidence.get("対象") != scope.repository.key or evidence["環境"] != evidence_field(lines, "観測環境"):
        return None, waiting_flag, None
    published = evidence.get("公開HEAD")
    integrated = evidence_field(lines, "実装commit")
    if (
        not isinstance(published, str)
        or not OID.fullmatch(published)
        or not integrated
        or not OID.fullmatch(integrated)
        or ancestry(scope.repository.worktree, integrated, published) != "published"
    ):
        return None, waiting_flag, None
    reflected_at = read_timestamp(evidence.get("反映確認時刻"), now)
    if reflected_at is None:
        return None, waiting_flag, None
    return True, waiting_flag, max(reflected_at, wait_until) if wait_until is not None else None


def read_reflections(scope: RepositorySnapshot, observations: frozenset[str], now: float) -> dict[str, Reflection]:
    ancestry = cache(_published)
    return {
        path.name: checked(partial(reflection, scope, body, now, ancestry), _UNKNOWN_REFLECTION)
        for path, _, body, _, _ in scope.entries
        if path.name in observations
    }
