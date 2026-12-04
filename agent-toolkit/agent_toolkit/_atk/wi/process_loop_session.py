import argparse
import contextlib
import functools
import itertools
import json
import os
import pathlib
import signal
import sys
import time
from collections.abc import Callable

from agent_toolkit._atk import claude_connection as _connection
from agent_toolkit._atk import codex_connection as _codex_connection
from agent_toolkit._atk import orchestrator as _orchestrator
from agent_toolkit._atk import usage_refresh
from agent_toolkit._atk.wi import process_loop_cli_monitor as _monitor
from agent_toolkit._atk.wi import process_loop_compaction as _compaction
from agent_toolkit._atk.wi import process_loop_env as _pl_env
from agent_toolkit._atk.wi import process_loop_identity as startup_identity
from agent_toolkit._atk.wi import process_loop_log as _process_loop_log
from agent_toolkit._atk.wi import process_loop_schedule as _schedule
from agent_toolkit._atk.wi import process_loop_session_argv as _argv
from agent_toolkit._atk.wi import process_loop_startup as _startup
from agent_toolkit._atk.wi.process_loop_cli_monitor import ClaudeUsageLimit
from agent_toolkit._common import automated_prompt as _automated_prompt
from agent_toolkit._common import claude_connection as _claude_settings
from agent_toolkit._common import console_title as _console_title
from agent_toolkit._common import display_time, process_tree, service_distribution, skill_modes
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import process_loop_session as _coordinator_identity
from agent_toolkit._common import session_registry as _registry
from agent_toolkit._common.process_loop_migration import ACTIVE_HOME_ENV

_AVAILABILITY_PROBE_PROMPT = _automated_prompt.wrap(
    "応答できる場合はOKだけを返してください。",
    source=_automated_prompt.SOURCE_PROCESS_LOOP,
    kind=_automated_prompt.KIND_AVAILABILITY_PROBE,
)


def _with_schedule(body: str, schedule: bool) -> str:
    """起動コマンドが判定した次の操作を本文の末尾へ足し、その区間の起動で配送済みにする。  pyfltr: allow-comment"""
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


def _record_connection(event: str, reason: str, kinds: tuple[str, ...]) -> None:
    description = {
        "unknown": "サブスク枠の見込み不明のためサブスク優先",
        "sufficient": "サブスク枠に余裕があるためサブスク優先",
        "imminent": "次の作業の区切りまでにサブスク枠が尽きる見込み",
        "reached": "サブスク枠の上限に到達",
        "unmanaged": "接続種別の設定がないため通常の認証を継承",
        "subscription_only": "サブスク限定指定",
        "payg_unconfigured": "従量課金の接続設定なし",
        "payg_budget": "従量課金の週予算が無効または上限に到達",
        "available": "可用性判定に成功",
        "usage_limit": "利用上限の応答",
        "unavailable": "可用性判定に失敗",
    }[reason]
    label = {"candidates": "候補順", "selected": "選択", "excluded": "除外"}[event]
    print(f"Claude統括の接続 {label}: {' → '.join(kinds) or 'なし'}（{description}）", file=sys.stderr, flush=True)
    _process_loop_log.append("claude_connection", decision=event, reason=reason, connections=kinds)


def select_available_orchestrator(
    candidates: list[tuple[str, str, str]],
    env: dict[str, str],
    cwd: pathlib.Path,
    *,
    resume_session_id: str | None = None,
    subscription_only: bool = False,
    claude_subscription_rejected: bool = False,
) -> tuple[str, str, str, str | None, _connection.Connection | None]:
    """候補を先頭から事前に試し、最初に可用な3つ組とCodexのprovider IDを返す。全候補が失敗した場合は異常終了する。

    Codexの統括担当は使用順の先頭から利用可能なproviderを判定し、本起動と再開へ同じproviderを渡す。
    再開では保存したproviderを使い、その種別を使用順から外した場合だけ使用順の先頭の利用可能な候補へ移す。
    """
    info = _registry.resolve(resume_session_id).resume_info if resume_session_id else None
    if resume_session_id and info is None and subscription_only:
        raise ValueError("--cli-subscriptionで再開するには、サブスクリプション接続で起動した登録済みの会話が必要です。")
    if info is not None:
        if info.model is None or info.effort is None:
            raise ValueError("統括の再開に必要なモデル設定が無い。セッション登録を確認する")
        if subscription_only and not (
            (info.engine == "claude" and info.claude_connection == "subscription")
            or (
                info.engine == "codex"
                and info.codex_model_provider == info.codex_subscription_provider == _codex_connection.SUBSCRIPTION_PROVIDER
            )
        ):
            raise ValueError(
                "--cli-subscriptionでは別の接続の会話を再開できません。サブスクリプションの会話を指定してください。"
            )
        candidates = [(info.engine, info.model, info.effort)]
    context = _orchestrator.ProbeContext(
        title="atk wi process-loop",
        prompt=_AVAILABILITY_PROBE_PROMPT,
        record_wait=_record_usage_limit_wait,
        claude_subscription_rejected=claude_subscription_rejected,
        record_connection=_record_connection,
        codex_providers=() if subscription_only else _codex_orchestrator_providers(candidates, env, info),
        role="cli",
        subscription_only=subscription_only,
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
        saved, "cli", subscription_provider=info.codex_subscription_provider if info is not None else None
    ):
        return (saved,)
    entries, diagnostics = _codex_connection.orchestrator_providers(env, role="cli")
    for diagnostic in diagnostics:
        print(diagnostic, file=sys.stderr)
    if not entries:
        raise ValueError(
            "Codexの統括担当に使える接続がありません。"
            + "".join(f"{message}。" for message in diagnostics)
            + "`codex_payg_provider`・`codex_payg_weekly_budget_usd`の設定を確認する"
        )
    return tuple(provider for _, provider in entries)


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
            with _startup.waiting("接続候補の可用性判定"):
                _, model, effort, _, claude_connection = select_available_orchestrator(
                    [("claude", model, effort)],
                    original_env,
                    session_path,
                    resume_session_id=limited.session_id,
                    subscription_only=getattr(args, "cli_subscription", False),
                    claude_subscription_rejected=claude_connection is not None and claude_connection.kind == "subscription",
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
        session_argv, hook_debug_log, publish_resume = _argv.build_session_argv(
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
            subscription_only=getattr(args, "cli_subscription", False),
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
    subscription_only: bool = False,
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
        result = _monitor.run_cli_session(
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
            codex_subscription_only=subscription_only and orchestrator == "codex",
            claude_subscription_only=subscription_only and orchestrator == "claude",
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
    finally:
        if migrated_home := launch_env.get(ACTIVE_HOME_ENV):
            env[ACTIVE_HOME_ENV] = migrated_home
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
