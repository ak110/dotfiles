from __future__ import annotations

import functools
import json
import time
from collections.abc import Callable

from agent_toolkit._atk import commit_ci
from agent_toolkit._atk.wait_ci_forge import (
    follow_target,
    gh_job_list,
    github_ci_configured,
    gitlab_ci_exclusion,
    glab_expand_pipelines,
    glab_job_list,
    glab_named_pipeline,
    glab_published_pipelines,
    parse_repository,
)
from agent_toolkit._atk.wait_ci_records import (
    _MAX_CONSECUTIVE_SNAPSHOT_FAILURES,
    _NEXT_ACTION_CI_EXCLUDED,
    _NEXT_ACTION_FOLLOW_DIVERGED,
    _NEXT_ACTION_NO_CI_CONFIG,
    _NEXT_ACTION_NO_RUNS,
    _NEXT_ACTION_REGISTRATION_PENDING,
    _NEXT_ACTION_SUCCESS,
    _NEXT_ACTION_TIMEOUT,
    EXIT_CI_EXCLUDED,
    EXIT_CI_FAILED,
    EXIT_GH_ERROR,
    EXIT_NO_CI_CONFIG,
    EXIT_NO_RUNS,
    EXIT_SUCCESS,
    EXIT_TIMEOUT,
    FollowTargetFn,
    JobListFn,
    JobRecord,
    RunListError,
    RunRecord,
    WaitRunListFn,
    emit_cancelled_jobs,
    emit_failures,
    emit_summary,
    failure_next_action,
    find_failures,
    finish,
    forge_error_next_action,
    logs_next_action,
    print_progress,
    report_new_failures,
    snapshot_completed,
)

type _WaitSnapshot = tuple[list[RunRecord], list[JobRecord], set[int], tuple[str, ...], tuple[str, ...]]


def _snapshot_jobs(runs: list[RunRecord], job_list_fn: JobListFn) -> list[JobRecord]:
    return [{**job, "runId": run["databaseId"]} for run in runs for job in job_list_fn(run)]


def _fetch_snapshot(
    sha: str,
    run_list_fn: WaitRunListFn,
    job_list_fn: JobListFn,
    expected_ids: set[int] | None = None,
    excluded_ids: frozenset[int] = frozenset(),
) -> _WaitSnapshot:
    discovery = commit_ci.as_discovery(run_list_fn(sha))
    superseded_ids = commit_ci.superseded_ids(discovery.runs)
    new_runs = [run for run in commit_ci.counted(discovery.runs) if run["databaseId"] not in excluded_ids]
    runs = new_runs if expected_ids is None else [run for run in new_runs if run["databaseId"] in expected_ids]
    return runs, _snapshot_jobs(runs, job_list_fn), superseded_ids, discovery.issues, discovery.pending_registration


def _fetch_follow_snapshot(
    follow_shas: set[str],
    run_list_fn: WaitRunListFn,
    job_list_fn: JobListFn,
    expected_ids: set[int] | None = None,
    excluded_ids: frozenset[int] = frozenset(),
) -> _WaitSnapshot:
    discoveries = [commit_ci.as_discovery(run_list_fn(follow_sha)) for follow_sha in sorted(follow_shas)]
    candidates = [run for discovery in discoveries for run in discovery.runs]
    superseded_ids = commit_ci.superseded_ids(candidates, later_commits=True)
    new_runs = [
        run
        for run in commit_ci.counted(candidates, later_commits=True)
        if run.get("headSha") in follow_shas and run["databaseId"] not in excluded_ids
    ]
    runs = new_runs if expected_ids is None else [run for run in new_runs if run["databaseId"] in expected_ids]
    return (
        runs,
        _snapshot_jobs(runs, job_list_fn),
        superseded_ids,
        tuple(issue for discovery in discoveries for issue in discovery.issues),
        tuple(pending for discovery in discoveries for pending in discovery.pending_registration),
    )


def all_cancelled(runs: list[RunRecord]) -> bool:
    return bool(runs) and all(commit_ci.run_state(run) is commit_ci.State.CANCELLED for run in runs)


