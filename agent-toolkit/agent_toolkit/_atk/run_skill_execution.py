from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import json
import os
import pathlib
import shlex
import shutil
import socket
import sqlite3
import subprocess
import typing
import uuid

from agent_toolkit._atk import (
    claude_code_mode,
    claude_connection_plan,
    claude_release,
    codex_connection,
    config_resolution,
    run_skill_isolation,
    usage_limit_policy,
    usage_refresh,
)
from agent_toolkit._atk import claude_connection as _connection
from agent_toolkit._atk import orchestrator as _orchestrator
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.run_skill_progress import Progress
from agent_toolkit._common import antigravity_cli as _antigravity
from agent_toolkit._common import automated_prompt as _automated_prompt
from agent_toolkit._common import claude_connection as _claude_settings
from agent_toolkit._common import claude_usage_limit as _claude_usage_limit
from agent_toolkit._common import codex_usage_limit as _codex_usage_limit
from agent_toolkit._common import display_time as _display_time
from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import (
    mcp_environment,
    payg_spending,
    recorded_process,
    session_activity,
    session_record_paths,
    session_review,
    skill_modes,
    startup_features,
    weekly_work,
)
from agent_toolkit._common import process_tree as _process_tree
from agent_toolkit._common import session_registry as _registry
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import run_skill_batch
lazy from agent_toolkit._atk import run_skill_batch_observation as _batch_observation
lazy from agent_toolkit._atk import run_skill_state as _run_state
lazy from agent_toolkit._common import session_review_analysis

TIMEOUT_EXIT_CODE = 124
USAGE_LIMIT_PAUSE_EXIT_CODE = 86

_TITLE = "atk run-skill"
_CACHE_TTL_ENV = "CLAUDE_CODE_PROMPT_CACHE_TTL"
_RESUME_TASK = (
    "中断前の要求・作業契約と成果を確認し、同じ実行の最初の未完了工程から作業を続けてください。"
    "完了済みの操作はその結果を引き継いでください。"
)
_PATH_ACTION = (
    "定期実行の環境変数`PATH`へ`atk`・`claude`・`codex`の実行ファイルの場所を加える（crontabでは`PATH=...`の行を置く）。"
    "PATHに問題が無い場合は`atk config usage`で工程別の候補と利用許可を確認する"
)


StartObserver = typing.Callable[[str, dict[str, typing.Any]], None]


def _resume_prompt(*, batch: bool, batch_run_id: str | None) -> str:
    task = _RESUME_TASK
    if batch:
        task += (
            "準備済み対象の分析記録と、同じ実行IDの報告用UWIを確認してください。"
            "分析や報告が済んでいれば再利用し、不足している工程だけを続けてください。"
            "完了を報告する前に `atk run-script session-review-state -- finish` の成功を確認してください。"
        )
    return _automated_prompt.wrap(
        task,
        source=_automated_prompt.SOURCE_RUN_SKILL,
        kind=_automated_prompt.KIND_USAGE_LIMIT_RESUME,
        batch_run_id=batch_run_id,
    )


def build_goal(skill: str, skill_args: str | None) -> str:
    scope = skill_modes.invocation_scope(skill, skill_args)
    if (name := skill_modes.entry_work(skill)) is not None:
        work = skill_modes.invocation_scope(name, skill_args).removeprefix("agent-toolkit:")
        start = skill_modes.entry_launch(work, free_text=True)
    else:
        start = f"スキル`{skill}`を起動して始める（起動入力の`free_text`が空でなければ引数として渡す）。"
    return f"このセッションが担当するスキル`{scope}`の工程を完遂する（起動元が終了後に行う検収と確定は含まない）。{start}"


RESUME_GUIDE_LEAD = "報告用UWIの末尾に、このセッションを対話で再開する方法を"
_CONVERSATION_ENVS = {"codex": "CODEX_THREAD_ID", "agy": "ANTIGRAVITY_CONVERSATION_ID"}


