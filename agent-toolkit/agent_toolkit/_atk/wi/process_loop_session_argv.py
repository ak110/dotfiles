"""統括のCLIを起動する引数と環境を、engineと接続ごとに組み立てる。  pyfltr: allow-comment"""

import argparse
import contextlib
import functools
import pathlib
import sys
import uuid
from collections.abc import Callable

from agent_toolkit._atk import claude_code_mode
from agent_toolkit._atk import claude_connection as _connection
from agent_toolkit._atk import codex_connection as _codex_connection
from agent_toolkit._atk.wi import process_loop_control as _control
from agent_toolkit._atk.wi import process_loop_env as _pl_env
from agent_toolkit._common import claude_connection as _claude_settings
from agent_toolkit._common import context_policy
from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import process_loop_session as _coordinator_identity
from agent_toolkit._common import session_registry as _registry


def clear_rate_limit_request(env: dict[str, str], identifier: str) -> None:
    request = _host_homes.claude_config_dir(env) / "agent-toolkit-function-hooks" / f"rate-limit-{identifier}.txt"
    request.unlink(missing_ok=True)


def build_session_argv(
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
    subscription_only = getattr(args, "cli_subscription", False)
    if subscription_only:
        if orchestrator == "claude":
            confirmed = claude_connection is not None and claude_connection.kind == "subscription"
        else:
            confirmed = orchestrator == "codex" and codex_provider == _codex_connection.SUBSCRIPTION_PROVIDER
        if not confirmed:
            raise ValueError("--cli-subscriptionではサブスクリプション接続だけを起動できます。")
        if orchestrator == "codex":
            prepared_codex = _codex_connection.subscription_environment(env)
            if not _codex_connection.chatgpt_login(prepared_codex):
                raise ValueError("--cli-subscriptionで使うには、codex loginでChatGPTにログインしてください。")
            env.clear()
            env.update(prepared_codex)
    env.pop(_pl_env.PROCESS_LOOP_SESSION_ID_ENV, None)
    once = getattr(args, "once", False)
    env[_coordinator_identity.ONCE_ENV] = "1" if once else "0"
    manages_context = not once and getattr(args, "supports_rotation", False)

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
            choices = _connection.candidates("cli", env=env, cli=True)
            for diagnostic in choices.warnings:
                print(diagnostic, file=sys.stderr)
            connection = choices.require_first()
        if not subscription_only:
            if claude_connection is not None and connection.kind == "payg":
                connection = _connection.configured_connection("payg", env=env, interactive=True)
            else:
                connection = _connection.apply_current_settings(connection, role="cli", env=env, cli=True)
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
        if manages_context:
            argv.extend(("--autocompact", str(context_policy.HOST_FALLBACK_TOKENS)))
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
            clear_rate_limit_request(env, identifier)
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
    if manages_context:
        argv.extend(("-c", f"model_auto_compact_token_limit={context_policy.HOST_FALLBACK_TOKENS}"))
    if codex_provider is not None:
        argv.extend(_codex_connection.provider_arguments(codex_provider))
    if resume_pending and args.resume:
        argv.append(args.resume)
        env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = args.resume
    if prompt:
        argv.append(prompt)
    return argv, None, None