def wait_for_completion(
    *,
    start: float,
    timeout: float,
    poll_interval: float,
    expected_ids: set[int],
    fetch_fn: Callable[[], _WaitSnapshot],
    select_fn: Callable[[list[RunRecord]], list[RunRecord]],
    forge: str,
    repository: str,
    sleep_fn: Callable[[float], None],
    now_fn: Callable[[], float],
    consecutive_failures: int,
    follow_mode: bool,
    follow_cancelled: bool,
    reported: set[str],
    save: Callable[[set[str]], None] | None,
) -> tuple[int, list[RunRecord], float]:
    while True:
        try:
            candidates, jobs, superseded_ids, issues, pending_registration = fetch_fn()
            issues += pending_registration
            expected_ids -= superseded_ids
        except RunListError as exc:
            consecutive_failures += 1
            elapsed = now_fn() - start
            prefix = "後続run取得失敗" if follow_mode else "run list error"
            print_progress(elapsed, f"{prefix} (attempt {consecutive_failures}): {exc}")
            if consecutive_failures >= _MAX_CONSECUTIVE_SNAPSHOT_FAILURES:
                return finish(EXIT_GH_ERROR, forge_error_next_action(repository, exc)), [], elapsed
            sleep_fn(poll_interval)
            continue
        elapsed = now_fn() - start
        if added := commit_ci.run_ids(candidates) - expected_ids:
            print_progress(elapsed, f"追加登録されたrunを待機対象へ追加（{len(added)}件）")
            expected_ids |= added
        runs = select_fn(candidates)
        if issues:
            consecutive_failures += 1
            print_progress(elapsed, f"run候補の取得が不完全（{len(runs)}件は監視）: {'; '.join(issues)}")
            early = report_new_failures(runs, jobs, forge, repository, reported, save)
            if early is not None:
                return early, runs, elapsed
            if elapsed >= timeout or consecutive_failures >= _MAX_CONSECUTIVE_SNAPSHOT_FAILURES:
                return finish(EXIT_GH_ERROR, forge_error_next_action(repository)), runs, elapsed
            sleep_fn(poll_interval)
            continue
        consecutive_failures = 0
        if len(runs) < len(expected_ids):
            noun = "期待後続run集合" if follow_mode else "期待run集合"
            print_progress(elapsed, f"{noun}の一部が取得結果から欠落（{len(runs)}/{len(expected_ids)}）")
            if elapsed >= timeout:
                emit_summary(runs)
                return finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT), runs, elapsed
            sleep_fn(poll_interval)
            continue
        early = report_new_failures(runs, jobs, forge, repository, reported, save)
        if early is not None:
            return early, runs, elapsed
        if snapshot_completed(runs, jobs):
            emit_summary(runs)
            failures = find_failures(runs, jobs)
            saved_logs = emit_failures(failures, forge)
            state = commit_ci.judge(runs)
            if state is commit_ci.State.SUCCESS:
                return finish(EXIT_SUCCESS, _NEXT_ACTION_SUCCESS), runs, elapsed

            only_cancelled = state is commit_ci.State.CANCELLED if follow_mode else all_cancelled(runs)
            if not only_cancelled or not follow_cancelled:
                emit_cancelled_jobs(runs, jobs, forge, repository)
            if not only_cancelled or (follow_mode and not follow_cancelled):
                failed_run = next(run for run in runs if commit_ci.run_state(run) is not commit_ci.State.SUCCESS)
                actions = logs_next_action(failures, saved_logs, repository, forge, known_jobs=failures)
                if not any(kind == "run" and record is failed_run for record, kind in failures) and not any(
                    kind == "job" and record.get("runId") == failed_run.get("databaseId") for record, kind in failures
                ):
                    actions.append(failure_next_action(failed_run, "run", repository, forge))
                return finish(EXIT_CI_FAILED, "。".join(actions)), runs, elapsed
            return EXIT_CI_FAILED, runs, elapsed
        if elapsed >= timeout:
            message = "後続run追跡タイムアウト" if follow_mode else f"タイムアウト（{timeout:.0f}秒経過）"
            print_progress(elapsed, message)
            emit_summary(runs)
            return finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT), runs, elapsed
        pending = [run.get("name", "?") for run in runs if run.get("status") != "completed"]
        if follow_mode:
            pending = pending or ["<未検出>"]
            print_progress(elapsed, f"後続run未完了: {', '.join(pending)}")
        else:
            print_progress(elapsed, f"未完了run: {', '.join(pending)}")
        sleep_fn(poll_interval)


