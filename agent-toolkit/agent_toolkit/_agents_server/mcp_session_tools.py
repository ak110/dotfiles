from __future__ import annotations

import asyncio
import contextlib
import functools
import pathlib
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict

from mcp.types import ToolAnnotations
from pydantic import Field

from agent_toolkit._agents_server import (
    direct_context,
    lane_naming,
    manager_types,
    result_projection,
    service_forward_delivery,
    state,
    subagent_contract,
    tool_names,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.session_errors import CALLER_EXCLUDED_REASON
from agent_toolkit._agents_server.session_listing import activity_summary, add_activity_summary
from agent_toolkit._agents_server.state import ModelCandidate
from agent_toolkit._agents_server.tool_descriptions import (
    COMMAND_DESCRIPTION,
    CWD_DESCRIPTION,
    EXTRA_PARAMS_DESCRIPTION,
    HANDOFF_FROM_DESCRIPTION,
    LABEL_DESCRIPTION,
    MODE_DESCRIPTION,
    MODEL_TYPE_DESCRIPTION,
    PROMPT_DESCRIPTION,
    SEND_MESSAGE_CONTRACT_CHANGES_DESCRIPTION,
    SEND_MESSAGE_DELIVERY_ID_DESCRIPTION,
    SEND_MESSAGE_DESCRIPTION,
    SEND_MESSAGE_EXTRA_PARAMS_DESCRIPTION,
    SEND_MESSAGE_INSTRUCTION_DESCRIPTION,
    SEND_MESSAGE_MESSAGE_DESCRIPTION,
    SEND_MESSAGE_PREVIOUS_RESULT_BODY_DESCRIPTION,
    SEND_MESSAGE_PROMPT_DESCRIPTION,
    SEND_MESSAGE_TIMEOUT_DESCRIPTION,
    SESSION_ID_DESCRIPTION,
    START_DESCRIPTION,
    SUBAGENT_MD_PATH_DESCRIPTION,
    SUMMARY_POLICY_DESCRIPTION,
    WHOLE_CONTRACT_PATH_DESCRIPTION,
    StartMode,
    parameter_description,
    shell_prompt,
)
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import lane_records
from agent_toolkit._common import (
    agents_db,
    agents_server_tools,
    delivery_class,
    session_launchers,
    session_registry,
    startup_features,
    task_documents,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import runner_client

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager import AgentsServerManager
    from agent_toolkit._agents_server.mcp_transport import AgentsServerMCP
    from agent_toolkit._agents_server.service_context import ServiceManagers

_SessionTool = Callable[..., Coroutine[Any, Any, dict[str, Any]]]


_QUOTA_DESCRIPTION = (
    "起動中の会話の外から、着手済みの作業を仕上げる起動をするときに理由を渡す。"
    "Claudeの週の利用枠の使用率が週の経過の割合を超えていても、この起動はprocess-loopの新しい作業として後回しにしない。新しい作業には使わない。"
)


async def _classified_send[T](call: Awaitable[T]) -> T:
    try:
        return await call
    except ActionableError as error:
        delivery_class.annotate(error)
        raise
    except Exception as error:
        classification = delivery_class.classify(error)
        raise delivery_class.annotate(
            delivery_class.mark(
                ActionableError(
                    str(error) or type(error).__name__,
                    next_action=(
                        "本文は未配送。拒否の理由が示す条件を解消してから、同じ内容で`send_message`を再実行する"
                        if classification == delivery_class.RESENDABLE
                        else "同じ本文をすぐに再送せず、`show`で対象の状態を、必要に応じて`atk agents wait`で結果を確認する。"
                        "未配送と確かめられた場合だけ`send_message`を再送する"
                    ),
                ),
                classification,
            )
        ) from error


def nothing_to_collect() -> dict:
    """引き継いだ子がない時の応答。引き継ぎの記録から漏れた子の受け取り方も示す。  pyfltr: allow-comment"""
    return {
        "status": "expired",
        "next_action": "引き継いだ未回収の子はない。前任が起動した子の結果がまだ要るなら、transfer_ownershipに"
        "predecessor_session_id=<前任のsession_id>を渡して引き取り、`atk agents wait`で受け取る",
    }


def _excluded_engine_candidates(model_type: str, engines: Iterable[str]) -> dict[ModelCandidate, str] | None:
    """`excluded_engines`のengineに当たる候補を、呼出元が外した理由で除外する。  pyfltr: allow-comment

    候補の解決（`_resolve_start_candidates`）は除外した候補を候補列から除き、記録の巡回で戻して試さない。
    """
    wanted = set(engines)
    if not wanted:
        return None
    from agent_toolkit._agents_server.backends import SUPPORTED_ENGINES

    unknown = sorted(wanted - SUPPORTED_ENGINES)
    if unknown:
        raise ActionableError(
            Check.MISTAKE.explain(f"excluded_enginesに未知のengineがあります: {', '.join(unknown)}"),
            next_action=f"excluded_enginesには{', '.join(sorted(SUPPORTED_ENGINES))}のいずれかを渡す",
        )
    try:
        candidates = _atk_config.parse_unresolved_model_candidates(model_type)
    except ValueError:
        # 工程名の誤りは起動の候補解決が案内付きで返す。  # pyfltr: allow-comment
        return None
    return {candidate: CALLER_EXCLUDED_REASON for candidate in candidates if candidate[0] in wanted}


def register_session_tools(
    mcp: AgentsServerMCP,
    _manager: Callable[[], AgentsServerManager],
    service_managers: Callable[[], ServiceManagers | None],
) -> tuple[_SessionTool, _SessionTool, _SessionTool, _SessionTool, _SessionTool, _SessionTool, _SessionTool]:
    """sessionを操作するツールを登録する。

    応答の項目は`mode`や状態で変わり、列挙すると保守の負担が大きいため、
    `outputSchema`で項目を列挙しない。  pyfltr: allow-comment
    """

    @mcp.tool(
        name="start",
        title="委譲sessionの開始",
        description=START_DESCRIPTION,
        annotations=ToolAnnotations(destructive_hint=False),
        structured_output=True,
    )
    async def start(  # noqa: PLR0913 -- 公開入力をmodeごとの平坦な引数として受け取る
        cwd: Annotated[str | None, Field(description=CWD_DESCRIPTION)] = None,
        mode: Annotated[StartMode | None, Field(description=MODE_DESCRIPTION)] = None,
        subagent_md_path: Annotated[str | None, Field(description=SUBAGENT_MD_PATH_DESCRIPTION)] = None,
        extra_params: Annotated[dict[str, str] | None, Field(description=EXTRA_PARAMS_DESCRIPTION)] = None,
        prompt: Annotated[str | None, Field(description=PROMPT_DESCRIPTION)] = None,
        command: Annotated[str | None, Field(description=COMMAND_DESCRIPTION)] = None,
        summary_policy: Annotated[str | None, Field(description=SUMMARY_POLICY_DESCRIPTION)] = None,
        label: Annotated[str | None, Field(description=LABEL_DESCRIPTION)] = None,
        model_type: Annotated[str | None, Field(description=MODEL_TYPE_DESCRIPTION)] = None,
        handoff_from: Annotated[str | None, Field(description=HANDOFF_FROM_DESCRIPTION)] = None,
        handoff_record_only: Annotated[
            bool, Field(description="既存の引き継ぎ記録か会話原本から起動し、会話の全文を生成しない。")
        ] = False,
        handoff_retry_failed: Annotated[
            str | None, Field(description="同じ前任の起動失敗をstart_statusで確定した後、再試行する要求のID。")
        ] = None,
        whole_contract_path: Annotated[str | None, Field(description=WHOLE_CONTRACT_PATH_DESCRIPTION)] = None,
        *,
        model_override: Annotated[
            Literal["user_instruction", "observation", "fallback_failure"] | None,
            Field(
                description=parameter_description("候補外の起動はユーザーの明示指定か、全候補の週間上限を確認した場合に限る。")
            ),
        ] = None,
        model_override_evidence: Annotated[
            str | None,
            Field(
                description=parameter_description(
                    "週間上限による代替はphase:<起動した工程名>を渡す。上限はサーバーが確認する。"
                )
            ),
        ] = None,
        start_observation: Annotated[
            str | None, Field(description="起動応答を失った場合の回復用。PreToolUseが設定する。")
        ] = None,
        startup_profile: Annotated[
            startup_features.StartupProfile | None,
            Field(description="起動時の追加機能を選ぶ。fullは元の設定を保つ。省略時は役割に応じてlightweightかdefault。"),
        ] = None,
        claude_quota_override: Annotated[str | None, Field(description=_QUOTA_DESCRIPTION)] = None,
        excluded_engines: Annotated[
            list[str] | None,
            Field(
                description=(
                    "mode=delegateかmode=taskの新規起動で試さないengine。process-loopのスーパーバイザーが、"
                    "利用上限・残高不足で拒否されたengineを後任の起動から外すために設定する。エージェントは指定しない。"
                )
            ),
        ] = None,
        payg_only_engines: Annotated[
            list[str] | None,
            Field(
                description=(
                    "mode=delegateかmode=taskの新規起動で、他の候補が尽きた後に従量課金の接続だけを試すengine。"
                    "process-loopのスーパーバイザーが、サブスクリプションの利用上限で拒否され、従量課金の予算が残るengineに"
                    "オーケストレーターと監査役の起動で設定する。"
                    "エージェントは指定しない。"
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        from agent_toolkit._agents_server import launch_requests
        from agent_toolkit._agents_server.input_validation import validate_prompt, validate_shell_request
        from agent_toolkit._agents_server.manager_start import (
            CLAUDE_QUOTA_OVERRIDE,
            HANDOFF_RESERVE,
            PAYG_ONLY_ENGINES,
            check_model_override,
        )
        from agent_toolkit._agents_server.responses import public_start_response
        from agent_toolkit._agents_server.session_errors import confirm_before_creation

        CLAUDE_QUOTA_OVERRIDE.set(claude_quota_override)
        PAYG_ONLY_ENGINES.set(frozenset(payg_only_engines or ()))

        model_type = model_type or None

        async def prepare(scopes: contextlib.ExitStack) -> Callable[[], Awaitable[dict[str, Any]]]:
            if (excluded_engines or payg_only_engines) and (
                handoff_from is not None or (mode or "delegate") not in {"delegate", "task"}
            ):
                raise ActionableError(
                    Check.MISTAKE.explain(
                        "excluded_enginesとpayg_only_enginesはmode=delegateかmode=taskの新規起動だけで指定できます"
                    ),
                    next_action="引き継ぎと他のmodeではexcluded_enginesとpayg_only_enginesを省く",
                )
            if handoff_retry_failed is not None and (
                handoff_from is None or HANDOFF_RESERVE.get() is None and direct_context.current() is None
            ):
                raise ActionableError(
                    Check.MISTAKE.explain("管理サービスで前任の失敗を確認した引き継ぎだけを再試行できます"),
                    next_action="前任のshowとstart_statusで要求IDとfailedを確認してから、handoff_fromと共に指定する",
                )
            if handoff_from is not None:
                if startup_profile is not None:
                    raise ValueError(Check.MISTAKE.explain("引き継ぎでは元のstartup_profileを使うため指定できない"))
                launch_requests.validate_handoff_inputs(
                    handoff_from,
                    cwd=cwd,
                    mode=mode,
                    subagent_md_path=subagent_md_path,
                    extra_params=extra_params,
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
                if (conversation := direct_context.current()) is not None and not agents_db.is_agent_id(predecessor):
                    predecessor = await conversation.adopt(predecessor) or predecessor
                    if not agents_db.is_agent_id(predecessor):
                        # 取り込めない担当の交代は、担当を持つ古い管理サービスが行う。  # pyfltr: allow-comment
                        return functools.partial(
                            conversation.forward, "start", {"handoff_from": predecessor, "model_type": model_type, **override}
                        )
                operation: Callable[[], Awaitable[manager_types.HandoffStarted]] = (
                    functools.partial(runner_client.hand_off, _manager(), predecessor, model_type=model_type, **override_args)
                    if agents_db.is_agent_id(predecessor)
                    else functools.partial(_manager().start_handoff, handoff_from, model_type=model_type, **override_args)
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
                    Check.MISTAKE.explain("handoff_record_onlyにはhandoff_fromが必要です"), next_action=HANDOFF_FROM_DESCRIPTION
                )
            launch_mode = mode or agents_server_tools.default_start_mode(
                subagent_md_path=subagent_md_path, prompt=prompt, whole_contract_path=whole_contract_path
            )
            ignored_contract = whole_contract_path is not None and launch_mode in {"explore", "write", "shell"}
            contract_path = None if ignored_contract else whole_contract_path
            inputs = {
                "subagent_md_path": subagent_md_path,
                "extra_params": extra_params,
                "prompt": prompt,
                "command": command,
                "summary_policy": summary_policy,
                "whole_contract_path": contract_path,
            }
            launch_label = launch_requests.normalize_start_label(label)
            launch_requests.validate_start_label(launch_label)
            if cwd is None:
                launch_requests.require_start_cwd()
            launch_requests.validate_start_inputs(launch_mode, model_type=model_type, label=launch_label, **inputs)
            if prompt is not None:
                validate_prompt(prompt)
            assert cwd is not None
            launch: manager_types.NewLaunch = {
                **inputs,
                "cwd": cwd,
                "mode": launch_mode,
                "label": launch_label,
                "startup_profile": startup_profile,
            }
            default_type = agents_server_tools.START_MODE_MODEL_TYPES.get(launch_mode)
            warnings = (
                []
                if launch_mode == "task"
                else await check_model_override(
                    _manager(),
                    model_type or default_type,
                    reason=model_override,
                    evidence=model_override_evidence,
                    launch=launch,
                    launch_kind=launch_mode,
                    fallback_phase=default_type,
                )
            )
            scopes.enter_context(startup_features.selection(startup_profile))
            scopes.enter_context(state.MODEL_OVERRIDE_RECORD.set(warnings[0]["message"] if warnings else None))
            scopes.enter_context(
                session_launchers.START_OBSERVATION.set(session_launchers.valid_start_observation(start_observation))
            )
            handoff_path = None
            contract_warning: str | None = None
            ci_fix = False
            replacement_head = None
            start_operation: Callable[[], Awaitable[manager_types.Started]]

            def started(
                resolved: str, body: str, *, launch_kind: state.LaunchKind, **options: Any
            ) -> Callable[[], Awaitable[manager_types.Started]]:
                manager = _manager()
                legacy = (
                    functools.partial(manager.start, resolved, body, cwd, launch_kind=launch_kind, **options)
                    if direct_context.current() is None
                    else None
                )
                return functools.partial(
                    runner_client.start, manager, launch_kind, body, cwd, model_type=resolved, legacy=legacy, **options
                )

            if launch_mode == "task":
                assert subagent_md_path is not None
                params = await run_file_operation(launch_requests.task_start_inputs, subagent_md_path, extra_params or {}, cwd)
                launcher = await run_file_operation(_manager().launcher_session_id)
                task_model_type, task_prompt, launch_kind, handoff_path = await run_file_operation(
                    launch_requests.task_document_request,
                    subagent_md_path,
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
                document = launch_requests.resolve_task_document_path(subagent_md_path).resolve()
                warnings = await check_model_override(
                    _manager(),
                    resolved_type,
                    default_type=task_model_type,
                    reason=model_override,
                    evidence=model_override_evidence,
                    launch={**launch, "subagent_md_path": str(document)},
                    launch_kind=launch_kind,
                )
                context = await run_file_operation(_manager().launcher_record_context)
                role = pathlib.PurePath(subagent_md_path).name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
                lane_label = await run_file_operation(lane_naming.role_label, cwd, role, params)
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
                assert prompt is not None and model_type is not None
                launcher = await run_file_operation(_manager().launcher_session_id)
                delegate_prompt, handoff_path = await run_file_operation(
                    launch_requests.delegate_request,
                    prompt,
                    whole_contract_path=contract_path,
                    launcher_session_id=launcher,
                )
                contract_warning = await run_file_operation(
                    launch_requests.whole_contract_lifetime_warning,
                    whole_contract_path=contract_path,
                    launcher_session_id=launcher,
                )
                delegate_prompt = await subagent_contract.prepare_launch(delegate_prompt, prompt, warnings)
                start_operation = started(
                    model_type,
                    delegate_prompt,
                    launch_kind="delegate",
                    label=await run_file_operation(lane_naming.write_label, cwd, launch_label),
                    excluded_candidates=await run_file_operation(
                        _excluded_engine_candidates, model_type, excluded_engines or ()
                    ),
                )
            elif launch_mode in {"explore", "write"}:
                assert prompt is not None
                delivered = await subagent_contract.prepare_launch(prompt, prompt, warnings)
                if launch_mode == "write":
                    launch_label = await run_file_operation(lane_naming.write_label, cwd, launch_label)
                start_operation = started(
                    model_type or tool_names.START_MODE_MODEL_TYPES[launch_mode],
                    delivered,
                    launch_kind=launch_mode,
                    label=launch_label,
                )
            else:
                assert command is not None and summary_policy is not None
                validate_shell_request(command, summary_policy)
                start_operation = started(
                    model_type or tool_names.START_MODE_MODEL_TYPES[launch_mode],
                    shell_prompt(command, summary_policy),
                    launch_kind="shell",
                    label=launch_label if launch_label is not None else launch_requests.shell_default_label(command),
                )

            async def execute() -> dict[str, Any]:
                response = await start_operation()
                if ci_fix:
                    await run_file_operation(lane_records.mark_ci_fix, pathlib.Path(cwd))
                if warnings:
                    response.setdefault("warnings", []).extend(warnings)
                if contract_warning is not None:
                    response.setdefault("warnings", []).append({"scope": "work-contract", "message": contract_warning})
                if replacement_head is not None:
                    response.setdefault("warnings", []).append({"scope": "startup-input", "message": replacement_head})
                if ignored_contract:
                    response.setdefault("warnings", []).append(
                        {
                            "scope": "startup-input",
                            "message": f"`whole_contract_path`は軽量起動（mode={launch_mode}）で使わないため無視しました",
                        }
                    )
                public = public_start_response(response)
                if handoff_path is not None:
                    public["handoff_record_path"] = str(handoff_path)
                return dict(public)

            return execute

        with contextlib.ExitStack() as scopes:
            with confirm_before_creation("start_inputs") if handoff_from is None else contextlib.nullcontext():
                execute = await prepare(scopes)
            service = service_managers()
            if service is not None and service.review_on_start is not None:
                service.review_on_start(subagent_md_path)
            return await execute()

    mcp.confirm_start_argument_boundary()
    # 実記録で多い`mode=delegate`の`model_type`欠落を、呼び出し前に読まれるスキーマで示す。 pyfltr: allow-comment
    mcp.require_when(
        "start",
        {"properties": {"mode": {"const": "delegate"}}, "required": ["mode"]},
        {"properties": {"model_type": {"type": "string", "minLength": 1}}, "required": ["model_type"]},
    )

    class _HandoffOptions(TypedDict, total=False):
        model_override: str
        model_override_evidence: str
        record_only: bool
        cwd: str
        instruction: str

    class _ReplyOptions(TypedDict, total=False):
        contract_changes: dict[str, str]
        new_assignment: bool
        delivery_id: str

    @mcp.tool(
        name="send_message",
        title="委譲sessionへの指示の追送",
        description=SEND_MESSAGE_DESCRIPTION,
        annotations=ToolAnnotations(destructive_hint=False),
        structured_output=True,
    )
    async def send_message(
        session_id: Annotated[str, Field(description=SESSION_ID_DESCRIPTION)],
        prompt: Annotated[str | None, Field(description=SEND_MESSAGE_PROMPT_DESCRIPTION)] = None,
        timeout: Annotated[
            float, Field(description=SEND_MESSAGE_TIMEOUT_DESCRIPTION)
        ] = service_forward_delivery.DEFAULT_SEND_MESSAGE_TIMEOUT,
        instruction: Annotated[str | None, Field(description=SEND_MESSAGE_INSTRUCTION_DESCRIPTION)] = None,
        extra_params: Annotated[dict[str, str] | None, Field(description=SEND_MESSAGE_EXTRA_PARAMS_DESCRIPTION)] = None,
        message: Annotated[str | None, Field(description=SEND_MESSAGE_MESSAGE_DESCRIPTION)] = None,
        contract_changes: Annotated[dict[str, str] | None, Field(description=SEND_MESSAGE_CONTRACT_CHANGES_DESCRIPTION)] = None,
        supplement: Annotated[
            str | None, Field(description=parameter_description("定型指示にだけ添える説明。名前付き入力と別。"))
        ] = None,
        new_assignment: Annotated[
            bool,
            Field(
                description="終了済みの担当の会話を続けず、別の仕事を後任に渡すならtrue。前任に配送せず、記録からの引き継ぎを案内する。"
            ),
        ] = False,
        delivery_id: Annotated[
            str | None, Field(min_length=1, max_length=200, description=SEND_MESSAGE_DELIVERY_ID_DESCRIPTION)
        ] = None,
        previous_result_body: Annotated[
            Literal["inline", "path"], Field(description=SEND_MESSAGE_PREVIOUS_RESULT_BODY_DESCRIPTION)
        ] = "inline",
    ) -> dict[str, Any]:
        from agent_toolkit._agents_server.responses import (
            public_send_message_response,
            refer_long_previous_result,
        )

        conversation = direct_context.current()
        agent_id = session_id
        if conversation is not None and not agents_db.is_agent_id(session_id):
            agent_id = await _classified_send(conversation.adopt(session_id)) or session_id
        if agents_db.is_agent_id(agent_id):
            return await _classified_send(
                runner_client.call(
                    "send_message",
                    {
                        "session_id": agent_id,
                        "prompt": prompt if prompt is not None else message,
                        "timeout": timeout,
                        "instruction": instruction,
                        "extra_params": extra_params,
                        "contract_changes": contract_changes,
                        "supplement": supplement,
                        "new_assignment": new_assignment,
                        "delivery_id": delivery_id,
                    },
                )
            )
        if message is not None:
            if prompt is not None:
                raise delivery_class.annotate(
                    delivery_class.mark(
                        ActionableError(
                            Check.MISTAKE.explain(
                                "promptとmessageは同じ本文の別名であり、同時には指定できません。配送していません。"
                            ),
                            next_action="本文をpromptだけに入れて同じsession_idのsend_messageを再実行する",
                        ),
                        delivery_class.REJECTED,
                    )
                )
            prompt = message
        if conversation is not None:
            return await _classified_send(
                conversation.forward(
                    "send_message",
                    {
                        "session_id": session_id,
                        "prompt": prompt,
                        "timeout": timeout,
                        "instruction": instruction,
                        "extra_params": extra_params,
                        "contract_changes": contract_changes,
                        "supplement": supplement,
                        "new_assignment": new_assignment or None,
                        "delivery_id": delivery_id,
                        "previous_result_body": previous_result_body,
                    },
                )
            )
        if (
            instruction is None
            and extra_params is None
            and contract_changes is None
            and supplement is None
            and not new_assignment
            and delivery_id is None
        ):
            response = await _classified_send(_manager().send_message(session_id, prompt, timeout))
        else:
            options: _ReplyOptions = {}
            if contract_changes is not None:
                options["contract_changes"] = contract_changes
            if new_assignment:
                options["new_assignment"] = True
            if delivery_id is not None:
                options["delivery_id"] = delivery_id
            response = await _classified_send(
                _manager().send_message(
                    session_id,
                    prompt,
                    timeout,
                    instruction=instruction,
                    extra_params=extra_params,
                    supplement=supplement,
                    **options,
                ),
            )
        recipient = _manager().launcher_session_id() if response.get("previous_result") else None
        public = public_send_message_response(response, recipient=recipient)
        if previous_result_body == "inline" or "previous_result" not in public:
            return public
        return await run_file_operation(refer_long_previous_result, public, session_id, recipient)

    @mcp.tool(
        name="collect_handoff",
        title="引き継いだ子sessionの通知・結果の回収",
        description=(
            "後任が子の作業を起動し直さずに続けられるよう、同じ管理サービスで正式に引き継いだ直属の子だけから通知または終了結果を1件回収する。"
            "初回はcollection_seq=1を控えてから送る。応答欠落時と通知・結果を含まないrunningでは、同じ番号で再照会する。"
            "通知・終了結果を受領して次へ進む時だけ番号に1を足す。expiredなら対象がないか保持期限切れのため、その照会を終え、応答に`next_action`があれば従う。"
            "番号を省く旧形式では応答欠落後の再取得はできない。"
            "自分で起動した子の回収には従来どおり`atk agents wait`を使う。"
        ),
        structured_output=True,
    )
    async def collect_handoff(
        timeout: Annotated[
            float,
            Field(
                ge=0,
                le=30,
                description=(
                    "呼出し開始から次の照会を待つ期限（秒）。0は1回照会し、先行する番号付き回収の終了は待たない。"
                    "照会を始めてからの排他を伴う読取・回収処理は期限で中断しない。"
                ),
            ),
        ] = 30,
        collection_seq: Annotated[
            int | None, Field(ge=1, le=9_007_199_254_740_991, description="後任ごとの回収番号。初回は1、再照会は同じ番号。")
        ] = None,
    ) -> dict[str, Any]:
        service = service_managers()
        if service is None or direct_context.current() is not None:
            return nothing_to_collect()
        deadline = asyncio.get_running_loop().time() + timeout
        return await service.poll_handoff_children(_manager(), deadline, collection_seq)

    @mcp.tool(
        name="kill",
        title="実行中turnの中断",
        description=(
            "実行中turnへ中断を要求し、指定時間まで終了を待つ。\n"
            "方針の訂正だけで済む時は中断せず`send_message`で伝え、作業の継続が不要な時か訂正が届かない時だけ使う。\n"
            "\n"
            "利用上限の解除待ちのsessionは、中断しなければ解除後に同じsessionで自動的に続行する。\n"
            "`timeout`の省略時は270秒を待機上限とし、`timeout=0`を指定すると、中断要求を配送した直後の状態を返す。\n"
            "timeoutに達した場合もsessionとbackend processは破棄しないため、"
            "`atk agents wait`で状態を確認してから次の操作を選ぶ。\n"
            "終了時の結果の保持期限を過ぎたsessionでは中断する実行中turnが無いため、`status`へ`expired`、`kill_requested`へ`false`を設定した応答を返す。\n"
            "`show`の`result_held`が真なら保留を確定し、以後の`send_message`を受け付ける。\n"
            "`stop=True`で未回収の本文を読み手へ残した場合、終了状態と中断情報だけを返す。本文は`atk agents wait`で回収する。\n"
            "`show`の`ownership`が`owner_lost`のsessionでは、登録簿のpidと起動時刻が一致する委譲先CLIだけを停止し、\n"
            "停止を確かめてから`interrupted`を返す。所有していたagents_serverのプロセスは止めない。以後の`send_message`は同じ会話を再開する。"
        ),
        annotations=ToolAnnotations(destructive_hint=True),
        structured_output=True,
    )
    async def kill(
        session_id: Annotated[str, Field(description=SESSION_ID_DESCRIPTION)],
        timeout: Annotated[
            float,
            Field(
                description=parameter_description(
                    "中断要求後に終了を待つ上限秒数。省略時は270秒。0を指定すると、中断要求を配送した直後の状態を返す。"
                )
            ),
        ] = state.DEFAULT_KILL_TIMEOUT,
        stop: Annotated[
            bool,
            Field(
                description=parameter_description("中断を確認してsessionを破棄する。保持した本文はatk agents waitで回収する。")
            ),
        ] = False,
        force: Annotated[
            bool, Field(description=parameter_description("委譲先CLIと子孫を即時停止し、終了を確認する。"))
        ] = False,
    ) -> dict[str, Any]:
        if agents_db.is_agent_id(session_id):
            return await runner_client.call(
                "kill", {"session_id": session_id, "timeout": timeout, "stop": stop, "force": force}
            )
        if (conversation := direct_context.current()) is not None:
            return await conversation.kill(session_id, timeout, stop=stop, force=force)
        result = (
            await _manager().kill(session_id, timeout, stop, force=True)
            if force
            else await _manager().kill(session_id, timeout, stop)
        )
        if result_projection.is_finalized_wait_statement(result) or (
            not stop and result_projection.has_unobserved_children(result)
        ):
            return result_projection.with_result_next_action(result, result.get("label"))
        return result

    @mcp.tool(
        name="stop",
        title="終了済みsessionの破棄",
        description=(
            "再開する予定の無い終了済みsessionを明示的に破棄する。\n"
            "\n"
            "statusLineの表示対象と`list`の応答から除き、backendがsession専用に保持する資源を解放する。\n"
            "実行中turnを持つsessionは破棄しない。中断が必要な場合は先に`kill`を発行する。\n"
            "破棄後も同じ`session_id`への`send_message`で会話を暗黙再開できる。\n"
            "成功時は空のオブジェクトを返し、失敗は例外で示す。"
        ),
        annotations=ToolAnnotations(destructive_hint=True),
        structured_output=True,
    )
    async def stop_session(session_id: Annotated[str, Field(description=SESSION_ID_DESCRIPTION)]) -> dict[str, Any]:
        if agents_db.is_agent_id(session_id):
            return await runner_client.call("stop", {"session_id": session_id})
        if (conversation := direct_context.current()) is not None:
            return await conversation.release(session_id)
        return dict(await _manager().stop(session_id))

    @mcp.tool(
        name="list",
        title="委譲sessionの一覧",
        description=(
            "保持中のsessionの状態を開始順に返す。\n"
            "\n"
            "各sessionの`session_id`・`status`と現在の`engine`・`model`・`effort`を返す。\n"
            "稼働中のsessionへ最終活動時刻からの経過秒数`seconds_since_activity`を加える。\n"
            "ClaudeとCodexのAPI再試行中は`api_error`に種別、HTTPステータスと経過秒を返す。\n"
            "Claudeの`api_retry`が示す次の再試行予定時刻は`retry_at`へ返す。\n"
            "Claude Codeの利用上限（Weekly limitと5時間）の解除待ちでは`api_error.type`が`usage_limit`となり、\n"
            "種類の`limit_type`と解除予定時刻の`resets_at`も返す。\n"
            "解除待ちのsessionは解除後に同じsessionで作業を続ける。\n"
            "起動条件は`show`で取得する。\n"
            "結果本文は返さないため、終了の観測と結果の受領には`atk agents wait`を使う。\n"
            "表示範囲を指定しない場合は、未回収結果を持たない終了済みまたは`expired`のsessionを除く。\n"
            "全件が必要な場合は`include_terminated`へ真を渡す。破棄してから日が経ったため省いた件数は`released_omitted`へ返す。\n"
            "保持していた`session_id`を失った場合の回復と、並行する委譲先の残作業の把握へ用いる。"
        ),
        # pyfltr: allow-comment -- 保持期限の失効を先に観測するだけなので、接続断後の再照会を許せる。
        annotations=ToolAnnotations(read_only_hint=True),
        structured_output=True,
    )
    async def list_sessions(
        include_terminated: Annotated[
            bool,
            Field(description=parameter_description("真のとき、未回収結果を持たない終了済みと`expired`のsessionも返す。")),
        ] = False,
        predecessor_session_id: Annotated[str | None, Field(description="指定時は引き取り可能な前任の子を調べる。")] = None,
    ) -> dict[str, Any]:
        if (conversation := direct_context.current()) is not None:
            if predecessor_session_id is not None:
                return await conversation.transfer(predecessor_session_id, None, inspect=True)
            return await conversation.listing(include_terminated)
        if predecessor_session_id is not None:
            raise ActionableError("前任の照会には共有管理サービスが必要です", next_action="agents_serverへの接続を確認する")
        manager = _manager()
        response = await manager.list_sessions(include_terminated=include_terminated)
        response["queried_server_instance"] = session_registry.owner_server_instance()
        service = service_managers()
        if service is not None:
            foreign = await service.other_generation_sessions(manager, include_terminated=include_terminated)
            listed = {item["session_id"] for item in response["sessions"]}
            response["sessions"].extend(item for item in foreign["sessions"] if item["session_id"] not in listed)
            if foreign["unreachable"]:
                response["unreachable_generations"] = foreign["unreachable"]
            response["sessions"] = await service.logical_children(
                manager, response["sessions"], include_terminated=include_terminated
            )
            await service.annotate_foreign_owners(response["sessions"])
        if service is not None and (generations := await service.generations()):
            response["server_generations"] = generations
        response["sessions"].extend(await run_file_operation(runner_client.listed, manager, include_terminated))
        add_activity_summary(response, activity_summary(response["sessions"]))
        return response

    @mcp.tool(
        name="show",
        title="委譲sessionの詳細",
        description=(
            "1件のsessionについて、コンテキストの復旧またはトラブルシューティング用の詳細を返す。\n"
            "\n"
            "`verbose`を指定しない場合は識別名、起動prompt、cwd、種別、model_type、status、結果の有無および進行中の停滞診断を返す。\n"
            "`model_type`は工程別設定の種別名、または起動ツールの`model_type`へ渡した候補列である。\n"
            "停滞診断の`seconds_since_activity`はツール呼び出しを含む最後の活動からの経過秒数であり、停滞の可能性はこの値で判定する。\n"
            "ClaudeとCodexのAPI再試行中は`api_error`に種別、HTTPステータスと経過秒を返す。\n"
            "Claudeの`api_retry`が示す次の再試行予定時刻は`retry_at`へ返す。\n"
            "Claude Codeの利用上限（Weekly limitと5時間）の解除待ちでは`api_error.type`が`usage_limit`となり、\n"
            "種類の`limit_type`と解除予定時刻の`resets_at`も返す。\n"
            "解除待ちのsessionは解除後に同じsessionで作業を続ける。\n"
            "`status`が`running`で未完了のツール呼び出しがある場合は、`active_tool_uses`へ各呼び出しの種別、開始時刻および入力の要約を返す。\n"
            "前回の照会と同じ呼び出しが同じ開始時刻で続いている場合も、長時間のコマンドの実行中として扱う。\n"
            "`status`が`running`で、このsessionが`start`で起動し終了をまだ観測していない子sessionがある場合は、\n"
            "安定した順序の`live_child_sessions`（`session_id`と`cwd`の対）を返す。\n"
            "この一覧は子の終了を観測するまで残るため、子が稼働中である根拠にしない。\n"
            "子の状態は、子の`session_id`を渡した`show`の`status`と`seconds_since_activity`で判定する。\n"
            "`cwd`を解決できない識別子は`live_child_session_ids_without_cwd`へ分けて返し、その識別子へは追送と打ち切りを発行できない。\n"
            "`result_held`が真のsessionは、委譲先のモデルのturnが終わり、\n"
            "バックグラウンドタスクまたは子sessionの終了か利用上限の解除を待って結果を保留している。\n"
            "活動が止まるため`seconds_since_activity`が増えても停滞を意味しない。追跡中のバックグラウンドタスクは`live_background_tasks`\n"
            "（`task_id`・`task_type`・`description`・`seconds_since_start`）で返す。\n"
            "バックグラウンドタスクの後の結果が不要なら`kill`で保留中の結果を受け取れる。\n"
            "完了通知が届かない保留は、背景実行のBashの上限に余裕を加えた期限で打ち切る。\n"
            "Claude Codeで環境変数を設定しない場合の上限は2時間。\n"
            "子session・バックグラウンドタスクの完了待ちの保留は追送では確定しない。\n"
            "待機表明の保留を確定した結果は`error`の`heldResultFinalized`が真で、再開したturnの結果ではない。\n"
            "残ったバックグラウンドタスクは`unfinishedBackgroundTasks`、子sessionは\n"
            "`unobservedSessions`に識別子を持つ。`unobservedSessions`だけでは保留の確定と区別できない。\n"
            "終了したsessionが空でない`error`を保持する場合は、`error`を返す。失敗の原因と次の操作の判断に使える。\n"
            "共有の登録簿だけから復元したsessionは`error`を保持しないため返さず、原因は`atk agents wait`の終了行で受け取る。\n"
            "ただし所有するagents_serverが終了を公開せずに終了し、turnを実行するプロセスも存在しないsessionは、\n"
            "`status`を`interrupted`とし、`error`の`interruptionReason`が`owner_processes_exited`を示す。\n"
            "所有するagents_serverの停止で中断したturnは`interruptionReason`が`owner_server_stopped`を示す。\n"
            "所有するagents_serverが状態を公開しなくなった後も委譲先CLIが生存するsessionは`status`を`running`とし、\n"
            "`ownership`へ`owner_lost`、`recorded_processes`、`owner_root_session_id`、`stranded_notice_count`と\n"
            "終了を待つか`kill`の後に`send_message`する`next_action`を返す。旧ルートに残った通知は`notices`で返す。\n"
            "中断の`error`は`diagnostics`へ、そのturnを所有したサーバー起動単位の終了診断への参照を持つ。\n"
            "`diagnostics.status`は`collected`（終了の記録あり）、`incomplete`（記録はあるが終了を示す記録が無く原因を判断できない）、\n"
            "`not_collected`（終了診断の導入前の記録）、`missing`、`unreadable`のいずれかで、`next_action`が読み取り操作を示す。\n"
            "過去に中断したturnがあるsessionは、再開・解放の後も`interrupted_turns`へturn番号・理由・`diagnostics`の組を返す。\n"
            "`delivery`には配送状態（`accepted`・`not_delivered`・`reserved`・`unconfirmed`）と`next_action`が入る。\n"
            "終了時の結果本文は返さないため、受領には`atk agents wait`を使う。"
        ),
        annotations=ToolAnnotations(read_only_hint=True),
        structured_output=True,
    )
    async def show_session(
        session_id: Annotated[str, Field(description=SESSION_ID_DESCRIPTION)],
        verbose: Annotated[
            bool,
            Field(
                description=parameter_description(
                    "真のとき、engine、model、effort、開始・更新時刻、turn番号および解決可能なroot sessionも返す。"
                )
            ),
        ] = False,
        delivery_id: Annotated[
            str | None,
            Field(
                min_length=1,
                max_length=200,
                description=parameter_description("指定時は、その配送IDの配送結果を`delivery`へ返す。"),
            ),
        ] = None,
    ) -> dict[str, Any]:
        if agents_db.is_agent_id(session_id):
            return await run_file_operation(runner_client.shown, session_id, verbose, delivery_id)
        if (conversation := direct_context.current()) is not None:
            return await conversation.show(session_id, delivery_id)
        await _manager().take_over_orphaned_session(session_id)
        if delivery_id is None:
            return await _manager().show_session(session_id, verbose=verbose)
        return await _manager().show_session(session_id, verbose=verbose, delivery_id=delivery_id)

    return start, send_message, collect_handoff, kill, stop_session, list_sessions, show_session
