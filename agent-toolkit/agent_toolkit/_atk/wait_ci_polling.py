"""CI実行の登録、完了と取り消し後の後続実行を待機する。"""

from __future__ import annotations

import functools
import json
import time
from collections.abc import Callable

from agent_toolkit._atk.wait_ci_forge import (
    _follow_target,
    _gh_job_list,
    _github_ci_configured,
    _gitlab_ci_exclusion,
    _glab_expand_pipelines,
    _glab_job_list,
    _glab_named_pipeline,
    _glab_published_pipelines,
    _parse_repository,
    _waiting_run_list_fn,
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
    RunDiscovery,
    RunListError,
    RunRecord,
    WaitRunListFn,
    _all_completed,
    _emit_cancelled_jobs,
    _emit_failures,
    _emit_summary,
    _failure_next_action,
    _failures,
    _finish,
    _forge_error_next_action,
    _logs_next_action,
    _print,
    _report_new_failures,
    _snapshot_completed,
)

type _WaitSnapshot = tuple[list[RunRecord], list[JobRecord], set[int], tuple[str, ...], tuple[str, ...]]


def _snapshot_jobs(runs: list[RunRecord], job_list_fn: JobListFn) -> list[JobRecord]:
    return [{**job, "runId": run["databaseId"]} for run in runs for job in job_list_fn(run)]


def _discover(result: list[RunRecord] | RunDiscovery) -> RunDiscovery:
    return result if isinstance(result, RunDiscovery) else RunDiscovery(result)


def _fetch_snapshot(
    sha: str,
    run_list_fn: WaitRunListFn,
    job_list_fn: JobListFn,
    expected_ids: set[int] | None = None,
    excluded_ids: frozenset[int] = frozenset(),
) -> _WaitSnapshot:
    discovery = _discover(run_list_fn(sha))
    candidates = discovery.runs
    _run_ids(candidates)
    superseded_ids = _superseded_cancelled_ids(candidates)
    new_runs = [
        run for run in candidates if run["databaseId"] not in excluded_ids and not _is_excluded_run(run, superseded_ids)
    ]
    runs = new_runs if expected_ids is None else [run for run in new_runs if run["databaseId"] in expected_ids]
    return runs, _snapshot_jobs(runs, job_list_fn), superseded_ids, discovery.issues, discovery.pending_registration


def _fetch_follow_snapshot(
    follow_shas: set[str],
    run_list_fn: WaitRunListFn,
    job_list_fn: JobListFn,
    expected_ids: set[int] | None = None,
    excluded_ids: frozenset[int] = frozenset(),
) -> _WaitSnapshot:
    discoveries = [_discover(run_list_fn(follow_sha)) for follow_sha in sorted(follow_shas)]
    candidates = [run for discovery in discoveries for run in discovery.runs]
    _run_ids(candidates)
    superseded_ids = _superseded_cancelled_ids(candidates) | _replaced_by_later_commit_ids(candidates)
    new_runs = [
        run
        for run in candidates
        if run.get("headSha") in follow_shas
        and run["databaseId"] not in excluded_ids
        and not _is_excluded_run(run, superseded_ids)
    ]
    runs = new_runs if expected_ids is None else [run for run in new_runs if run["databaseId"] in expected_ids]
    return (
        runs,
        _snapshot_jobs(runs, job_list_fn),
        superseded_ids,
        tuple(issue for discovery in discoveries for issue in discovery.issues),
        tuple(pending for discovery in discoveries for pending in discovery.pending_registration),
    )


def _is_excluded_run(run: RunRecord, superseded_ids: set[int]) -> bool:
    return _is_dynamic_dependabot_run(run) or run["databaseId"] in superseded_ids


def _is_dynamic_dependabot_run(run: RunRecord) -> bool:
    return run.get("event") == "dynamic" and run.get("workflowName") == "Dependabot Updates"


