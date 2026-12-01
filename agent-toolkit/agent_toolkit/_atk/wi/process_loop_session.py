import argparse
import contextlib
import functools
import itertools
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable

import psutil

from agent_toolkit._atk import claude_code_mode, managed_temp, usage_limit_policy, usage_refresh
from agent_toolkit._atk import claude_connection as _connection
from agent_toolkit._atk import codex_connection as _codex_connection
from agent_toolkit._atk import orchestrator as _orchestrator
from agent_toolkit._atk.wi import process_loop_compaction as _compaction
from agent_toolkit._atk.wi import process_loop_control as _control
from agent_toolkit._atk.wi import process_loop_env as _pl_env
from agent_toolkit._atk.wi import process_loop_identity as startup_identity
from agent_toolkit._atk.wi import process_loop_log as _process_loop_log
from agent_toolkit._atk.wi import process_loop_schedule as _schedule
from agent_toolkit._common import antigravity_cli, display_time, process_tree, service_distribution, skill_modes
from agent_toolkit._common import automated_prompt as _automated_prompt
from agent_toolkit._common import claude_connection as _claude_settings
from agent_toolkit._common import claude_usage_limit as _claude_usage_limit
from agent_toolkit._common import codex_usage_limit as _codex_usage_limit
from agent_toolkit._common import console_title as _console_title
from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import process_loop_session as _coordinator_identity
from agent_toolkit._common import session_record_paths as _record_paths
from agent_toolkit._common import session_registry as _registry
from agent_toolkit._common.next_action import recover_from_failure

_AVAILABILITY_PROBE_PROMPT = _automated_prompt.wrap(
    "応答できる場合はOKだけを返してください。",
    source=_automated_prompt.SOURCE_PROCESS_LOOP,
    kind=_automated_prompt.KIND_AVAILABILITY_PROBE,
)


class ClaudeUsageLimit(Exception):
    def __init__(self, session_id: str, limit: _claude_usage_limit.UsageLimitState | None = None) -> None:
        super().__init__(session_id)
        self.session_id = session_id
        self.limit = limit


def _with_schedule(body: str, schedule: bool) -> str:
    """起動コマンドが判定した次にやることを本文の末尾へ足し、その区間の起動で配送済みにする。  pyfltr: allow-comment"""
    notice = _schedule.take_for_launch() if schedule else ""
    return f"{body}\n\n{notice}" if notice else body


def build_process_loop_prompt(
    previous: str | None = None, handoff: tuple[str, pathlib.Path] | None = None, *, schedule: bool = False
) -> str:
    body = skill_modes.entry_launch("process-loop", free_text=False)
    if previous is not None:
        recovery: dict[str, object] = {"predecessor_session_id": previous}
        owner = handoff[0] if handoff is not None else None
        if previous != owner:
            older = list(
                itertools.takewhile(
                    lambda identifier: identifier != owner, _coordinator_identity.iter_rotation_predecessors(previous)
                )
            )
            if older:
                recovery["earlier_predecessors"] = older
        if handoff is not None:
            owner, path = handoff
            recovery.update(handoff_session_id=owner, handoff_file=str(path))
        body += (
            "\n\n統括の回復入力: " + json.dumps(recovery, ensure_ascii=False) + "\n"
            "前任の子を agents_server の transfer_ownership で引き取る。"
            "前任の会話は predecessor_session_id に渡す。個別に引き取るときは同じ呼び出しに session_id も加える。"
            "引き継ぎ記録を書いた会話や earlier_predecessors が直前の会話と異なる場合は、それらの子も引き取る。"
            "引き継ぎ記録がある場合は、そこから全体作業契約・選定原本の所在を得る。"
            "記録と実際の所有・状態を照合し、途中で止まった引き取り、結果・通知の回収、公開を未完了の段階から続ける。"
            "保存・送達済みの報告や、完了した選定・統合・公開を繰り返さない。"
        )
    return _automated_prompt.wrap(
        _with_schedule(body, schedule),
        source=_automated_prompt.SOURCE_PROCESS_LOOP,
        kind=_automated_prompt.KIND_GOAL,
    )


def resolve_orchestrator_specs() -> list[tuple[str, str, str]]:
    return _orchestrator.resolve_specs(rerun_action="process-loopを再起動する", model_type="cli")


def build_resume_prompt(*, schedule: bool = False) -> str:
    return _automated_prompt.wrap(
        _with_schedule(
            "圧縮後の復元通知がある場合は、それに従って作業契約と要約から状態を戻してください。"
            "保存済みの要求・認可・元の目的と成果を確認し、最初の未完了工程から続行してください。"
            "未達の目的を達成扱いに変えず、成功済みの操作は繰り返さないでください。",
            schedule,
        ),
        source=_automated_prompt.SOURCE_PROCESS_LOOP,
        kind="resume",
    )


def _record_usage_limit_wait(candidate: str, usage_limit: _orchestrator.UsageLimitState, delay: float) -> None:
    _process_loop_log.append(
        "usage_limit_wait",
        candidate=candidate,
        limit_type=usage_limit.limit_type or "",
        resets_at=usage_limit.resets_at_iso() or "",
        delay_seconds=int(delay),
    )