def wait_for_ci(
    sha: str,
    timeout: float,
    poll_interval: float,
    registration_grace: float,
    follow_cancelled: bool,
    subprocess_timeout: float,
    *,
    repository: str,
    ref: str,
    baseline_ids: frozenset[int],
    forge: str = "github",
    pipeline_id: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.monotonic,
    run_list_fn: WaitRunListFn | None = None,
    job_list_fn: JobListFn | None = None,
    follow_target_fn: FollowTargetFn | None = None,
    reported_failures: frozenset[str] = frozenset(),
    save_failures: Callable[[set[str]], None] | None = None,
) -> int:
    use_default_fetchers = run_list_fn is None and job_list_fn is None
    if pipeline_id is not None:
        if forge != "gitlab" or type(pipeline_id) is not int or pipeline_id <= 0 or pipeline_id in baseline_ids:
            return finish(EXIT_GH_ERROR, "GitLabの今回の実行IDを指定し、baseline内の既存実行と区別する")
        run_list_fn = functools.partial(
            glab_named_pipeline, repository=repository, ref=ref, pipeline_id=pipeline_id, subprocess_timeout=subprocess_timeout
        )
        follow_cancelled = False
        registration_grace = 0
    elif run_list_fn is None:
        run_list_fn = commit_ci.run_list_fn(forge, repository, ref, subprocess_timeout)
    if job_list_fn is None:
        job_fetcher = glab_job_list if forge == "gitlab" else gh_job_list
        job_list_fn = functools.partial(job_fetcher, repository, subprocess_timeout=subprocess_timeout)
    follow_target_fn = follow_target_fn or (lambda base: follow_target(forge, repository, ref, base, subprocess_timeout))
    start = now_fn()
    if forge == "github" and use_default_fetchers and github_ci_configured(repository, sha, subprocess_timeout) is False:
        print_progress(0.0, "CI定義が無いため監視対象なし")
        return finish(EXIT_NO_CI_CONFIG, _NEXT_ACTION_NO_CI_CONFIG)
    if forge == "gitlab" and use_default_fetchers and pipeline_id is None:
        errors = gitlab_ci_exclusion(repository, sha, ref, subprocess_timeout)
        if errors is not None:
            try:
                listed = commit_ci.related(
                    glab_published_pipelines(repository, ref, sha, subprocess_timeout), forge, key="source"
                )
            except RunListError as exc:
                print_progress(0.0, f"GitLabの監視対象の照会に失敗: {exc}")
                return finish(EXIT_GH_ERROR, forge_error_next_action(repository, exc))
            if all(item["id"] in baseline_ids for item in listed):
                target = parse_repository(repository)
                project = f"{target.authority}/{target.project_path}" if target.hostname is not None else target.project_path
                print_progress(0.0, f"CI実行対象外: project={project}, commit={sha}, ref={ref}, errors={json.dumps(errors)}")
                return finish(EXIT_CI_EXCLUDED, _NEXT_ACTION_CI_EXCLUDED)

            def list_excluded_ref_pipelines(selected: str) -> list[RunRecord]:
                pipelines = glab_published_pipelines(repository, ref, selected, subprocess_timeout)
                roots = [item for item in commit_ci.related(pipelines, forge, key="source") if item["id"] not in baseline_ids]
                return glab_expand_pipelines(repository, roots, subprocess_timeout)

            run_list_fn = list_excluded_ref_pipelines
    runs: list[RunRecord] = []
    consecutive_failures = 0
    expected_ids: set[int] = set()
    reported = set(reported_failures)

    discovery_recovery = (
        "起動応答の実行IDと、指定したGitLabのプロジェクト・ref・完全SHAを照合し、同じ実行を再照会する"
        "。初回のIDを誤指定したと確認した場合だけ、元の記録を残し、新しい`--failure-record`か"
        "実行IDを固定する前に保存した`--baseline`で正しいIDの待機を始める"
        if pipeline_id is not None
        else forge_error_next_action(repository)
    )
    timeout_at = start + timeout
    registration_at = start + registration_grace

    while True:
        failure: RunListError | None = None
        pending_registration: tuple[str, ...] = ()
        try:
            runs, jobs, superseded_ids, issues, pending_registration = _fetch_snapshot(
                sha, run_list_fn, job_list_fn, excluded_ids=baseline_ids
            )
            expected_ids -= superseded_ids
            expected_ids |= commit_ci.run_ids(runs)
            early = report_new_failures(runs, jobs, forge, repository, reported, save_failures)
            if early is not None:
                return early
            if issues:
                raise RunListError("run候補の取得が不完全: " + "; ".join(issues))
            consecutive_failures = 0
        except RunListError as exc:
            consecutive_failures += 1
            failure = exc
            print_progress(now_fn() - start, f"run list error (attempt {consecutive_failures}): {exc}")
            if consecutive_failures >= _MAX_CONSECUTIVE_SNAPSHOT_FAILURES:
                return finish(EXIT_GH_ERROR, forge_error_next_action(repository, exc, fallback=discovery_recovery))
        current = now_fn()
        elapsed = current - start
        if pending_registration and failure is None:
            print_progress(elapsed, "登録の反映待ち: " + "; ".join(pending_registration))
            stop_at = min(timeout_at, registration_at)
            if current >= stop_at:
                if timeout_at < registration_at:
                    print_progress(elapsed, f"タイムアウト（登録猶予中に{timeout:.0f}秒経過）")
                    return finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT)
                return finish(EXIT_GH_ERROR, _NEXT_ACTION_REGISTRATION_PENDING)
            sleep_fn(min(poll_interval, stop_at - current))
            continue
        if elapsed >= registration_grace:
            if failure is not None:
                print_progress(elapsed, "CI実行一覧またはジョブ一覧の取得失敗により期待run集合を確定できないまま登録猶予が経過")
                return finish(EXIT_GH_ERROR, forge_error_next_action(repository, failure, fallback=discovery_recovery))
            if not expected_ids:
                print_progress(elapsed, f"run未登録のまま登録猶予{registration_grace:.0f}秒超過")
                return finish(EXIT_NO_RUNS, _NEXT_ACTION_NO_RUNS)
            print_progress(elapsed, f"期待run集合確定（{len(expected_ids)}件）")
            break
        if elapsed >= timeout:
            print_progress(elapsed, f"タイムアウト（登録猶予中に{timeout:.0f}秒経過）")
            return finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT)
        sleep_fn(min(poll_interval, max(1.0, registration_grace - elapsed)))

    result, expected_runs, elapsed = wait_for_completion(
        start=start,
        timeout=timeout,
        poll_interval=poll_interval,
        expected_ids=expected_ids,
        fetch_fn=lambda: _fetch_snapshot(sha, run_list_fn, job_list_fn, excluded_ids=baseline_ids),
        select_fn=lambda candidates: [run for run in candidates if run.get("databaseId") in expected_ids],
        forge=forge,
        repository=repository,
        sleep_fn=sleep_fn,
        now_fn=now_fn,
        consecutive_failures=consecutive_failures,
        follow_mode=False,
        follow_cancelled=follow_cancelled,
        reported=reported,
        save=save_failures,
    )
    if result != EXIT_CI_FAILED or not all_cancelled(expected_runs):
        return result
    if not follow_cancelled:
        return finish(
            result,
            "全runが取り消された。後続のpushで置き換えられた場合は`--follow-cancelled`を付けて再実行し、"
            "後続runの結果を確かめる。それ以外は取り消した主体と理由を確かめる",
        )
    print_progress(elapsed, f"全runがcancelled。push先{ref}の先端から{sha}の後続SHA集合を取得し追跡へ移行")
    return _follow_cancelled(
        sha,
        max(0.0, timeout - elapsed),
        poll_interval,
        registration_grace,
        sleep_fn=sleep_fn,
        now_fn=now_fn,
        run_list_fn=run_list_fn,
        job_list_fn=job_list_fn,
        follow_target_fn=follow_target_fn,
        forge=forge,
        repository=repository,
        excluded_ids=baseline_ids,
        reported=reported,
        save=save_failures,
    )