def _supersede_key(run: RunRecord) -> tuple[str, str] | None:
    workflow_name = run.get("workflowName")
    head_sha = run.get("headSha")
    if not isinstance(workflow_name, str) or not workflow_name:
        return None
    if not isinstance(head_sha, str) or not head_sha:
        return None
    return workflow_name, head_sha


def _superseded_cancelled_ids(runs: list[RunRecord]) -> set[int]:
    """後続runへ置き換えられて打ち切られたrunの識別子を返す。

    GitHubは同じworkflow・同じcommitへ複数のrunを登録することがあり、
    workflowの`concurrency`設定により先に登録されたrunが`cancelled`で打ち切られる。
    打ち切られたrunは対象commitのCIの成否を表さないため、全件一致で完了を判定する集合から除く。
    判定は同じキーでより大きい`databaseId`のrunが存在することとする。GitHubの`databaseId`は
    登録順に増加するため、登録時刻を別途取得せずに先行・後続を決められる。
    呼び出し元が先に`_run_ids`で識別子を検証するため、ここでは型を再確認しない。
    """
    latest_ids: dict[tuple[str, str], int] = {}
    for run in runs:
        key = _supersede_key(run)
        if key is not None:
            latest_ids[key] = max(latest_ids.get(key, run["databaseId"]), run["databaseId"])
    superseded: set[int] = set()
    for run in runs:
        key = _supersede_key(run)
        if key is not None and run.get("conclusion") == "cancelled" and run["databaseId"] < latest_ids[key]:
            superseded.add(run["databaseId"])
    return superseded


def _replaced_by_later_commit_ids(runs: list[RunRecord]) -> set[int]:
    """後続commitの同じ種類の実行に置き換えられて取り消された実行の識別子を返す。  pyfltr: allow-comment

    同じ種類は、GitHubではworkflow名と起動契機、GitLabでは親パイプラインの起動元の一致とする。
    GitLabの子パイプラインは起動元で親を区別できないため、取り消された親と一緒に外す。
    置き換えた実行がない取り消しと、確定した失敗は残す。
    """
    groups: dict[tuple[object, object], list[RunRecord]] = {}
    for run in runs:
        workflow_name = run.get("workflowName")
        if workflow_name or "downstreamPipelineIds" in run:
            groups.setdefault((workflow_name, run.get("event")), []).append(run)
    replaced: set[int] = set()
    for group in groups.values():
        latest = max(group, key=lambda run: run["databaseId"])
        for run in group:
            if run.get("conclusion") == "cancelled" and run.get("headSha") != latest.get("headSha"):
                replaced |= {run["databaseId"], *run.get("downstreamPipelineIds", ())}
    return {run["databaseId"] for run in runs if run["databaseId"] in replaced and run.get("conclusion") == "cancelled"}


def _run_ids(runs: list[RunRecord]) -> set[int]:
    """run一覧の整数ID集合を返し、不正なIDは取得失敗として扱う。"""
    identifiers: set[int] = set()
    for run in runs:
        run_id = run.get("databaseId")
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            raise RunListError(f"CI run databaseId is invalid: {run_id!r}")
        identifiers.add(run_id)
    return identifiers


def _all_success(runs: list[RunRecord]) -> bool:
    return _all_completed(runs) and all(r.get("conclusion") == "success" for r in runs)


def _all_cancelled(runs: list[RunRecord]) -> bool:
    return _all_completed(runs) and all(r.get("conclusion") == "cancelled" for r in runs)


def _cancelled_without_failure(runs: list[RunRecord]) -> bool:
    return (
        _all_completed(runs)
        and not _all_success(runs)
        and all(run.get("conclusion") in {"success", "cancelled"} for run in runs)
    )