def select_available_orchestrator(
    candidates: list[tuple[str, str, str]],
    env: dict[str, str],
    cwd: pathlib.Path,
    *,
    resume_session_id: str | None = None,
) -> tuple[str, str, str, str | None, _connection.Connection | None]:
    """候補を先頭から事前に試し、最初に可用な3つ組とCodexのprovider IDを返す。全候補が失敗した場合は異常終了する。

    Codexの統括担当は使用順の先頭から利用可能なproviderを判定し、本起動と再開へ同じproviderを渡す。
    再開では保存したproviderを使い、その種別を使用順から外した場合だけ使用順の先頭の利用可能な候補へ移す。
    """
    info = _registry.resolve(resume_session_id).resume_info if resume_session_id else None
    if info is not None:
        if info.model is None or info.effort is None:
            raise ValueError("統括の再開に必要なモデル設定が無い。セッション登録を確認する")
        candidates = [(info.engine, info.model, info.effort)]
    selected = (
        _connection.Connection(info.claude_connection or _claude_settings.LEGACY_API_KIND, info.claude_api_env_file)
        if info is not None and (info.claude_api_env_file or info.claude_connection)
        else None
    )
    if info is not None and selected is None:
        selected = _connection.Connection("inherit")
    context = _orchestrator.ProbeContext(
        title="atk wi process-loop",
        prompt=_AVAILABILITY_PROBE_PROMPT,
        record_wait=_record_usage_limit_wait,
        claude_connection=selected,
        codex_providers=_codex_orchestrator_providers(candidates, env, info),
    )
    try:
        return _orchestrator.select_available_with_provider(candidates, env, cwd, context)
    except _orchestrator.NoAvailableCandidateError as error:
        _exit_abnormal_session(error.orchestrator, error.returncode, error.detail)
        raise AssertionError("到達不能") from error


def _codex_orchestrator_providers(
    candidates: list[tuple[str, str, str]], env: dict[str, str], info: _registry.ResumeInfo | None
) -> tuple[str, ...]:
    """Codexの統括担当で可用性を判定するprovider IDを順に返す。接続を管理しない環境では空を返す。"""
    if not any(engine == "codex" for engine, _, _ in candidates) or not _codex_connection.managed():
        return ()
    saved = info.codex_model_provider if info is not None and info.engine == "codex" else None
    if saved is not None and not _codex_connection.outside_order(
        saved, "orchestrator", subscription_provider=info.codex_subscription_provider if info is not None else None
    ):
        return (saved,)
    entries, diagnostics = _codex_connection.orchestrator_providers(env)
    for diagnostic in diagnostics:
        print(diagnostic, file=sys.stderr)
    if not entries:
        raise ValueError(
            "Codexの統括担当に使える接続がありません。"
            + "".join(f"{message}。" for message in diagnostics)
            + "`codex_credits_provider`・`codex_payg_provider`・`codex_payg_weekly_budget_usd`の設定を確認する"
        )
    return tuple(provider for _, provider in entries)


def _clear_rate_limit_request(env: dict[str, str], identifier: str) -> None:
    request = _host_homes.claude_config_dir(env) / "agent-toolkit-function-hooks" / f"rate-limit-{identifier}.txt"
    request.unlink(missing_ok=True)


