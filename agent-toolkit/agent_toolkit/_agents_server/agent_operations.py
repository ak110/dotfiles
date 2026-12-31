from __future__ import annotations

import contextlib
import dataclasses
import functools
import logging
import pathlib
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Literal, TypedDict

from agent_toolkit._agents_server import (
    delivery_uncertainty,
    direct_context,
    lane_naming,
    logging_config,
    manager_types,
    review_breakage,
    start_inputs,
    state,
    subagent_contract,
    tool_arguments,
    tool_names,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.operation_results import OperationResult, OperationText
from agent_toolkit._agents_server.session_errors import (
    CALLER_EXCLUDED_REASON,
    DelegateBackendError,
    SessionInitializationTimeoutError,
    confirm_before_creation,
)
from agent_toolkit._agents_server.state import ModelCandidate
from agent_toolkit._agents_server.tool_descriptions import shell_prompt
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import lane_records
from agent_toolkit._common import (
    agents_db,
    agents_server_tools,
    connection_limit,
    delegated_session,
    delivery_class,
    runtime_environment,
    startup_features,
    task_documents,
)
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import ActionableError, for_error, recover_from_failure, with_next_action
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import runner_client

_LOG = logging.getLogger("agent-toolkit.agents-server.operations")


class _HandoffOptions(TypedDict, total=False):
    model_override: str
    model_override_evidence: str
    record_only: bool
    cwd: str
    instruction: str


def _excluded_engine_candidates(model_type: str, engines: Iterable[str]) -> dict[ModelCandidate, str] | None:
    wanted = set(engines)
    if not wanted:
        return None
    from agent_toolkit._agents_server.backends import SUPPORTED_ENGINES

    unknown = sorted(wanted - SUPPORTED_ENGINES)
    if unknown:
        raise ActionableError(
            Check.MISTAKE.explain(f"excluded_enginesに未知のエンジンがあります: {', '.join(unknown)}"),
            next_action=f"excluded_enginesには{', '.join(sorted(SUPPORTED_ENGINES))}のいずれかを渡す",
        )
    try:
        candidates = _atk_config.parse_unresolved_model_candidates(model_type)
    except ValueError:
        return None
    return {candidate: CALLER_EXCLUDED_REASON for candidate in candidates if candidate[0] in wanted}


async def _launch(  # noqa: PLR0913 -- 起動の入力を1つずつ受け取る
    cwd: str | None = None,
    lane: str | None = None,
    mode: str | None = None,
    subagent_md_path: str | None = None,
    extra_params: dict[str, str] | None = None,
    prompt: str | None = None,
    command: str | None = None,
    summary_policy: str | None = None,
    label: str | None = None,
    model_type: str | None = None,
    handoff_from: str | None = None,
    handoff_record_only: bool = False,
    handoff_retry_failed: str | None = None,
    whole_contract_path: str | None = None,
    model_override: Literal["user_instruction", "observation", "fallback_failure"] | None = None,
    model_override_evidence: str | None = None,
    startup_profile: startup_features.StartupProfile | None = None,
    claude_quota_override: str | None = None,
    subscription_only: Literal["claude", "codex", "agy"] | None = None,
    excluded_engines: list[str] | None = None,
    payg_only_engines: list[str] | None = None,
) -> dict[str, Any]:
    from agent_toolkit._agents_server import launch_requests
    from agent_toolkit._agents_server.input_validation import validate_prompt, validate_shell_request
    from agent_toolkit._agents_server.manager_start import (
        CLAUDE_QUOTA_OVERRIDE,
        PAYG_ONLY_ENGINES,
        check_model_override,
    )
    from agent_toolkit._agents_server.responses import public_start_response
    from agent_toolkit._agents_server.session_errors import confirm_before_creation

    CLAUDE_QUOTA_OVERRIDE.set(claude_quota_override)
    PAYG_ONLY_ENGINES.set(frozenset(payg_only_engines or ()))

    model_type = model_type or None
    if handoff_from is not None and (cwd is not None or lane is not None):
        cwd, lane = await run_file_operation(start_inputs.working_directory, cwd, lane), None

    async def prepare(scopes: contextlib.ExitStack) -> Callable[[], Awaitable[dict[str, Any]]]:
        def limit(engine: str) -> None:
            caller = runtime_environment.current()
            assert caller is not None
            environment = connection_limit.subscription_only(engine, caller.environment)
            scopes.enter_context(runtime_environment.bind(dataclasses.replace(caller, environment=environment)))

        if subscription_only is not None:
            limit(subscription_only)
        if (excluded_engines or payg_only_engines) and (handoff_from is not None or mode in agents_server_tools.LIGHT_ROLES):
            raise ActionableError(
                Check.MISTAKE.explain("excluded_enginesとpayg_only_enginesは、軽い役割でない新規起動だけで指定できます"),
                next_action="引き継ぎと軽い役割ではexcluded_enginesとpayg_only_enginesを省く",
            )
        if handoff_retry_failed is not None and handoff_from is None:
            raise ActionableError(
                Check.MISTAKE.explain("前任の失敗を確認した引き継ぎだけを再試行できます"),
                next_action=(
                    "前任の`atk agents show`と`atk agents start-status`で要求IDとfailedを確認してから、"
                    "`--handoff-from`と共に指定する"
                ),
            )
        if handoff_from is not None:
            if startup_profile is not None:
                raise ValueError(Check.MISTAKE.explain("引き継ぎでは元のstartup_profileを使うため指定できない"))
            launch_requests.validate_handoff_inputs(
                handoff_from,
                cwd=cwd,
                role=subagent_md_path or mode,
                params=extra_params,
                lane=lane,
                prompt=prompt,
                command=command,
                summary_policy=summary_policy,
                label=label,
                model_type=model_type,
                whole_contract_path=whole_contract_path,
            )
            override = {
                "model_override": model_override,
                "model_override_evidence": model_override_evidence,
                "handoff_record_only": handoff_record_only or None,
                "handoff_retry_failed": handoff_retry_failed,
                "cwd": cwd,
                "prompt": prompt,
            }
            override_args: _HandoffOptions = {}
            if model_override is not None:
                override_args["model_override"] = model_override
            if model_override_evidence is not None:
                override_args["model_override_evidence"] = model_override_evidence
            if handoff_record_only:
                override_args["record_only"] = True
            if cwd is not None:
                override_args["cwd"] = cwd
            if prompt is not None:
                override_args["instruction"] = prompt
            predecessor = handoff_from
            if not agents_db.is_agent_id(predecessor):
                conversation = direct_context.current()
                adopted = await conversation.adopt(predecessor)
                if adopted is None:
                    return functools.partial(
                        conversation.forward, "start", {"handoff_from": predecessor, "model_type": model_type, **override}
                    )
                predecessor = adopted
            operation = functools.partial(
                runner_client.hand_off, direct_context.caller(), predecessor, model_type=model_type, **override_args
            )

            async def handoff() -> dict[str, Any]:
                response = await operation()
                public = public_start_response(response)
                public["cwd"] = response["cwd"]
                public["model_type"] = response["model_type"]
                return dict(public)

            return handoff

        if handoff_record_only:
            raise ActionableError(
                Check.MISTAKE.explain("`--handoff-record-only`には`--handoff-from`が必要です"),
                next_action="終了した前任のsession_idを`--handoff-from`へ渡す",
            )
        launch_mode = agents_server_tools.start_mode(
            "start", {"mode": mode, "subagent_md_path": subagent_md_path, "prompt": prompt, "command": command}
        )
        if launch_mode is None:
            raise launch_requests.unknown_role(str(mode))
        place = await run_file_operation(start_inputs.working_directory, cwd, lane)
        if place is None:
            launch_requests.require_start_cwd()
        assert place is not None
        # 余った枠だけで進めるレーンで指定を付け忘れても、従量課金を使わない。 pyfltr: allow-comment(判断の理由)
        if (lane_engine := await run_file_operation(lane_naming.subscription_only, place, extra_params)) is not None:
            limit(lane_engine)
        defaults: dict[str, str] = {} if place == cwd else {"cwd": place}
        ignored_contract = whole_contract_path is not None and launch_mode in agents_server_tools.LIGHT_ROLES
        contract_path = None if ignored_contract else whole_contract_path
        step = model_type
        if launch_mode == "delegate" and step is None:
            step = defaults["step"] = agents_server_tools.DELEGATE_STEP
        body, run, policy = prompt, command, summary_policy
        if launch_mode == "shell":
            run, policy = start_inputs.shell_inputs(prompt, command, summary_policy, extra_params)
            body = None
        elif launch_mode != "task" and prompt is not None:
            body = start_inputs.freeform_body(prompt, extra_params)
        inputs = {
            "subagent_md_path": subagent_md_path,
            "extra_params": extra_params if launch_mode == "task" else None,
            "prompt": None if launch_mode == "task" else body,
            "command": run,
            "summary_policy": policy,
            "whole_contract_path": contract_path,
        }
        launch_label = launch_requests.normalize_start_label(label)
        launch_requests.validate_start_label(launch_label)
        launch_requests.validate_start_inputs(launch_mode, model_type=step, label=launch_label, **inputs)
        if prompt is not None:
            validate_prompt(prompt)
        notes: list[str] = []
        launch: manager_types.NewLaunch = {
            **inputs,
            "cwd": place,
            "mode": launch_mode,
            "label": launch_label,
            "startup_profile": startup_profile,
        }
        default_type = agents_server_tools.START_MODE_MODEL_TYPES.get(launch_mode)
        warnings = (
            []
            if launch_mode == "task"
            else await check_model_override(
                direct_context.caller(),
                step or default_type,
                reason=model_override,
                evidence=model_override_evidence,
                launch=launch,
                launch_kind=launch_mode,
                fallback_phase=default_type,
            )
        )
        scopes.enter_context(startup_features.selection(startup_profile))
        scopes.enter_context(state.MODEL_OVERRIDE_RECORD.set(warnings[0]["message"] if warnings else None))
        handoff_path = None
        contract_warning: str | None = None
        ci_fix = False
        replacement_head = None
        start_operation: Callable[[], Awaitable[manager_types.Started]]

        def started(
            resolved: str, body: str, *, launch_kind: state.LaunchKind, **options: Any
        ) -> Callable[[], Awaitable[manager_types.Started]]:
            return functools.partial(direct_context.current().start, launch_kind, body, place, model_type=resolved, **options)

        if launch_mode == "task":
            assert subagent_md_path is not None
            document = await run_file_operation(launch_requests.resolve_task_document_path, subagent_md_path)
            stable_path = str(document)
            placed, notes = await run_file_operation(start_inputs.role_inputs, stable_path, extra_params or {}, prompt, place)
            params = await run_file_operation(launch_requests.task_start_inputs, stable_path, placed, place)
            launcher = await run_file_operation(direct_context.caller().launcher_session_id)
            task_model_type, task_prompt, launch_kind, handoff_path = await run_file_operation(
                launch_requests.task_document_request,
                stable_path,
                params,
                whole_contract_path=contract_path,
                launcher_session_id=launcher,
            )
            if launch_kind == "delegate":
                contract_warning = await run_file_operation(
                    launch_requests.whole_contract_lifetime_warning,
                    whole_contract_path=contract_path,
                    launcher_session_id=launcher,
                )
            resolved_type = model_type or task_model_type
            document = document.resolve()
            if breakage := await run_file_operation(review_breakage.section, document.name, params, place):
                task_prompt = f"{task_prompt}\n{breakage}"
            warnings = await check_model_override(
                direct_context.caller(),
                resolved_type,
                default_type=task_model_type,
                reason=model_override,
                evidence=model_override_evidence,
                launch={**launch, "subagent_md_path": str(document)},
                launch_kind=launch_kind,
            )
            context = await run_file_operation(direct_context.caller().launcher_record_context)
            role = pathlib.PurePath(subagent_md_path).name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
            lane_label = await run_file_operation(lane_naming.role_label, place, role, params)
            task_prompt = launch_requests.with_launcher_record(task_prompt, context)
            scopes.enter_context(state.MODEL_OVERRIDE_RECORD.set(warnings[0]["message"] if warnings else None))
            task_prompt = await subagent_contract.prepare_launch(
                task_prompt, subagent_contract.task_request(subagent_md_path, params), warnings
            )
            start_operation = started(
                resolved_type,
                task_prompt,
                launch_kind=launch_kind,
                label=lane_naming.choose(lane_label, launch_label)
                or launch_requests.task_document_label(subagent_md_path, params),
                startup_document=document,
                explicit_role_model=model_type is not None,
                excluded_candidates=await run_file_operation(
                    _excluded_engine_candidates, resolved_type, excluded_engines or ()
                ),
                startup_inputs={**params, **({"引き継ぎ記録先": f"{handoff_path}（新規）"} if handoff_path else {})},
            )
            ci_fix = document.name == "exec.subagent.md" and params.get("担当種別") == "CI修正担当"
            requested_head = (extra_params or {}).get("対象HEAD", "").strip()
            if requested_head and requested_head != params.get("対象HEAD"):
                replacement_head = f"`対象HEAD`を完全OIDへ置き換えた: {requested_head} → {params['対象HEAD']}"
        elif launch_mode == "delegate":
            assert body is not None and step is not None
            launcher = await run_file_operation(direct_context.caller().launcher_session_id)
            delegate_prompt, handoff_path = await run_file_operation(
                launch_requests.delegate_request,
                body,
                whole_contract_path=contract_path,
                launcher_session_id=launcher,
            )
            contract_warning = await run_file_operation(
                launch_requests.whole_contract_lifetime_warning,
                whole_contract_path=contract_path,
                launcher_session_id=launcher,
            )
            delegate_prompt = await subagent_contract.prepare_launch(delegate_prompt, body, warnings)
            caller_env = runtime_environment.current()
            same_lane = await run_file_operation(
                lane_naming.caller_in_same_lane,
                place,
                launcher,
                caller_cwd=None if caller_env is None else caller_env.cwd,
                delegated=caller_env is not None and delegated_session.is_delegated(caller_env.environment),
            )
            start_operation = started(
                step,
                delegate_prompt,
                launch_kind="delegate",
                label=await run_file_operation(
                    functools.partial(lane_naming.write_label, place, launch_label, caller_in_same_lane=same_lane)
                ),
                excluded_candidates=await run_file_operation(_excluded_engine_candidates, step, excluded_engines or ()),
            )
        elif launch_mode in {"explore", "write"}:
            assert body is not None
            delivered = await subagent_contract.prepare_launch(body, body, warnings)
            if launch_mode == "write":
                launcher = await run_file_operation(direct_context.caller().launcher_session_id)
                caller_env = runtime_environment.current()
                same_lane = await run_file_operation(
                    lane_naming.caller_in_same_lane,
                    place,
                    launcher,
                    caller_cwd=None if caller_env is None else caller_env.cwd,
                    delegated=caller_env is not None and delegated_session.is_delegated(caller_env.environment),
                )
                launch_label = await run_file_operation(
                    functools.partial(lane_naming.write_label, place, launch_label, caller_in_same_lane=same_lane)
                )
            start_operation = started(
                model_type or tool_names.START_MODE_MODEL_TYPES[launch_mode],
                delivered,
                launch_kind=launch_mode,
                label=launch_label,
            )
        else:
            assert run is not None and policy is not None
            validate_shell_request(run, policy)
            start_operation = started(
                model_type or tool_names.START_MODE_MODEL_TYPES[launch_mode],
                shell_prompt(run, policy),
                launch_kind="shell",
                label=launch_label if launch_label is not None else launch_requests.shell_default_label(run),
            )

        async def execute() -> dict[str, Any]:
            response = await start_operation()
            if ci_fix:
                await run_file_operation(lane_records.mark_ci_fix, pathlib.Path(place))
            if warnings:
                response.setdefault("warnings", []).extend(warnings)
            if contract_warning is not None:
                response.setdefault("warnings", []).append({"scope": "work-contract", "message": contract_warning})
            startup_notes = notes if replacement_head is None else [*notes, replacement_head]
            for note in startup_notes:
                response.setdefault("warnings", []).append({"scope": "startup-input", "message": note})
            if ignored_contract:
                response.setdefault("warnings", []).append(
                    {
                        "scope": "startup-input",
                        "message": f"`--whole-contract-path`は`--role={launch_mode}`で使わないため無視しました",
                    }
                )
            public = public_start_response(response)
            if defaults:
                public["defaults"] = defaults
            if handoff_path is not None:
                public["handoff_record_path"] = str(handoff_path)
            return dict(public)

        return execute

    with contextlib.ExitStack() as scopes:
        with confirm_before_creation("start_inputs"):
            execute = await prepare(scopes)
        return await execute()


async def start(cwd: str | None = None, **given: Any) -> dict[str, Any]:
    runner_client.REQUESTED.set(given)
    return await _launch(**agents_server_tools.canonical_arguments({"cwd": cwd, **given}))


async def send_message(session_id: str, prompt: str | None = None, **given: Any) -> dict[str, Any]:
    arguments = start_inputs.send_arguments(agents_server_tools.canonical_arguments({"prompt": prompt, **given}))
    timeout = arguments.pop("timeout", delivery_uncertainty.DEFAULT_SEND_MESSAGE_TIMEOUT)
    new_assignment = arguments.pop("new_assignment", False)
    if changes := arguments.get("contract_changes"):
        arguments["contract_changes"] = {name: agents_server_tools.text_value(value) for name, value in changes.items()}
    agent_id = session_id
    if not agents_db.is_agent_id(session_id):
        agent_id = await delivery_class.classified(direct_context.current().adopt(session_id)) or session_id
    arguments |= {"session_id": agent_id, "timeout": timeout, "new_assignment": new_assignment}
    if agents_db.is_agent_id(agent_id):
        return await runner_client.call("send_message", arguments)
    return await delivery_class.classified(
        direct_context.current().forward("send_message", {**arguments, "new_assignment": new_assignment or None})
    )


async def kill(
    session_id: str, timeout: float = state.DEFAULT_KILL_TIMEOUT, stop: bool = False, force: bool = False
) -> dict[str, Any]:
    if agents_db.is_agent_id(session_id):
        return await runner_client.call("kill", {"session_id": session_id, "timeout": timeout, "stop": stop, "force": force})
    return await direct_context.current().kill(session_id, timeout, stop=stop, force=force)


async def stop(session_id: str) -> dict[str, Any]:
    if agents_db.is_agent_id(session_id):
        return await runner_client.call("stop", {"session_id": session_id})
    return await direct_context.current().release(session_id)


async def transfer_ownership(predecessor_session_id: str | None = None, session_id: str | None = None) -> dict[str, Any]:
    return await direct_context.current().transfer(predecessor_session_id, session_id)


_OPERATIONS: Mapping[str, Callable[..., Awaitable[dict[str, Any]]]] = {
    "start": start,
    "send_message": send_message,
    "kill": kill,
    "stop": stop,
    "transfer_ownership": transfer_ownership,
}


async def call(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    with confirm_before_creation("start_schema") if name == "start" else contextlib.nullcontext():
        accepted = tool_arguments.validated(name, arguments)
    return await _OPERATIONS[name](**accepted)


async def perform(name: str, arguments: Mapping[str, Any]) -> OperationResult:
    try:
        return OperationResult(await call(name, arguments))
    except OperationText as error:
        return OperationResult.refused(str(error), error)
    except Exception as error:  # noqa: BLE001 -- 成否の分からない失敗にも、次の操作を付けて返す
        return refused(name, error)


def refused(name: str, error: Exception) -> OperationResult:
    reason = str(error) or type(error).__name__
    if isinstance(error, ActionableError):
        if name == "send_message":
            delivery_class.annotate(error)
        text = error.message
    else:
        text = with_next_action(reason, for_error(error, known=_unexpected_error_next_action(error)))
    result = OperationResult.refused(text, error)
    if result.result == "unexpected_error":
        _LOG.warning(logging_config.OPERATION_FAILURE_MESSAGE, name, type(error).__name__, redact_secrets(reason))
    return result


def _unexpected_error_next_action(error: Exception) -> str:
    if isinstance(error, SessionInitializationTimeoutError):
        return (
            "ホストのCLI（`claude`・`codex`・`agy`・`opencode`）の認証を確かめ、原因を解消して同じ工程で起動し直す。"
            "原因はエラー本文のdiagnosticと、session_idが分かる場合は`atk agents logs <session_id>`で調べる"
        )
    # Claude Agent SDKの例外（CLIの未導入、接続失敗、プロセス異常）はバックエンドが包まずに届くため、型の所属で同じ分類にする。
    # pyfltr: allow-comment(外部制約)
    if isinstance(error, DelegateBackendError) or type(error).__module__.startswith("claude_agent_sdk"):
        specific = getattr(error, "next_action", None)
        if isinstance(specific, str) and specific:
            return specific
        return "委譲先CLIの導入と認証を確かめ、原因を解消して同じ工程で起動し直す"
    if isinstance(error, ValueError):
        return recover_from_failure(
            component="担当の操作の引数処理",
            evidence="エラー本文と`atk agents <操作> --help`",
            first_step="引数の受理形式を確認する",
            retry="書込の成否が不明な場合は再発行せず、未適用を確認してから再発行する",
        )
    return recover_from_failure(
        component="担当の操作",
        evidence="エラー本文と担当の状態",
        first_step="`atk agents list`か`atk agents show <session_id>`で対象の状態を確かめる",
        retry="書込の成否が不明な場合は再発行せず、未適用を確認してから再発行する",
    )