def _wait_for_completion(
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
            _print(elapsed, f"{prefix} (attempt {consecutive_failures}): {exc}")
            if consecutive_failures >= _MAX_CONSECUTIVE_SNAPSHOT_FAILURES:
                return _finish(EXIT_GH_ERROR, _forge_error_next_action(repository, exc)), [], elapsed
            sleep_fn(poll_interval)
            continue
        elapsed = now_fn() - start
        if added := _run_ids(candidates) - expected_ids:
            _print(elapsed, f"追加登録されたrunを待機対象へ追加（{len(added)}件）")
            expected_ids |= added
        runs = select_fn(candidates)
        if issues:
            consecutive_failures += 1
            _print(elapsed, f"run候補の取得が不完全（{len(runs)}件は監視）: {'; '.join(issues)}")
            early = _report_new_failures(runs, jobs, forge, repository, reported, save)
            if early is not None:
                return early, runs, elapsed
            if elapsed >= timeout or consecutive_failures >= _MAX_CONSECUTIVE_SNAPSHOT_FAILURES:
                return _finish(EXIT_GH_ERROR, _forge_error_next_action(repository)), runs, elapsed
            sleep_fn(poll_interval)
            continue
        consecutive_failures = 0
        if len(runs) < len(expected_ids):
            noun = "期待後続run集合" if follow_mode else "期待run集合"
            _print(elapsed, f"{noun}の一部が取得結果から欠落（{len(runs)}/{len(expected_ids)}）")
            if elapsed >= timeout:
                _emit_summary(runs)
                return _finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT), runs, elapsed
            sleep_fn(poll_interval)
            continue
        early = _report_new_failures(runs, jobs, forge, repository, reported, save)
        if early is not None:
            return early, runs, elapsed
        if _snapshot_completed(runs, jobs):
            _emit_summary(runs)
            failures = _failures(runs, jobs, forge)
            saved_logs = _emit_failures(failures, forge)
            if _all_success(runs):
                return _finish(EXIT_SUCCESS, _NEXT_ACTION_SUCCESS), runs, elapsed

            only_cancelled = _cancelled_without_failure(runs) if follow_mode else _all_cancelled(runs)
            if not only_cancelled or not follow_cancelled:
                _emit_cancelled_jobs(runs, jobs, forge, repository)
            if not only_cancelled or (follow_mode and not follow_cancelled):
                failed_run = next(run for run in runs if run.get("conclusion") != "success")
                actions = _logs_next_action(failures, saved_logs, repository, forge, known_jobs=failures)
                if not any(kind == "run" and record is failed_run for record, kind in failures) and not any(
                    kind == "job" and record.get("runId") == failed_run.get("databaseId") for record, kind in failures
                ):
                    actions.append(_failure_next_action(failed_run, "run", repository, forge))
                return _finish(EXIT_CI_FAILED, "。".join(actions)), runs, elapsed
            return EXIT_CI_FAILED, runs, elapsed
        if elapsed >= timeout:
            message = "後続run追跡タイムアウト" if follow_mode else f"タイムアウト（{timeout:.0f}秒経過）"
            _print(elapsed, message)
            _emit_summary(runs)
            return _finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT), runs, elapsed
        pending = [run.get("name", "?") for run in runs if run.get("status") != "completed"]
        if follow_mode:
            pending = pending or ["<未検出>"]
            _print(elapsed, f"後続run未完了: {', '.join(pending)}")
        else:
            _print(elapsed, f"未完了run: {', '.join(pending)}")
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
    """未報告失敗と全体終了の早い方を待ち、部分結果6・成功0・失敗1を返す。 pyfltr: allow-comment

    - 毎pollでbaseline IDを除いたrun一覧とジョブ一覧を、通常は`_fetch_snapshot`、
      後続SHA追跡時は`_fetch_follow_snapshot`で不可分なスナップショットとして取得し、
      `_failures`が未報告の確定失敗を検出した時点で保存し、未終了が残ればEXIT_NEW_FAILUREを返す。
      再呼出では`reported_failures`を除いて待機し、全体終了では全失敗を出力する
    - 同じworkflow名・同じcommitでより後に登録されたrunに置き換えられて打ち切られたrunは、
      判定対象と期待run集合の双方から除く（`_superseded_cancelled_ids`）
    - 登録猶予期間全体でrun集合を継続収集し、期間末に1件以上あることを確認して完了待ちへ移る
    - 完了待ちフェーズでも対象shaのrunを毎pollで取り込み、猶予後に登録されたrunを期待集合へ加える
      （run一覧は対象shaで限定するため、猶予後のrunも同じcommitに対する実行である）
    - 期間末で0件ならEXIT_NO_RUNS
    - GitLabの実行IDを指定したら、その実行と子だけを待機する
    - GitLabで実行IDと取得関数を省く場合、確定した非生成と照会済みの監視対象不在の組でEXIT_CI_EXCLUDEDとする
    - run一覧・ジョブ一覧いずれかの取得失敗を含むスナップショット取得の連続失敗が閾値到達でEXIT_GH_ERROR
      （1回でも全取得成功したスナップショットで連続失敗カウンターをリセットする。
      登録猶予末・後続SHA登録猶予末は、猶予末に到達した回の取得失敗のみでも
      3回連続を待たず即時EXIT_GH_ERRORとする）
    - 早期失敗がなく期待run集合全runが`conclusion==success`のときのみEXIT_SUCCESS
    - `follow_cancelled=True`かつ全run cancelled時は、push先のブランチ（`ref`）の先端から求めた後続SHA上のrunで補完判定
      （手元にないpush先のcommitも後続として扱う）
    - push先のブランチの先端が対象SHAを祖先に持たない場合は待たずに`EXIT_GH_ERROR`
    - `forge`が`gitlab`のとき取得関数を指定しない場合の手段を`glab ci list --sha`・`glab api`へ切り替える
      （`run_list_fn`・`job_list_fn`を明示指定した場合、取得関数の選択には`forge`を参照しない）
    - `forge`は早期失敗の分類（`_failures`のforgeごとの判定）には
      `run_list_fn`・`job_list_fn`の明示指定有無によらず常に使う
    """
    use_default_fetchers = run_list_fn is None and job_list_fn is None
    if pipeline_id is not None:
        if forge != "gitlab" or type(pipeline_id) is not int or pipeline_id <= 0 or pipeline_id in baseline_ids:
            return _finish(EXIT_GH_ERROR, "GitLabの今回の実行IDを指定し、baseline内の既存実行と区別する")
        run_list_fn = functools.partial(
            _glab_named_pipeline, repository=repository, ref=ref, pipeline_id=pipeline_id, subprocess_timeout=subprocess_timeout
        )
        follow_cancelled = False
        registration_grace = 0
    elif run_list_fn is None:
        run_list_fn = _waiting_run_list_fn(forge, repository, ref, subprocess_timeout)
    if job_list_fn is None:
        job_fetcher = _glab_job_list if forge == "gitlab" else _gh_job_list
        job_list_fn = functools.partial(job_fetcher, repository, subprocess_timeout=subprocess_timeout)
    follow_target_fn = follow_target_fn or (lambda base: _follow_target(forge, repository, ref, base, subprocess_timeout))
    start = now_fn()
    if forge == "github" and use_default_fetchers and _github_ci_configured(repository, sha, subprocess_timeout) is False:
        _print(0.0, "CI定義が無いため監視対象なし")
        return _finish(EXIT_NO_CI_CONFIG, _NEXT_ACTION_NO_CI_CONFIG)
    if forge == "gitlab" and use_default_fetchers and pipeline_id is None:
        errors = _gitlab_ci_exclusion(repository, sha, ref, subprocess_timeout)
        if errors is not None:
            try:
                listed = _glab_published_pipelines(repository, ref, sha, subprocess_timeout)
            except RunListError as exc:
                _print(0.0, f"GitLabの監視対象の照会に失敗: {exc}")
                return _finish(EXIT_GH_ERROR, _forge_error_next_action(repository, exc))
            if all(item["id"] in baseline_ids for item in listed):
                target = _parse_repository(repository)
                project = f"{target.authority}/{target.project_path}" if target.hostname is not None else target.project_path
                _print(0.0, f"CI実行対象外: project={project}, commit={sha}, ref={ref}, errors={json.dumps(errors)}")
                return _finish(EXIT_CI_EXCLUDED, _NEXT_ACTION_CI_EXCLUDED)

            def list_excluded_ref_pipelines(selected: str) -> list[RunRecord]:
                pipelines = _glab_published_pipelines(repository, ref, selected, subprocess_timeout)
                roots = [item for item in pipelines if item["id"] not in baseline_ids]
                return _glab_expand_pipelines(repository, roots, subprocess_timeout)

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
        else _forge_error_next_action(repository)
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
            expected_ids |= _run_ids(runs)
            early = _report_new_failures(runs, jobs, forge, repository, reported, save_failures)
            if early is not None:
                return early
            if issues:
                raise RunListError("run候補の取得が不完全: " + "; ".join(issues))
            consecutive_failures = 0
        except RunListError as exc:
            consecutive_failures += 1
            failure = exc
            _print(now_fn() - start, f"run list error (attempt {consecutive_failures}): {exc}")
            if consecutive_failures >= _MAX_CONSECUTIVE_SNAPSHOT_FAILURES:
                return _finish(EXIT_GH_ERROR, _forge_error_next_action(repository, exc, fallback=discovery_recovery))
        current = now_fn()
        elapsed = current - start
        if pending_registration and failure is None:
            _print(elapsed, "登録の反映待ち: " + "; ".join(pending_registration))
            stop_at = min(timeout_at, registration_at)
            if current >= stop_at:
                if timeout_at < registration_at:
                    _print(elapsed, f"タイムアウト（登録猶予中に{timeout:.0f}秒経過）")
                    return _finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT)
                return _finish(EXIT_GH_ERROR, _NEXT_ACTION_REGISTRATION_PENDING)
            sleep_fn(min(poll_interval, stop_at - current))
            continue
        if elapsed >= registration_grace:
            if failure is not None:
                _print(elapsed, "CI実行一覧またはジョブ一覧の取得失敗により期待run集合を確定できないまま登録猶予が経過")
                return _finish(EXIT_GH_ERROR, _forge_error_next_action(repository, failure, fallback=discovery_recovery))
            if not expected_ids:
                _print(elapsed, f"run未登録のまま登録猶予{registration_grace:.0f}秒超過")
                return _finish(EXIT_NO_RUNS, _NEXT_ACTION_NO_RUNS)
            _print(elapsed, f"期待run集合確定（{len(expected_ids)}件）")
            break
        if elapsed >= timeout:
            _print(elapsed, f"タイムアウト（登録猶予中に{timeout:.0f}秒経過）")
            return _finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT)
        sleep_fn(min(poll_interval, max(1.0, registration_grace - elapsed)))

    result, expected_runs, elapsed = _wait_for_completion(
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
    if result != EXIT_CI_FAILED or not _all_cancelled(expected_runs):
        return result
    if not follow_cancelled:
        return _finish(
            result,
            "全runが取り消された。後続のpushで置き換えられた場合は`--follow-cancelled`を付けて再実行し、"
            "後続runの結果を確かめる。それ以外は取り消した主体と理由を確かめる",
        )
    _print(elapsed, f"全runがcancelled。push先{ref}の先端から{sha}の後続SHA集合を取得し追跡へ移行")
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
    """全run cancelled時、push先のブランチの先端から求めた後続SHA集合を判定対象とする。

    - 先端が`<original_sha>`のままなら後続SHAが未生成として待機し、
      先端が`<original_sha>`を祖先に持たなくなったら待たずに`EXIT_GH_ERROR`を返す
    - 初回検出後は`registration_grace`秒の間
      `follow_target_fn(original_sha)`と各後続SHAの`run_list_fn`を再呼び出しして、
      追加後続SHAの登録・同一SHA上での複数workflowの段階的なrun登録の両方を収集する
      （単一run・単一SHAのみで即断せず取りこぼしを防ぐ）
    - 登録猶予終了後は収集済みrun ID集合（`expected_ids`）に属するrunのみを判定対象とし、
      主フェーズの`expected_ids`方式と同じ考え方で扱う
    - 後続のrunも後のcommitに置き換えられて取り消されたら、置き換えたrunの結果で判定する。
      置き換えたrunが見つからなければ、登録猶予の間、先端の照会と収集をやり直し、現れなければ失敗とする
    - 混在ケース（一部success/一部cancelled）は本処理の前提（全run cancelled）を満たさないため対象外  pyfltr: allow-comment
    """
    start = now_fn()
    timeout_at = start + remaining_timeout
    follow_shas: set[str] = set()
    expected_ids: set[int] = set()
    consecutive_failures = 0
    # 前の回で結果まで見た後続SHA。取り消しだけで終わった回の後は、これより新しいcommitを探す。  pyfltr: allow-comment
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
                    _print(now_fn() - start, f"push先のブランチの先端が{original_sha}を祖先に持たない")
                    return _finish(EXIT_GH_ERROR, _NEXT_ACTION_FOLLOW_DIVERGED)
                follow_shas.update(target.follow_shas)
                candidates, jobs, superseded_ids, issues, pending_registration = _fetch_follow_snapshot(
                    follow_shas,
                    run_list_fn,
                    job_list_fn,
                    excluded_ids=excluded_ids,
                )
                expected_ids.difference_update(superseded_ids)
                expected_ids.update(_run_ids(candidates))
                early = _report_new_failures(candidates, jobs, forge, repository, reported, save)
                if early is not None:
                    return early
                if issues:
                    raise RunListError("後続run候補の取得が不完全: " + "; ".join(issues))
                consecutive_failures = 0
            except RunListError as exc:
                consecutive_failures += 1
                failure = exc
                elapsed = now_fn() - start
                _print(elapsed, f"後続run取得失敗 (attempt {consecutive_failures}): {exc}")
                if consecutive_failures >= _MAX_CONSECUTIVE_SNAPSHOT_FAILURES:
                    return _finish(EXIT_GH_ERROR, _forge_error_next_action(repository, exc))
            elapsed = now_fn() - start
            if pending_registration and failure is None:
                _print(elapsed, "後続runの登録の反映待ち: " + "; ".join(pending_registration))
            if follow_shas != judged_shas and not detected:
                detected = True
                grace_start = now_fn()
                _print(elapsed, f"後続コミット検出（{len(follow_shas)}件）。登録猶予{registration_grace:.0f}秒を開始")
            if pending_registration and failure is None and grace_start is not None:
                current = now_fn()
                registration_at = grace_start + registration_grace
                stop_at = min(timeout_at, registration_at)
                if current >= stop_at:
                    if timeout_at < registration_at:
                        _print(current - start, "後続runの登録反映待ちタイムアウト")
                        return _finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT)
                    return _finish(EXIT_GH_ERROR, _NEXT_ACTION_REGISTRATION_PENDING)
                sleep_fn(min(poll_interval, stop_at - current))
                continue
            if grace_start is not None and (now_fn() - grace_start) >= registration_grace:
                if failure is not None:
                    _print(elapsed, "後続run取得失敗により期待run集合を確定できないまま登録猶予が経過")
                    return _finish(EXIT_GH_ERROR, _forge_error_next_action(repository, failure))
                _print(elapsed, f"後続run集合確定（SHA{len(follow_shas)}件・run{len(expected_ids)}件）")
                break
            if elapsed >= remaining_timeout:
                if not follow_shas:
                    _print(elapsed, "後続コミット未検出のままタイムアウト")
                    return _finish(EXIT_TIMEOUT, _NEXT_ACTION_TIMEOUT)
                break
            sleep_fn(poll_interval)

        may_continue = follow_shas != judged_shas or any(run.get("status") != "completed" for run in candidates)
        judged_shas = set(follow_shas)
        result, runs, _ = _wait_for_completion(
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
        if not may_continue or result != EXIT_CI_FAILED or not _cancelled_without_failure(runs):
            return result
        grace_start = now_fn()
        _print(grace_start - start, f"後続runも取り消された。置き換えたcommitを登録猶予{registration_grace:.0f}秒の間確かめる")