def _build_session_argv(
    args: argparse.Namespace,
    prompt: str,
    env: dict[str, str],
    *,
    orchestrator: str,
    model: str,
    effort: str,
    resume_pending: bool,
    cwd: pathlib.Path,
    codex_provider: str | None = None,
    claude_connection: _connection.Connection | None = None,
) -> tuple[list[str], pathlib.Path | None, Callable[[_registry.PublicationState], None] | None]:
    env.pop(_pl_env.PROCESS_LOOP_SESSION_ID_ENV, None)
    env[_coordinator_identity.ONCE_ENV] = "1" if getattr(args, "once", False) else "0"

    env[_coordinator_identity.CLAIM_ENV] = uuid.uuid4().hex
    if orchestrator == "claude":
        if resume_pending and not args.resume:
            raise _next_action.ActionableError(
                "Claude Codeの巡回を再開するには会話IDが必要です。再開予約は保持します。\n"
                + _control.recent_session_diagnostic(),
                next_action="`atk wi process-loop resume <ID>` で予約し直して巡回を起動する",
            )
        info = _registry.resolve(args.resume).resume_info if resume_pending and args.resume else None
        if claude_connection is not None:
            connection = claude_connection
        elif info is not None:
            connection = _connection.Connection(
                info.claude_connection or (_claude_settings.LEGACY_API_KIND if info.claude_api_env_file else "inherit"),
                info.claude_api_env_file,
            )
        else:
            choices = _connection.candidates("orchestrator", env=env, cli=True)
            for diagnostic in choices.warnings:
                print(diagnostic, file=sys.stderr)
            connection = choices.require_first()
        connection = _connection.apply_current_settings(connection, role="orchestrator", env=env, cli=True)
        prepared = _connection.connection_environment(env, connection)
        # 対話起動は未承認の環境APIキーで確認画面を表示するため、helperから取得する。
        if connection.kind != "inherit":
            prepared.pop("ANTHROPIC_API_KEY", None)
        env.clear()
        env.update(prepared)
        overrides = _connection.connection_overrides(connection)
        if connection.kind != "inherit":
            overrides.pop("ANTHROPIC_API_KEY", None)
        hook_debug_log = _pl_env.create_hook_debug_log(env)
        argv = [
            "claude",
            "--debug=hooks",
            "--debug-file",
            str(hook_debug_log),
        ]
        if resume_pending:
            argv.extend(("--model", model, "--effort", effort))
            argv.append(f"--resume={args.resume}")
            if args.resume:
                env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = args.resume
            argv.append("--permission-mode=auto")
            if prompt:
                argv.append(prompt)
        else:
            session_id = str(uuid.uuid4())
            env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = session_id
            argv.extend(("--session-id", session_id))
            argv.extend(("--permission-mode=auto", "--model", model, "--effort", effort, prompt))
        if not resume_pending and (identifier := env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV)):
            _clear_rate_limit_request(env, identifier)
        settings = _claude_settings.merge_settings(
            _pl_env.dialog_timeout_settings(),
            {**overrides, **claude_code_mode.settings_env(connection_kind=connection.kind)},
            None,
            force_file=bool(connection.api_env_file),
            key_helper_command=_claude_settings.api_key_helper(connection.api_env_file) if connection.api_env_file else None,
            isolate_auth=connection.kind != "inherit",
            isolation_keys=_connection.isolation_keys(connection),
            cwd=cwd,
        )
        with contextlib.ExitStack() as settings_owner:
            if isinstance(settings, _claude_settings.SettingsFile):
                settings_owner.enter_context(settings)
            publish: Callable[[_registry.PublicationState], None] | None = None
            if identifier := env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV):
                publish_record = functools.partial(
                    _registry.publish,
                    identifier,
                    engine="claude",
                    cwd=str(cwd),
                    model=model,
                    effort=effort,
                    turn_seq=info.turn_seq + 1 if info is not None else 1,
                    model_type="cli",
                    claude_api_env_file=connection.api_env_file,
                    claude_connection=connection.kind,
                    claude_role="orchestrator",
                    processes=tuple(value for value in (_registry.owner_process(),) if value is not None),
                )

                def publish_state(state: _registry.PublicationState) -> None:
                    publish_record(state=state)

                if resume_pending:
                    publish = publish_state
                else:
                    publish_state(_registry.PublicationState.PENDING_RUNNING)
            argv[4:4] = ["--settings", settings]
            result = argv, hook_debug_log, publish
            settings_owner.pop_all()
            return result

    if orchestrator == "agy":
        argv = ["agy", "--model", model, "--effort", effort, "--mode", "auto"]
        if resume_pending and args.resume:
            argv.extend(("--conversation", args.resume))
            env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = args.resume
        elif resume_pending:
            raise ValueError("このengineには会話pickerがないため、再開IDを指定する")
        argv.extend(("-i", prompt))
        return argv, None, None

    argv = ["codex"]
    if resume_pending:
        argv.append("resume")
    # 共有daemonでは起動元の統括識別をhookが継承せず、終了操作も対話CLIを祖先から特定できない。
    argv.append("--no-daemon")
    argv.extend(("--model", model, "-c", f"model_reasoning_effort={effort}"))
    if codex_provider is not None:
        argv.extend(_codex_connection.provider_arguments(codex_provider))
    if resume_pending and args.resume:
        argv.append(args.resume)
        env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = args.resume
    if prompt:
        argv.append(prompt)
    return argv, None, None


_is_normal_session_exit = _orchestrator.is_normal_session_exit


def _exit_abnormal_session(orchestrator: str, returncode: int, detail: str = "") -> None:
    suffix = f" 原因: {detail}" if detail else ""
    _next_action.report(
        f"{orchestrator}がexit code {returncode}で異常終了しました。{suffix}",
        next_action=(
            "オーケストレーターのセッション記録（Claude Codeは`~/.claude/projects`配下、Codexは`~/.codex/sessions`配下）"
            "で原因を確認し、解消してからprocess-loopを再起動する。モデル候補の問題なら"
            "`atk config set orchestrate_engine <engine順>`か`atk config set <engine>_execute_model <モデル>`で候補を変える"
        ),
    )
    sys.exit(returncode)