def resume_guide(
    engine: str,
    session_id: str | None,
    work_dir: pathlib.Path,
    *,
    host: str | None = None,
    opus_available: bool | None = None,
    os_name: str = os.name,
) -> str:
    host = socket.gethostname() if host is None else host
    directory = f'"{work_dir}"' if os_name == "nt" else shlex.quote(str(work_dir))
    if engine == "claude":
        if opus_available is None:
            opus_available = shutil.which("opus") is not None
        command = f"cd {directory} && {'opus' if opus_available else 'claude'} --resume {session_id}"
        how = ""
    else:
        name = _CONVERSATION_ENVS.get(engine, "CODEX_THREAD_ID")
        resume = "agy --conversation" if engine == "agy" else "codex resume"
        command = f"cd {directory} && {resume} <セッションID>"
        how = f"（`<セッションID>`はシェルで読んだ環境変数`{name}`の値に置き換える）"
    return f"{RESUME_GUIDE_LEAD}「会話の再開（{host}）: `{command}`」の1行{how}だけで書く。"


def _predecessor_notice(engine: str, session_id: str | None) -> str:
    record = session_record_paths.find_session_record(session_id) if session_id is not None else None
    where = "、".join(f"`{path}`" for path in record.paths) if record is not None else "見つからない"
    return (
        f"この工程は{engine}のセッション`{session_id or '不明'}`が始めたが、途中で止まり同じ会話では続けられないため、"
        "あなたが引き継いだ。"
        f"前のセッションは終了している。セッション記録（{where}）と残っている成果物から進み具合を確かめ、残る作業だけを続ける。"
    )


def _select(
    record: _run_state.RunRecord | None,
    candidates: list[tuple[str, str, str]],
    env: dict[str, str],
    cwd: pathlib.Path,
    context: _orchestrator.ProbeContext,
) -> tuple[str, str, str, str | None, _claude_settings.Connection | None]:
    """Codexは会話の途中で接続先を替えられないため、再開では前の会話の接続を先に試す。
    従量課金で始めた会話だけは、サブスクリプションの枠が戻っていれば新しい会話で戻す。
    pyfltr: allow-comment(外部制約)
    """
    if record is not None and record.engine == "codex" and record.session_id is not None:
        previous = _previous_provider(record)
        subscription = codex_connection.subscription_provider_for(previous)
        if codex_connection.provider_kind(previous, subscription_provider=subscription) in {"subscription", "credits"}:
            with contextlib.suppress(_orchestrator.NoAvailableCandidateError):
                return _orchestrator.select_available_with_provider(
                    candidates, env, cwd, dataclasses.replace(context, codex_providers=(previous,), wait_for_limits=False)
                )
    return _orchestrator.select_available_with_provider(candidates, env, cwd, context)


def _previous_provider(record: _run_state.RunRecord) -> str:
    return record.codex_provider or codex_connection.SUBSCRIPTION_PROVIDER