def _follow_cancelled(
    original_sha: str,
    remaining_timeout: float,
    poll_interval: float,
    registration_grace: float,
    *,
    sleep_fn: Callable[[float], None],
    now_fn: Callable[[], float],
    run_list_fn: WaitRunListFn,
    job_list_fn: JobListFn,
    follow_target_fn: FollowTargetFn,
    forge: str,
    repository: str,
    excluded_ids: frozenset[int],
    reported: set[str],
    save: Callable[[set[str]], None] | None,
) -> int:
    start = now_fn()
    timeout_at = start + remaining_timeout
    follow_shas: set[str] = set()
    expected_ids: set[int] = set()
    consecutive_failures = 0
    judged_shas: set[str] = set()
    grace_start: float | None = None
    while True:
        detected = False
        candidates: list[RunRecord] = []
        while True:
            failure: RunListError | None = None
            pending_registration: tuple[str, ...] = ()
            try:
                target = follow_target_fn(original_sha)
                if target.relation == "diverged":
                    print_progress(now_fn() - start, f"push先のブランチの先端が{original_sha}を祖先に持たない")
                    return finish(EXIT_GH_ERROR, _NEXT_ACTION_FOLLOW_DIVERGED)
                follow_shas.update(target.follow_shas)
                candidates, jobs, superseded_ids, issues, pending_registration = _fetch_follow_snapshot(
                    follow_shas,
                    run_list_fn,
                    job_list_fn,
                    excluded_ids=excluded_ids,
                )
                expected_ids.difference_update(superseded_ids)
                expected_ids.update(commit_ci.run_ids(candidates))
                early = report_new_failures(candidates, jobs, forge, repository, reported, save)
                if early is not None:
                    return early
                if issues:
                    raise RunListError("後続run候補の取得が不完全: " + "; ".join(issues))
                consecutive_failures = 0
            except RunListError as exc:
                consecutive_failures += 1
                failure = exc
                elapsed = now_fn() - start
                print_progress(elapsed, f"後続run取得失敗 (attempt {consecutive_failures}): {exc}")
                if consecutive_failures >= _MAX_CONSECUTIVE_SNAPSHOT_FAILURES:
                    return finish(EXIT_GH_ERROR, forge_error_next_action(repository, exc))
            elapsed = now_fn() - start
            if pending_registration and failure is None:
                print_progress(elapsed, "後続runの登録の反映待ち: " + "; ".join(pending_registration))
            if follow_shas != judged_shas and not detected:
                detected = True
                grace_start = now_fn()
                print_progress(elapsed, f"後続コミット検出（{len(follow_shas)}件）。登録猶予{registration_grace:.0f}秒を開始")
            if pending_registration and failure is None and grace_start is not None:
                current = now_fn()
                registration_at = grace_start + registration_grace
                stop_at = min(timeout_at, registration_at)
                if current >= stop_at:
                    if timeout_at < registration_at:
                        print_progress(current - start, "後続runの登録反映待ちタイムアウト")
                        return finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT)
                    return finish(EXIT_GH_ERROR, _NEXT_ACTION_REGISTRATION_PENDING)
                sleep_fn(min(poll_interval, stop_at - current))
                continue
            if grace_start is not None and (now_fn() - grace_start) >= registration_grace:
                if failure is not None:
                    print_progress(elapsed, "後続run取得失敗により期待run集合を確定できないまま登録猶予が経過")
                    return finish(EXIT_GH_ERROR, forge_error_next_action(repository, failure))
                print_progress(elapsed, f"後続run集合確定（SHA{len(follow_shas)}件・run{len(expected_ids)}件）")
                break
            if elapsed >= remaining_timeout:
                if not follow_shas:
                    print_progress(elapsed, "後続コミット未検出のままタイムアウト")
                    return finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT)
                break
            sleep_fn(poll_interval)

        may_continue = follow_shas != judged_shas or any(run.get("status") != "completed" for run in candidates)
        judged_shas = set(follow_shas)
        result, runs, _ = wait_for_completion(
            start=start,
            timeout=remaining_timeout,
            poll_interval=poll_interval,
            expected_ids=expected_ids,
            fetch_fn=lambda: _fetch_follow_snapshot(
                follow_shas,
                run_list_fn,
                job_list_fn,
                excluded_ids=excluded_ids,
            ),
            select_fn=lambda candidates: [
                run for run in candidates if run.get("headSha") in follow_shas and run.get("databaseId") in expected_ids
            ],
            forge=forge,
            repository=repository,
            sleep_fn=sleep_fn,
            now_fn=now_fn,
            consecutive_failures=consecutive_failures,
            follow_mode=True,
            follow_cancelled=may_continue,
            reported=reported,
            save=save,
        )
        if not may_continue or result != EXIT_CI_FAILED or commit_ci.judge(runs) is not commit_ci.State.CANCELLED:
            return result
        grace_start = now_fn()
        print_progress(
            grace_start - start, f"後続runも取り消された。置き換えたcommitを登録猶予{registration_grace:.0f}秒の間確かめる"
        )