def _run_process_session(
    args: argparse.Namespace,
    session_path: pathlib.Path,
    session_prompt: str,
    env: dict[str, str],
    *,
    orchestrator: str,
    model: str,
    effort: str,
    resume_pending: bool,
    on_session_finished: Callable[[bool], None],
    on_session_started: Callable[[str], None] | None,
    on_process_started: Callable[[_registry.ProcessIdentity], None] | None,
    on_residual: Callable[[process_tree.ReclaimError], None] | None = None,
    codex_provider: str | None = None,
    claude_connection: _connection.Connection | None = None,
) -> bool:
    original_env = env.copy()
    while True:
        try:
            return _run_selected_process_session(
                args,
                session_path,
                session_prompt
                + (
                    "\n単回実行: 処理可能な候補が無いか、今回の検収を終えた時点で atk agents-exit-session で終了する。"
                    if getattr(args, "once", False)
                    else ""
                ),
                env,
                orchestrator=orchestrator,
                model=model,
                effort=effort,
                resume_pending=resume_pending,
                on_session_finished=on_session_finished,
                on_session_started=on_session_started,
                on_process_started=on_process_started,
                on_residual=on_residual,
                codex_provider=codex_provider,
                claude_connection=claude_connection,
            )
        except ClaudeUsageLimit as limited:
            if limited.limit is None:
                _process_loop_log.append("session_usage_limit", session_id=limited.session_id)
            else:
                resets_at = limited.limit.resets_at_iso() or ""
                _process_loop_log.append(
                    "session_usage_limit", session_id=limited.session_id, limit_type="seven_day", resets_at=resets_at
                )
                print(
                    "Claude Codeの週間利用上限（seven_day）。"
                    f"解除予定: {display_time.format_display_time(limited.limit.resets_at)}。"
                    f"解除後は atk wi process-loop resume {limited.session_id} で再開を予約し、"
                    "巡回が停止中なら atk wi process-loop で起動してください。",
                    file=sys.stderr,
                )
            _, model, effort, _, claude_connection = select_available_orchestrator(
                [("claude", model, effort)],
                original_env,
                session_path,
                resume_session_id=limited.session_id,
            )
            args = argparse.Namespace(**vars(args))
            args.resume = limited.session_id
            args.resume_request_id = None
            resume_pending = True
            env.clear()
            env.update(original_env)
            session_prompt = _automated_prompt.wrap(
                "圧縮後の復元通知に従って作業契約と要約から状態を戻し、"
                "利用上限で中断した同じ会話の未完了作業を続行してください。"
                "未達の目的を達成扱いにせず、完了済みの操作は繰り返さないでください。",
                source=_automated_prompt.SOURCE_PROCESS_LOOP,
                kind="usage-limit-resume",
            )


def _run_selected_process_session(
    args: argparse.Namespace,
    session_path: pathlib.Path,
    session_prompt: str,
    env: dict[str, str],
    *,
    orchestrator: str,
    model: str,
    effort: str,
    resume_pending: bool,
    on_session_finished: Callable[[bool], None],
    on_session_started: Callable[[str], None] | None,
    on_process_started: Callable[[_registry.ProcessIdentity], None] | None,
    on_residual: Callable[[process_tree.ReclaimError], None] | None = None,
    codex_provider: str | None,
    claude_connection: _connection.Connection | None,
) -> bool:
    with (
        contextlib.ExitStack() as settings_owner,
        usage_refresh.cli_activity(
            orchestrator, model, effort, claude_connection.kind if claude_connection is not None else codex_provider
        ),
    ):
        session_argv, hook_debug_log, publish_resume = _build_session_argv(
            args,
            session_prompt,
            env,
            orchestrator=orchestrator,
            model=model,
            effort=effort,
            resume_pending=resume_pending,
            cwd=session_path,
            codex_provider=codex_provider,
            claude_connection=claude_connection,
        )
        for argument in session_argv:
            if isinstance(argument, _claude_settings.SettingsFile):
                settings_owner.enter_context(argument)
        if not resume_pending and (previous := getattr(args, "rotation_predecessor", None)):
            _coordinator_identity.prepare_rotation_launch(env, previous)
        return _run_started_process_session(
            session_path,
            env,
            session_argv=session_argv,
            hook_debug_log=hook_debug_log,
            orchestrator=orchestrator,
            model=model,
            effort=effort,
            on_session_finished=on_session_finished,
            on_session_started=on_session_started,
            on_process_started=on_process_started,
            on_residual=on_residual,
            codex_provider=codex_provider,
            resume_request_id=getattr(args, "resume_request_id", None),
            publish_resume=publish_resume,
            claude_connection=claude_connection,
        )