def run_locked(
    args: argparse.Namespace,
    *,
    repo_root: pathlib.Path,
    candidates: list[tuple[str, str, str]],
    log: typing.TextIO,
    log_path: pathlib.Path,
    progress: Progress,
    wait_session: typing.Callable[..., int],
    clock: typing.Any,
) -> int:
    record = _run_state.load(args.run_id) if getattr(args, "resume_record", None) is not None else None
    resume_cli = record is not None and (not record.launch_deferred or record.session_id is not None)
    notes: pathlib.Path | None = getattr(args, "isolated_private_notes", None)
    if record is not None and record.isolated_private_notes != notes:
        raise ValueError(Check.DATA.explain("再開するrun-skillの隔離先が保存した指定と一致しない"))
    remaining = float(args.timeout)
    scope = skill_modes.invocation_scope(args.skill, args.args)
    requires_weekly_result = scope in weekly_work.REQUIRED_RESULT_SCOPES
    if record is not None:
        if record.status == "completed" and not requires_weekly_result:
            _outcome.report_success(f"既に完了した実行: {record.input.run_id}（ログ: {record.log_path}）")
            return 0
        if resume_cli and record.session_id is None:
            _outcome.report_failure("元のセッションIDが未記録", next_action=f"ログ{record.log_path}で起動の成否を確認する")
            return 2
        if record.executor is not None:
            failure = recorded_process.stop_recorded_executor(record.executor)
            if failure is not None:
                _outcome.report_failure(failure, next_action="記録した旧CLIの終了を確認して同じ実行を再開する")
                return 1
        remaining = (
            min(record.remaining, max(0.0, record.deadline - clock.time())) if record.deadline is not None else record.remaining
        )
        _run_state.RecordWriter(record).finish(remaining, completed=False)
        if remaining <= 0:
            _outcome.report_failure(
                "元の実行の時間予算が残っていない", next_action=f"ログ{record.log_path}で未完了作業を確認する"
            )
            return TIMEOUT_EXIT_CODE
    env = _orchestrator.child_env(drop=(_orchestrator.RESTART_SPEC_ENV,))
    run_id = getattr(args, "run_id", None) or ((_run_state.ISOLATED_ID_PREFIX if notes else "") + uuid.uuid4().hex)
    env[_run_state.RUN_ID_ENV] = run_id
    env[session_activity.LAUNCHER_PID_ENV] = str(os.getpid())
    if notes is not None:
        env.update(run_skill_isolation.child_environment(notes))
    if requires_weekly_result:
        args.run_id = run_id
    if getattr(args, "work_dir", None) is not None:
        env[session_review.TARGET_ENV] = args.target_repo
    if manifest := getattr(args, "batch_manifest", None):
        env[session_review.BATCH_ENV] = manifest
    env.pop(session_review.WEEKLY_SLOT_ENV, None)
    slot = getattr(args, "weekly_slot", None)
    if slot:
        env[session_review.WEEKLY_SLOT_ENV] = slot
    log_line(log, f"実行識別子: {run_id}")

    observe_start: StartObserver | None = getattr(args, "observe_start", None)

    def record_wait(candidate: str, usage_limit: _orchestrator.UsageLimitState, delay: float) -> None:
        log_line(log, f"利用上限の解除待ち: {candidate} {usage_limit.describe()}（{int(delay)}秒）")
        if observe_start is not None:
            observe_start(
                "usage_limit_wait",
                {
                    "candidate": candidate,
                    "limit_type": usage_limit.limit_type,
                    "resets_at": _display_time.format_display_time(usage_limit.resets_at),
                    "wait_seconds": int(delay),
                    "detail": usage_limit.describe(),
                    "log_path": str(log_path.resolve()),
                },
            )

    def notify(message: str, next_action: str | None) -> None:
        log_line(log, message if next_action is None else f"{message}（次の操作: {next_action}）")

    context = _orchestrator.ProbeContext(
        title=_TITLE,
        prompt=_automated_prompt.wrap(
            "応答できる場合はOKだけを返してください。",
            source=_automated_prompt.SOURCE_RUN_SKILL,
            kind=_automated_prompt.KIND_AVAILABILITY_PROBE,
        ),
        record_wait=record_wait,
        notify=notify,
        claude_connection=record.connection if record is not None else None,
        codex_credits_spent=getattr(args, "codex_credits_spent", False),
        validate_environment=run_skill_isolation.check_launch_environment if notes is not None else None,
    )
    if record is not None and record.engine == "claude" and getattr(args, "resume_usage_limited", False):
        orchestrator, model, effort, provider, connection = record.engine, record.model, record.effort, None, record.connection
    else:
        try:
            orchestrator, model, effort, provider, connection = _select(
                record if resume_cli else None, candidates, env, repo_root, context
            )
        except _orchestrator.NoAvailableCandidateError as error:
            args.batch_failure = f"availability-{error.orchestrator}-{error.returncode}: {error.detail}"
            if context.codex_credits_spent:
                message = "APIクレジットを使い切り、ほかに続けられる接続がない"
                ways = ["入金する"]
                if error.detail:
                    message += f"（{error.orchestrator}: {error.detail}）"
                    ways.insert(0, "上の理由の解消（利用上限なら解除）を待つ")
                if not codex_connection.chatgpt_login(env):
                    ways.append("`codex login`でChatGPTにログインする")
                action = f"{'か、'.join(ways)}。その後、`atk run-skill --resume {run_id}`で続ける"
                log_line(log, f"終了状態: {message}（次の操作: {action}）")
                _outcome.report_failure(f"{message}（ログ: {log_path}）", next_action=action)
                return error.returncode or 1
            log_line(log, f"終了状態: 全てのモデル候補の可用性判定に失敗した（{error.orchestrator}: {error.detail}）")
            _outcome.report_failure(
                f"全てのモデル候補の可用性判定に失敗したため起動しなかった（ログ: {log_path}）",
                next_action=_PATH_ACTION,
            )
            return error.returncode or 1
    candidate = f"{orchestrator}:{model}/{effort}"
    log_line(log, f"採用した候補: {candidate}")
    if observe_start is not None:
        observe_start("launched", {"candidate": candidate, "log_path": str(log_path.resolve())})
    batch_run_id = run_id if manifest else None
    session_id: str | None = record.session_id if record is not None else None
    if (
        resume_cli
        and record is not None
        and orchestrator == record.engine == "codex"
        and provider != _previous_provider(record)
    ):
        log_line(log, "前の会話の接続を使えないため、新しい会話で引き継ぐ")
        args.predecessor = _predecessor_notice(orchestrator, session_id)
        session_id, resume_cli = None, False
    if orchestrator == "claude":
        session_id = session_id or str(uuid.uuid4())
    goal = _automated_prompt.wrap(
        build_goal(args.skill, args.args)
        + (resume_guide(orchestrator, session_id, repo_root) if skill_modes.entry_work(args.skill) == "intervene" else "")
        + getattr(args, "predecessor", ""),
        source=_automated_prompt.SOURCE_RUN_SKILL,
        kind=_automated_prompt.KIND_GOAL,
        batch_run_id=batch_run_id,
    )
    mode, free_text = skill_modes.split_mode(args.skill, args.args)
    env[mcp_environment.SESSION_START_INPUT_ENV] = json.dumps(
        {
            "source": "run-skill",
            "skill": args.skill,
            "mode": mode,
            "arguments": args.args,
            "free_text": free_text,
            "accepted_scopes": skill_modes.accepted_scopes(args.skill, args.args),
            "run_id": run_id,
            "target_repo": args.target_repo if getattr(args, "work_dir", None) is not None else None,
            "batch_manifest": manifest,
            **({"batch_analysis": str(session_review.batch_analysis_path(pathlib.Path(manifest)))} if manifest else {}),
        },
        ensure_ascii=False,
    )
    if record is not None:
        startup_input = record.input
        if manifest:
            startup_input = startup_input.model_copy(
                update={"batch_analysis": str(session_review.batch_analysis_path(pathlib.Path(manifest)))}
            )
        env[mcp_environment.SESSION_START_INPUT_ENV] = startup_input.model_dump_json(
            exclude_unset=True, exclude=None if manifest else {"batch_analysis"}
        )
    resume_prompt = _resume_prompt(batch=bool(manifest) and scope == session_review.BATCH_SCOPE, batch_run_id=batch_run_id)
    launch_prompt = resume_prompt if resume_cli else goal
    if orchestrator == "claude":
        # 数分で終わり要求の間隔も5分未満のため、単価の低い5分を選ぶ。
        # 前提の崩れは、要求間隔が5分を超えるか最初の要求の読み取りが減る形で`message.usage`に現れる。
        # pyfltr: allow-comment(判断の理由)
        env[_CACHE_TTL_ENV] = "5m"
        if getattr(args, "batch_manifest", None):
            env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
        else:
            env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = "0"
        progress.message(f"Claudeのセッション識別子: {session_id}")
        argv = [
            "claude",
            "-p",
            "--resume" if resume_cli else "--session-id",
            session_id,
            "--permission-mode",
            "auto",
            "--permission-prompts",
            "none",
            "--model",
            model,
            "--effort",
            effort,
            launch_prompt,
        ]
        argv[-1:-1] = ["--output-format", "stream-json", "--verbose"]
    elif orchestrator == "agy":
        argv = _antigravity.build_command(
            launch_prompt,
            model,
            effort,
            session_id,
            timeout=max(1, int(remaining)),
        )
    else:
        argv = [
            "codex",
            "exec",
            *(["resume"] if resume_cli else []),
            "--model",
            model,
            "-c",
            f"model_reasoning_effort={effort}",
            "--json",
            *([session_id] if session_id is not None else []),
            launch_prompt,
        ]
    log.flush()
    codex_home = _host_homes.codex_home(env)
    writer = _run_state.RecordWriter(
        _run_state.RunRecord.model_validate(
            {
                "input": _run_state.StartupInput.model_validate_json(env[mcp_environment.SESSION_START_INPUT_ENV]),
                "work_dir": repo_root,
                "log_path": log_path,
                "engine": orchestrator,
                "model": model,
                "effort": effort,
                "session_id": session_id,
                "connection": connection,
                "codex_provider": provider if orchestrator == "codex" else None,
                "remaining": remaining,
                "weekly_slot": slot,
                "isolated_private_notes": notes,
            }
        )
    )
    blocks: dict[str, claude_connection_plan.Block] = {}
    refused = False

    def hand_off() -> int | None:
        others = [item for item in candidates if item[0] != orchestrator]
        try:
            successor = _orchestrator.select_available(
                others, env, repo_root, dataclasses.replace(context, claude_connection=None, wait_for_limits=False)
            )
        except _orchestrator.NoAvailableCandidateError:
            return None
        log_line(log, f"利用上限のため別の候補へ引き継ぐ: {candidate} → {successor[0]}:{successor[1]}/{successor[2]}")
        return start_successor([successor])

    def start_successor(following: list[tuple[str, str, str]]) -> int:
        args.resume_record = None
        args.resume_usage_limited = False
        args.run_id = run_id
        args.timeout = remaining
        args.predecessor = _predecessor_notice(orchestrator, writer.record.session_id)
        return run_locked(
            args,
            repo_root=repo_root,
            candidates=following,
            log=log,
            log_path=log_path,
            progress=progress,
            wait_session=wait_session,
            clock=clock,
        )

    def resumed() -> None:
        if observe_start is not None:
            observe_start("resumed", {"candidate": candidate, "log_path": str(log_path.resolve())})

    def follow_codex_limit(usage_limit: _orchestrator.UsageLimitState, returncode: int) -> int | None:
        if provider is not None and codex_connection.prepaid(provider):
            log_line(log, "APIクレジットを使い切ったため、同じモデルをほかの接続の新しい会話で続ける")
            args.codex_credits_spent = True
            current = (orchestrator, model, effort)
            return start_successor([current, *(item for item in candidates if item != current)])
        for route in usage_limit_policy.routes(orchestrator, usage_limit.limit_type):
            if route == "candidate" and any(item[0] != orchestrator for item in candidates):
                if (exit_code := hand_off()) is not None:
                    return exit_code
            elif route == "wait":
                delay = usage_limit.delay_seconds(clock.time())
                record_wait(candidate, usage_limit, delay)
                clock.sleep(delay)
                resumed()
                return None
        _outcome.report_failure(
            f"Codexが利用上限（{usage_limit.limit_type or '不明'}）で異常終了し、引き継げる別の候補がない（ログ: {log_path}）",
            next_action=f"利用枠の画面で解除予定を確かめ、解除後に`atk run-skill --resume {run_id}`で再開する",
        )
        return returncode if returncode > 0 else 128 - returncode

    def payg_fits() -> bool:
        try:
            return config_resolution.payg_turn_fits("claude", model=model, role="orchestrate")
        except (OSError, ValueError, sqlite3.Error) as error:
            log_line(log, f"従量課金の残りを読めないため、従量課金を除いて続け方を選ぶ（{error}）")
            return False

    def other_candidate(now: float, retry_at: float) -> bool:
        return now >= retry_at and any(item[0] != orchestrator for item in candidates)

    def follow_claude_limit() -> int | None:
        nonlocal connection
        candidates_retry_at = 0.0
        announced = False
        while True:
            current = connection or _claude_settings.Connection("inherit")
            now = clock.time()
            order = _connection.candidates("orchestrate", env=env, cli=True).connections
            if all(item.kind != current.kind for item in order):
                order = (current, *order)
            decision = claude_connection_plan.decide(
                claude_connection_plan.Situation(
                    current.kind,
                    order,
                    blocks,
                    now,
                    payg_fits=payg_fits,
                    other_candidate=functools.partial(other_candidate, now, candidates_retry_at),
                )
            )
            match decision:
                case claude_connection_plan.Stay():
                    resumed()
                    return None
                case claude_connection_plan.Move(connection=following):
                    try:
                        selected = _orchestrator.select_available_with_provider(
                            [(orchestrator, model, effort)],
                            env,
                            repo_root,
                            dataclasses.replace(context, claude_connection=following, wait_for_limits=False),
                        )[4]
                        available = selected is not None and selected.kind == following.kind
                    except _orchestrator.NoAvailableCandidateError as error:
                        log_line(log, f"別の接続（{following.kind}）を使えない: {error.detail}")
                        available = False
                    if available:
                        connection = following
                        resumed()
                        return None
                    blocks[following.kind] = claude_connection_plan.refused(following.kind, "api_credits", now)
                case claude_connection_plan.HandOff():
                    if (exit_code := hand_off()) is not None:
                        return exit_code
                    candidates_retry_at = now + claude_connection_plan.PAYG_FAILED_SECONDS
                case claude_connection_plan.Wait(kind=kind, block=block):
                    assert block.retry_at is not None
                    if kind != current.kind:
                        connection = next(item for item in order if item.kind == kind)
                    delay = block.retry_at - now
                    if not announced and block.limit is not None:
                        record_wait(candidate, block.limit, delay)
                        announced = True
                    clock.sleep(min(delay, claude_connection_plan.CHECK_SECONDS))
                    if block.active(clock.time()) and claude_release.recovered(block, "orchestrate"):
                        blocks[kind] = dataclasses.replace(block, retry_at=clock.time())
                case claude_connection_plan.Fail():
                    _outcome.report_failure(
                        f"使えるClaudeの接続がない。試した接続: {claude_connection_plan.describe(blocks, now)}",
                        next_action=f"接続設定を確認して--resume {run_id}で再開する",
                    )
                    return 1

    while True:
        if refused:
            refused = False
            if (exit_code := follow_claude_limit()) is not None:
                return exit_code
        if notes is not None:
            run_skill_isolation.validate_queue(notes)
            if record is not None and _run_state.load(run_id).isolated_private_notes != notes:
                raise ValueError(Check.DATA.explain("再開するrun-skillの隔離先が保存した指定と一致しない"))
        try:
            if orchestrator == "claude" and connection is not None:
                connection = _connection.apply_current_settings(connection, role="orchestrate", env=env, cli=True)
            elif orchestrator == "codex" and codex_connection.outside_order(
                provider,
                "orchestrate",
                subscription_provider=codex_connection.subscription_provider_for(provider),
            ):
                raise ValueError(Check.AUTHORITY.explain(config_resolution.ALLOCATION_DENIAL))
        except ValueError as error:
            args.batch_failure = f"connection-{orchestrator}: {error}"
            log_line(log, f"終了状態: {orchestrator}の接続を使えないため起動しなかった（{error}）")
            _outcome.report_failure(str(error), next_action=for_error(error, known="設定画面で現在の接続と課金先を確認する"))
            return 1
        known_session = writer.record.session_id
        output = _SessionOutput(thread_id=known_session, unannounced_since=clock.time() if known_session is not None else None)

        def completed(current: _SessionOutput = output) -> bool:
            return (
                current.exit_code == 0
                and current.usage_limit is None
                and not getattr(args, "batch_manifest", None)
                and not requires_weekly_result
            )

        with (
            usage_refresh.cli_activity(orchestrator),
            writer.running(
                remaining,
                connection,
                completed=completed,
            ),
            contextlib.ExitStack() as resources,
        ):
            launch_env = _orchestrator.session_env(env, orchestrator)
            launch_argv = argv
            if orchestrator == "codex" and provider:
                index = argv.index("--json")
                launch_argv = [*argv[:index], *codex_connection.provider_arguments(provider), *argv[index:]]
            if orchestrator == "claude" and connection is not None:
                launch_env = _connection.connection_environment(launch_env, connection)
                if notes is not None:
                    run_skill_isolation.check_launch_environment(env, launch_env)
                settings = _claude_settings.merge_settings(
                    None,
                    {
                        **_connection.connection_overrides(connection),
                        **claude_code_mode.settings_env(connection_kind=connection.kind),
                        _CACHE_TTL_ENV: env[_CACHE_TTL_ENV],
                    },
                    None,
                    force_file=True,
                    isolate_auth=connection.kind != "inherit",
                    isolation_keys=_connection.isolation_keys(connection),
                    cwd=repo_root,
                    startup_overrides=startup_features.CLAUDE_PLUGIN_SETTINGS,
                )
                if isinstance(settings, _claude_settings.SettingsFile):
                    resources.enter_context(settings)
                launch_argv = [*argv[:-1], "--settings", settings, argv[-1]]
            launch_guard = resources.enter_context(contextlib.ExitStack())
            if manifest and not launch_guard.enter_context(run_skill_batch.launch_access(pathlib.Path(manifest))):
                writer.defer_launch(session_id=writer.record.session_id if resume_cli else None)
                args.batch_launch_deferred = True
                message = "回収と重なったため振り返りの起動を保留した"
                action = f"回収の終了後に atk run-skill --resume {run_id} で再開する"
                log_line(log, f"{message}（次の操作: {action}）")
                _outcome.report_warning(message, next_action=action)
                return 1
            observation = None
            if manifest:
                batch_path = pathlib.Path(manifest)
                batch_writer = session_review.BatchWriter(batch_path)
                if getattr(args, "resume_usage_limited", False):
                    batch_writer.resume_usage_limited()
                session_review_analysis.ensure(batch_writer)
                if scope == session_review.BATCH_SCOPE:
                    with contextlib.suppress(OSError, ValueError, RuntimeError):
                        log.flush()
                        observation = _batch_observation.start(batch_path, log_path)
            try:
                payg_turn = _open_payg_turn(orchestrator, model, connection, provider, writer.record.session_id)
            except payg_spending.Refused as error:
                if orchestrator == "claude" and blocks:
                    log_line(log, f"従量課金では再開せず、残る続け方へ進む（{error}）")
                    refusal = claude_connection_plan.refused("payg", "payg_budget", clock.time(), text=str(error))
                    blocks["payg"] = refusal
                    refused = True
                    continue
                args.batch_failure = f"payg-{orchestrator}: {error}"
                log_line(log, f"終了状態: 従量課金では起動しない（{error}）")
                _outcome.report_failure(
                    f"{orchestrator}を従量課金で起動しない: {error}",
                    next_action="利用枠の画面で週予算と今週の使用額を確認し、他の許可された接続で再実行する",
                    check=Check.AUTHORITY,
                )
                return 1
            launched: list[bool] = []
            if payg_turn is not None:
                resources.callback(_settle_payg_turn, payg_turn, launched, writer)
            try:
                process = resources.enter_context(
                    _process_tree.process_scope(
                        launch_argv,
                        cwd=repo_root,
                        env=launch_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        close_streams=False,
                    )
                )
            except OSError as error:
                args.batch_failure = f"spawn-{orchestrator}: {error}"
                log_line(log, f"終了状態: {orchestrator}を起動できなかった（{error}）")
                _outcome.report_failure(
                    f"{orchestrator}を起動できなかった: {error}（ログ: {log_path}）", next_action=_PATH_ACTION
                )
                return 1
            launched.append(True)
            unread_streams = resources.enter_context(contextlib.ExitStack())
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    unread_streams.callback(stream.close)
            executor = _registry.ProcessIdentity.of(process.pid)
            if executor is None and process.poll() is None:
                raise ActionableError(
                    "起動したCLIのPID世代を保存できない", next_action="プロセス情報の参照権限を確認して同じ実行を再開する"
                )
            writer.attach(executor)
            output.on_thread_id = functools.partial(writer.set_session_id, executor=executor)
            if manifest:
                run_skill_batch.record_executor(args, process.pid)
            launch_guard.close()
            resume_cli = True
            allow_connection_switch = (
                orchestrator == "claude" and len(_connection.candidates("orchestrate", env=env, cli=True).connections) > 1
            )

            unread_streams.pop_all()
            output.exit_code = wait_session(
                process,
                orchestrator=orchestrator,
                timeout=remaining,
                log=log,
                log_path=log_path,
                progress=progress,
                output=output,
                codex_home=codex_home,
                run_id=run_id,
                scope=scope,
                executor=executor,
                allow_connection_switch=allow_connection_switch,
                **({"isolated_private_notes": notes} if notes is not None else {}),
            )
            if observation is not None:
                with contextlib.suppress(OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    _batch_observation.finish(
                        observation,
                        log,
                        log_path,
                        str(repo_root),
                        complete=output.exit_code == 0,
                        session_id=writer.record.session_id,
                    )
        remaining = writer.record.remaining
        code = output.exit_code
        assert code is not None
        if scope == session_review.META_SCOPE and output.report_missing:
            args.batch_failure = "report-save: 報告用UWIのローカル保存を確認できない"
        limit = output.paused_for_usage_limit
        if (
            limit is None
            and getattr(args, "resume_usage_limited", False)
            and output.usage_limit is not None
            and "wait" not in usage_limit_policy.routes(orchestrator, output.usage_limit.limit_type)
        ):
            limit = output.usage_limit
        if limit is not None:
            notice = f"Claude Codeの利用上限（{limit.limit_type}）を検出したが、元の実行の時間予算が残っていない"
            action = f"ログ{log_path}で未完了の作業を確認する"
            if remaining > 0:
                now = clock.time()
                args.batch_usage_resume_at = now + limit.delay_seconds(now)
                action = f"`atk run-skill --resume {run_id}`で再開する"
                notice = limit.describe()
            log_line(log, f"終了状態: {notice}")
            log_line(log, f"次の操作: {action}")
            _outcome.report_failure(notice, next_action=action)
            return USAGE_LIMIT_PAUSE_EXIT_CODE if remaining > 0 else TIMEOUT_EXIT_CODE
        if code == TIMEOUT_EXIT_CODE or output.usage_limit is None:
            return code
        if remaining <= 0:
            _outcome.report_failure("元の実行の時間予算が残っていない", next_action=f"ログ{log_path}で未完了作業を確認する")
            return TIMEOUT_EXIT_CODE
        usage_limit = output.usage_limit
        if notes is not None:
            record = _run_state.load(run_id)
            if record.isolated_private_notes != notes:
                raise ValueError(Check.DATA.explain("再開するrun-skillの隔離先が保存した指定と一致しない"))
        if isinstance(usage_limit, _claude_usage_limit.UsageLimitState):
            kind = "inherit" if connection is None else connection.kind
            blocks[kind] = claude_connection_plan.refused(kind, "usage_limit", clock.time(), limit=usage_limit)
            exit_code = follow_claude_limit()
        else:
            exit_code = follow_codex_limit(usage_limit, code)
        if exit_code is not None:
            return exit_code
        if orchestrator == "claude":
            assert session_id is not None
            argv = [
                "claude",
                "-p",
                "--resume",
                session_id,
                "--permission-mode",
                "auto",
                "--permission-prompts",
                "none",
                "--model",
                model,
                "--effort",
                effort,
                "--output-format",
                "stream-json",
                "--verbose",
                resume_prompt,
            ]
        elif orchestrator == "agy":
            assert output.thread_id is not None
            argv = _antigravity.build_command(resume_prompt, model, effort, output.thread_id, timeout=max(1, int(remaining)))
        else:
            assert output.thread_id is not None
            argv = [
                "codex",
                "exec",
                "resume",
                "--model",
                model,
                "-c",
                f"model_reasoning_effort={effort}",
                "--json",
                output.thread_id,
                resume_prompt,
            ]


@dataclasses.dataclass
class _SessionOutput:
    thread_id: str | None = None
    unannounced_since: float | None = None
    usage_limit: _orchestrator.UsageLimitState | None = None
    on_thread_id: typing.Callable[[str], None] | None = None
    exit_code: int | None = None
    report_missing: bool = False
    paused_for_usage_limit: _claude_usage_limit.UsageLimitState | None = None

    def receive(self, line: str) -> None:
        thread_id = _codex_usage_limit.thread_id_from_stream_lines((line,))
        if thread_id is not None:
            self.unannounced_since = None
        if thread_id is not None and thread_id != self.thread_id:
            self.thread_id = thread_id
            if self.on_thread_id is not None:
                self.on_thread_id(thread_id)
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        usage_refresh.record_claude_event(event.get("rate_limit_info"))
        if isinstance(report := event.get("usage_report"), dict):
            usage_refresh.record_claude_report(report)
        conversation = _antigravity.event_session_id(event)
        if conversation is not None and conversation != self.thread_id:
            self.thread_id = conversation
            if self.on_thread_id is not None:
                self.on_thread_id(conversation)
        state = _claude_usage_limit.from_event(event)
        if state is not None:
            self.usage_limit = state if state.status == "rejected" else None


def log_line(log: typing.TextIO, text: str) -> None:
    log.write(f"{redact_secrets(text)}\n")
    log.flush()


def _open_payg_turn(
    orchestrator: str,
    model: str | None,
    connection: _claude_settings.Connection | None,
    provider: str | None,
    session_id: str | None,
) -> payg_spending.Turn | None:
    if orchestrator == "claude":
        kind = connection.kind if connection is not None else None
    elif orchestrator == "codex" and provider:
        kind = codex_connection.provider_kind(provider, subscription_provider=None)
    else:
        kind = None
    if kind != "payg":
        payg_spending.default().leave(session_id)
        return None
    return config_resolution.open_payg_turn(
        orchestrator,
        launch=session_id or payg_spending.launch_id(),
        turn=uuid.uuid4().hex,
        model=model,
        role="orchestrate",
        session_id=session_id,
    )


def _settle_payg_turn(turn: payg_spending.Turn, launched: list[bool], writer: _run_state.RecordWriter) -> None:
    spending = payg_spending.default()
    if launched:
        spending.end(turn, "finished", session_id=writer.record.session_id)
    else:
        spending.end(turn, "launch_failed")
    spending.refresh(turn.engine)