def _run_started_process_session(
    session_path: pathlib.Path,
    env: dict[str, str],
    *,
    session_argv: list[str],
    hook_debug_log: pathlib.Path | None,
    orchestrator: str,
    model: str,
    effort: str,
    on_session_finished: Callable[[bool], None],
    on_session_started: Callable[[str], None] | None,
    on_process_started: Callable[[_registry.ProcessIdentity], None] | None,
    on_residual: Callable[[process_tree.ReclaimError], None] | None = None,
    codex_provider: str | None = None,
    resume_request_id: str | None = None,
    publish_resume: Callable[[_registry.PublicationState], None] | None = None,
    claude_connection: _connection.Connection | None = None,
) -> bool:
    if hook_debug_log is not None:
        print(f"Claude hook診断ログ: {hook_debug_log}")
    _process_loop_log.append("session_start")
    session_started_at = time.monotonic()
    launch_env = _pl_env.session_env(env, orchestrator)
    if orchestrator == "claude":
        service_distribution.prepare_process_loop_mcp_environment(
            launch_env, session_path, root=pathlib.Path(__file__).resolve().parents[3]
        )
    else:
        launch_env.pop(service_distribution.PROCESS_LOOP_MCP_ROOT_ENV, None)
    if (
        on_session_started is not None
        and publish_resume is None
        and startup_identity.read(env) is None
        and (identifier := env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV))
    ):
        on_session_started(identifier)
    prepare_resume = None
    if publish_resume is not None and hook_debug_log is not None:
        identifier = env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV]
        resume_index = session_argv.index(f"--resume={identifier}")
        prepare_resume = functools.partial(
            _compaction.compact_before_resume, identifier, session_argv[:resume_index], launch_env, session_path, hook_debug_log
        )
    try:
        result = _run_cli_session(
            session_argv,
            launch_env,
            session_path,
            orchestrator=orchestrator,
            model=model,
            effort=effort,
            on_session_started=on_session_started,
            on_process_started=on_process_started,
            on_residual=on_residual,
            codex_provider=codex_provider,
            resume_request_id=resume_request_id,
            prepare_resume=prepare_resume,
            publish_resume=publish_resume,
            claude_connection=claude_connection,
        )
        if identifier := _coordinator_identity.claimed_process_loop_session_id(launch_env) or launch_env.get(
            _pl_env.PROCESS_LOOP_SESSION_ID_ENV
        ):
            env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = identifier
    except OSError as error:
        _process_loop_log.append("session_launch_failed", error=type(error).__name__, detail=str(error))
        raise
    except ClaudeUsageLimit as limited:
        _publish_session_result(limited.session_id, session_path, orchestrator, model, effort, completed=False)
        raise
    identifier = env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV)
    if identifier:
        _publish_session_result(identifier, session_path, orchestrator, model, effort, completed=result.returncode == 0)
    _pl_env.reset_console()
    _console_title.set_console_title("atk wi process-loop")
    _process_loop_log.append(
        "session_end",
        session_id=identifier,
        elapsed_sec=round(time.monotonic() - session_started_at, 3),
        returncode=result.returncode,
    )
    normal_exit = _is_normal_session_exit(orchestrator, result.returncode, platform=os.name)
    if orchestrator == "agy" and result.returncode == -signal.SIGTERM and _process_loop_log.pending_rotation(identifier, env):
        normal_exit = True
    _process_loop_log.append("session_classified", normal=normal_exit, returncode=result.returncode)
    on_session_finished(normal_exit)
    return normal_exit


def _publish_session_result(
    identifier: str, session_path: pathlib.Path, orchestrator: str, model: str, effort: str, *, completed: bool
) -> None:
    info = _registry.resolve(identifier).resume_info
    if info is not None:
        _registry.publish(
            identifier,
            state=_registry.PublicationState.RESULT_COMPLETED if completed else _registry.PublicationState.RESULT_INTERRUPTED,
            engine=orchestrator,
            cwd=str(session_path),
            model=model,
            effort=effort,
            model_type="cli",
            turn_seq=info.turn_seq,
            claude_api_env_file=info.claude_api_env_file,
            claude_connection=info.claude_connection,
            claude_role="orchestrator",
            codex_model_provider=info.codex_model_provider,
            codex_subscription_provider=info.codex_subscription_provider,
        )


def _attach_orchestrator_child(identifier: str, child: _registry.ProcessIdentity) -> None:
    resolution = _registry.resolve(identifier)
    info = resolution.resume_info
    owner = _registry.owner_process()
    if resolution.state is not _registry.Resolution.RUNNING or info is None or owner is None:
        return
    _registry.publish(
        identifier,
        state=_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=info.cwd,
        model=info.model,
        effort=info.effort,
        turn_seq=info.turn_seq,
        model_type="cli",
        claude_api_env_file=info.claude_api_env_file,
        claude_connection=info.claude_connection,
        claude_role="orchestrator",
        processes=(owner, child),
    )


def _stop_orchestrator(
    process: subprocess.Popen[bytes],
    *,
    context: str,
    on_residual: Callable[[process_tree.ReclaimError], None] | None,
    known: list[psutil.Process] | None = None,
    pins: process_tree.ProcessIdentityPins | None = None,
) -> None:
    failure = process_tree.stop_owned_process(process, context=context, known=known or (), pins=pins)
    if failure is None:
        return
    process_tree.log_residual(failure.residual, context=context)
    if on_residual is not None:
        on_residual(failure)
    raise failure


def _raise_claude_usage_limit(
    process: subprocess.Popen[bytes],
    env: dict[str, str],
    identifier: str | None,
    on_residual: Callable[[process_tree.ReclaimError], None] | None = None,
    *,
    known: list[psutil.Process],
    pins: process_tree.ProcessIdentityPins,
) -> None:
    if identifier is None:
        return
    request = _host_homes.claude_config_dir(env) / "agent-toolkit-function-hooks" / f"rate-limit-{identifier}.txt"
    try:
        limited = request.read_text(encoding="utf-8") == "requested"
    except FileNotFoundError:
        return
    if not limited:
        return
    _stop_orchestrator(
        process,
        context="process-loop usage-limit switch",
        on_residual=on_residual,
        known=known,
        pins=pins,
    )
    request.unlink(missing_ok=True)
    raise ClaudeUsageLimit(identifier)


def _unwaited_weekly_limit(
    connection: _connection.Connection, env: dict[str, str]
) -> _claude_usage_limit.UsageLimitState | None:
    if connection.kind not in {"subscription", "inherit"} or usage_limit_policy.should_wait("claude", "seven_day"):
        return None
    if connection.kind == "inherit" and any(
        env.get(key) for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
    ):
        return None
    try:
        windows = usage_refresh.refresh_claude(connection, env)
    except OSError, ValueError, subprocess.TimeoutExpired:
        return None
    now = time.time()
    for window in windows:
        if (
            window.window_id in {"weekly_all", "seven_day"}
            and window.scope == "all"
            and window.used_percent is not None
            and window.used_percent >= 100
            and window.resets_at is not None
            and window.resets_at > now
        ):
            return _claude_usage_limit.UsageLimitState("rejected", "seven_day", int(window.resets_at))
    return None


class _BackgroundCall[T]:
    """無出力の監視を止めないよう、戻らないおそれのある外部の照会を別スレッドで実行する。

    照会が戻らなくても監視の待機ループは進み、終了時にもスレッドの終了を待たない。
    照会の例外は`result`で呼び出し側へ送出する。  pyfltr: allow-comment
    """

    def __init__(self, function: Callable[..., T], *args: object) -> None:
        self._result: T | None = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, args=(function, *args), daemon=True)
        self._thread.start()

    def _run(self, function: Callable[..., T], *args: object) -> None:
        try:
            self._result = function(*args)
        except BaseException as error:  # pylint: disable=broad-exception-caught  # 呼び出し側のスレッドで送出し直す
            self._error = error

    def wait(self, timeout: float) -> bool:
        """最大`timeout`秒だけ終了を待ち、終了していれば真を返す。  pyfltr: allow-comment"""
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def result(self) -> T | None:
        if self._error is not None:
            raise self._error
        return self._result


def _refresh_schedule() -> None:
    try:
        _schedule.refresh(time.time())
    except Exception as error:  # noqa: BLE001  # 時機の判定の失敗で巡回を止めない
        _process_loop_log.append("schedule_refresh_failed", error=type(error).__name__, detail=str(error))


def _last_record_update(identifier: str | None, env: dict[str, str], started_at: float) -> float:
    record = (
        _record_paths.find_session_record(
            identifier,
            codex_home=_host_homes.codex_home(env),
            claude_home=_host_homes.claude_config_dir(env),
        )
        if identifier is not None
        else None
    )
    return max((path.stat().st_mtime for path in record.paths), default=started_at) if record else started_at


def _run_cli_session(
    argv: list[str],
    env: dict[str, str],
    cwd: pathlib.Path,
    *,
    orchestrator: str = "codex",
    model: str | None = None,
    effort: str | None = None,
    on_session_started: Callable[[str], None] | None = None,
    on_process_started: Callable[[_registry.ProcessIdentity], None] | None = None,
    on_residual: Callable[[process_tree.ReclaimError], None] | None = None,
    codex_provider: str | None = None,
    resume_request_id: str | None = None,
    prepare_resume: Callable[[], None] | None = None,
    publish_resume: Callable[[_registry.PublicationState], None] | None = None,
    claude_connection: _connection.Connection | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """既存のCLI待機で実行主体を保持し、上限停止と無出力停止を監視する。

    Codexの`codex_provider`は再開時に同じ接続を使うため、セッション記録へ保存する。
    """
    started_at = time.time()
    last_usage_check = time.monotonic()
    scheduled = env.get(_coordinator_identity.ONCE_ENV) != "1"
    next_refresh = last_usage_check + _schedule.EVALUATE_INTERVAL_SECONDS
    next_inspection = last_usage_check + _schedule.INSPECTION_INTERVAL_SECONDS
    # CI失敗の定期確認は巡回の開始直後にも行い、その後は点検と同じ周期で起動する。  # pyfltr: allow-comment
    next_alert_check = last_usage_check
    refresh_call: _BackgroundCall[None] | None = None
    usage_check: tuple[_BackgroundCall[_claude_usage_limit.UsageLimitState | None], float] | None = None
    rollout: pathlib.Path | None = None
    published: str | None = None
    # 時間上限なし: 長時間の子セッションの実行そのものであり、無出力の監視と中断は呼び出し側の待機ループが扱う。
    with contextlib.ExitStack() as resources, process_tree.ProcessIdentityPins() as pins:
        stream_reader = None
        stream_buffer = b""
        stdout = None
        stream_path: pathlib.Path | None = None
        streamed = (orchestrator == "codex" and "--json" in argv) or (orchestrator == "agy" and "-p" in argv)
        if streamed:
            stream_path = managed_temp.create_output_temp("process-loop-stream") / "stdout.jsonl"
            stdout = resources.enter_context(stream_path.open("wb"))
            stream_reader = resources.enter_context(stream_path.open("rb"))
            print(f"{orchestrator}の実行出力: {stream_path}", flush=True)

        def receive_identity() -> bool:
            nonlocal stream_buffer
            if stream_reader is None:
                return False
            chunk = stream_reader.read(64 * 1024)
            stream_buffer += chunk
            lines = stream_buffer.split(b"\n")
            stream_buffer = lines.pop()
            if not chunk and stream_buffer and process is not None and process.poll() is not None:
                lines.append(stream_buffer)
                stream_buffer = b""
            for raw in lines:
                line = raw.decode("utf-8", errors="replace")
                identifier = _codex_usage_limit.thread_id_from_stream_lines((line,)) if orchestrator == "codex" else None
                if orchestrator == "agy":
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    identifier = antigravity_cli.event_session_id(event) if isinstance(event, dict) else None
                if identifier is not None:
                    previous = env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV)
                    if previous is not None and previous != identifier:
                        raise ValueError("CLIが返した実会話IDが再開対象と一致しない")
                    env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = identifier
            return bool(chunk)

        process: subprocess.Popen[bytes] | None = None
        known: list[psutil.Process] = []
        try:
            with _control.resume_launch(resume_request_id):
                if prepare_resume is not None:
                    try:
                        prepare_resume()
                    except _compaction.CompactionFailed as error:
                        _process_loop_log.append(
                            "session_resume_without_compaction",
                            session_id=env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV],
                            detail=str(error),
                        )
                    _clear_rate_limit_request(env, env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV])
                with _process_loop_log.launch_instructions() as instructions:
                    if instructions:
                        argv = [*argv[:-1], f"{argv[-1]}\n\n追加指示:\n{instructions}"]
                    if publish_resume is not None:
                        publish_resume(_registry.PublicationState.PENDING_RUNNING)
                    try:
                        process = resources.enter_context(
                            subprocess.Popen(
                                argv,
                                env=env,
                                cwd=cwd,
                                stdout=stdout,
                                creationflags=_pl_env.session_creation_flags(orchestrator),
                            )
                        )
                    except OSError:
                        if publish_resume is not None:
                            publish_resume(_registry.PublicationState.RESULT_INTERRUPTED)
                        raise
            known = process_tree.collect_descendants(process.pid, pins=pins, include_root=True)
            identity = _registry.ProcessIdentity.of(process.pid)
            if identity is None:
                raise _next_action.ActionableError(
                    "統括CLIのPIDと起動時刻を取得できない",
                    next_action=recover_from_failure(
                        component="統括CLIの識別",
                        evidence="診断と実行元",
                        first_step="起動するCLIの実体を確認する",
                        retry="CLIを修復し、統括が未起動の場合だけ再試行する",
                    ),
                )
            if on_process_started is not None:
                on_process_started(identity)
            while True:
                for target in process_tree.collect_descendants(process.pid, pins=pins):
                    if target not in known:
                        known.append(target)
                receive_identity()
                captured = startup_identity.read(env)
                if captured is not None and captured.get("session_id"):
                    if captured.get("host") != orchestrator:
                        raise ValueError("SessionStartの実行engineが起動したCLIと一致しない")
                    env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = captured["session_id"]
                if (
                    orchestrator == "codex"
                    and not streamed
                    and rollout is None
                    and (captured is None or captured.get("session_id"))
                ):
                    known_session = env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV)
                    if known_session is not None:
                        record = _record_paths.find_session_record(known_session, codex_home=_host_homes.codex_home(env))
                        rollout = record.paths[0] if record and record.paths else None
                    else:
                        rollout = _codex_usage_limit.find_session_rollout(
                            cwd, started_at, codex_home=_host_homes.codex_home(env)
                        )
                    if rollout is not None:
                        env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = _record_paths.codex_session_id(rollout)
                identifier = (
                    captured.get("session_id") if captured is not None else env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV)
                )
                if identifier is not None and identifier != published:
                    identity = _registry.ProcessIdentity.of(process.pid)
                    if orchestrator == "claude" and identity is not None and captured is None:
                        _attach_orchestrator_child(identifier, identity)
                    else:
                        _registry.publish(
                            identifier,
                            state=_registry.PublicationState.PENDING_RUNNING,
                            engine=orchestrator,
                            model=model,
                            effort=effort,
                            cwd=captured["cwd"] if captured is not None else str(cwd),
                            model_type="cli",
                            claude_api_env_file=claude_connection.api_env_file if claude_connection is not None else None,
                            claude_connection=claude_connection.kind if claude_connection is not None else None,
                            claude_role="orchestrator" if orchestrator == "claude" else None,
                            codex_model_provider=codex_provider,
                            codex_subscription_provider=_codex_connection.subscription_provider_for(codex_provider),
                            processes=tuple(item for item in (_registry.owner_process(), identity) if item),
                        )
                    if on_session_started is not None:
                        on_session_started(identifier)
                    if captured is not None:
                        startup_identity.acknowledge(env)
                    published = identifier
                try:
                    returncode = process.wait(timeout=1)
                    if streamed and published is None:
                        more = receive_identity()
                        if more or env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV) is not None:
                            continue
                        raise ValueError(f"CLIの実会話IDを取得できない。実行出力を確認する: {stream_path}")
                    if orchestrator == "claude":
                        _raise_claude_usage_limit(process, env, identifier, on_residual, known=known, pins=pins)
                    return subprocess.CompletedProcess(argv, returncode)
                except subprocess.TimeoutExpired:
                    if orchestrator == "claude":
                        _raise_claude_usage_limit(process, env, identifier, on_residual, known=known, pins=pins)
                    if scheduled and (now_monotonic := time.monotonic()) >= next_refresh:
                        # 判定は外部の照会を伴うため別スレッドで行い、前回の終了前は重ねない。  # pyfltr: allow-comment
                        if refresh_call is None or refresh_call.wait(0):
                            refresh_call = _BackgroundCall(_refresh_schedule)
                        next_refresh = now_monotonic + _schedule.EVALUATE_INTERVAL_SECONDS
                        if now_monotonic >= next_inspection:
                            _schedule.launch_inspection(cwd)
                            next_inspection = now_monotonic + _schedule.INSPECTION_INTERVAL_SECONDS
                        if now_monotonic >= next_alert_check:
                            _schedule.launch_alert_checks()
                            next_alert_check = now_monotonic + _schedule.INSPECTION_INTERVAL_SECONDS
                    updated = _last_record_update(identifier, env, started_at)
                    if (
                        orchestrator == "claude"
                        and identifier is not None
                        and claude_connection is not None
                        and usage_check is None
                        and time.time() - updated >= _claude_usage_limit.RECHECK_SECONDS
                        and time.monotonic() - last_usage_check >= _claude_usage_limit.RECHECK_SECONDS
                    ):
                        last_usage_check = time.monotonic()
                        usage_check = (_BackgroundCall(_unwaited_weekly_limit, claude_connection, dict(env)), updated)
                    if identifier is not None and usage_check is not None and usage_check[0].wait(1.0):
                        (call, checked_update), usage_check = usage_check, None
                        limit = call.result()
                        latest_update = _last_record_update(identifier, env, started_at)
                        if limit is not None and latest_update == checked_update and process.poll() is None:
                            _stop_orchestrator(
                                process,
                                context="process-loop weekly usage limit",
                                on_residual=on_residual,
                                known=known,
                                pins=pins,
                            )
                            raise ClaudeUsageLimit(identifier, limit) from None
                        updated = latest_update
                    if time.time() - updated > 9600:
                        _process_loop_log.append("session_stalled", session_id=identifier or "")
                        _stop_orchestrator(
                            process,
                            context="process-loop stalled",
                            on_residual=on_residual,
                            known=known,
                            pins=pins,
                        )
                        return subprocess.CompletedProcess(argv, 1)
                    if orchestrator == "codex" and rollout is not None and _codex_usage_limit.from_rollout(rollout) is not None:
                        _process_loop_log.append("session_usage_limit", rollout_path=str(rollout))
                        _stop_orchestrator(
                            process,
                            context="process-loop usage-limit",
                            on_residual=on_residual,
                            known=known,
                            pins=pins,
                        )
                        return subprocess.CompletedProcess(argv, 0)
        except BaseException as error:
            if process is not None and not isinstance(error, (ClaudeUsageLimit, process_tree.ReclaimError)):
                _stop_orchestrator(
                    process,
                    context="process-loop exception",
                    on_residual=on_residual,
                    known=known,
                    pins=pins,
                )
            raise


def run_process_session(
    args: argparse.Namespace,
    session_path: pathlib.Path,
    session_prompt: str,
    env: dict[str, str],
    *,
    orchestrator: str,
    model: str,
    effort: str,
    resume_pending: bool,
    on_session_finished: Callable[[bool], None] | None = None,
    on_session_started: Callable[[str], None] | None = None,
    on_process_started: Callable[[_registry.ProcessIdentity], None] | None = None,
    on_residual: Callable[[process_tree.ReclaimError], None] | None = None,
    codex_provider: str | None = None,
    claude_connection: _connection.Connection | None = None,
) -> bool:
    notified = False

    def finished(completed: bool) -> None:
        nonlocal notified
        if notified:
            return
        notified = True
        if on_session_finished is not None:
            on_session_finished(completed)

    try:
        return _run_process_session(
            args,
            session_path,
            session_prompt,
            env,
            orchestrator=orchestrator,
            model=model,
            effort=effort,
            resume_pending=resume_pending,
            on_session_finished=finished,
            on_session_started=on_session_started,
            on_process_started=on_process_started,
            on_residual=on_residual,
            codex_provider=codex_provider,
            claude_connection=claude_connection,
        )
    finally:
        finished(False)
