from __future__ import annotations

import contextlib
import dataclasses
import functools
import pathlib
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict

from mcp.types import ToolAnnotations
from pydantic import Field

from agent_toolkit._agents_server import (
    delivery_uncertainty,
    direct_context,
    lane_naming,
    manager_types,
    start_inputs,
    state,
    subagent_contract,
    tool_arguments,
    tool_names,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.session_errors import CALLER_EXCLUDED_REASON
from agent_toolkit._agents_server.state import ModelCandidate
from agent_toolkit._agents_server.tool_descriptions import (
    SEND_MESSAGE_DESCRIPTION,
    START_DESCRIPTION,
    parameter_description,
    shell_prompt,
)
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import lane_records
from agent_toolkit._common import (
    agents_db,
    agents_server_tools,
    connection_limit,
    delivery_class,
    runtime_environment,
    startup_features,
    task_documents,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import runner_client

if TYPE_CHECKING:
    from agent_toolkit._agents_server.caller_conversation import CallerConversation
    from agent_toolkit._agents_server.mcp_transport import AgentsServerMCP

_SessionTool = Callable[..., Coroutine[Any, Any, dict[str, Any]]]


def tool_argument_types[**P, R](
    arguments: tuple[tool_arguments.Argument, ...],
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    def attach(function: Callable[P, R]) -> Callable[P, R]:
        function.__dict__["__signature__"] = tool_arguments.signature(arguments)
        return function

    return attach


def nothing_to_collect() -> dict:
    return {
        "status": "expired",
        "next_action": "引き継いだ未回収の子はない。前任が起動した子の結果がまだ要るなら、transfer_ownershipに"
        "predecessor_session_id=<前任のsession_id>を渡して引き取り、`atk agents wait`で受け取る",
    }


def _excluded_engine_candidates(model_type: str, engines: Iterable[str]) -> dict[ModelCandidate, str] | None:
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
        return None
    return {candidate: CALLER_EXCLUDED_REASON for candidate in candidates if candidate[0] in wanted}


def register_session_tools(
    mcp: AgentsServerMCP,
    _caller: Callable[[], CallerConversation],
) -> tuple[_SessionTool, _SessionTool, _SessionTool, _SessionTool, _SessionTool, _SessionTool, _SessionTool]:
    """sessionを操作するツールを登録する。

    応答の項目は起動の種類や状態で変わり、列挙すると保守の負担が大きいため、
    `outputSchema`で項目を列挙しない。 pyfltr: allow-comment(判断の理由)
    """

    async def launch(  # noqa: PLR0913 -- 起動の入力を1つずつ受け取る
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
        subscription_only: Literal["claude", "codex"] | None = None,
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
            if (excluded_engines or payg_only_engines) and (
                handoff_from is not None or mode in agents_server_tools.LIGHT_ROLES
            ):
                raise ActionableError(
                    Check.MISTAKE.explain("excluded_enginesとpayg_only_enginesは、軽い役割でない新規起動だけで指定できます"),
                    next_action="引き継ぎと軽い役割ではexcluded_enginesとpayg_only_enginesを省く",
                )
            if handoff_retry_failed is not None and handoff_from is None:
                raise ActionableError(
                    Check.MISTAKE.explain("前任の失敗を確認した引き継ぎだけを再試行できます"),
                    next_action="前任のshowとstart_statusで要求IDとfailedを確認してから、handoff_fromと共に指定する",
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
                    runner_client.hand_off, _caller(), predecessor, model_type=model_type, **override_args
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
                    Check.MISTAKE.explain("handoff_record_onlyにはhandoff_fromが必要です"),
                    next_action="終了した前任のsession_idを`handoff_from`へ渡す",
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
                    _caller(),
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
                return functools.partial(
                    direct_context.current().start, launch_kind, body, place, model_type=resolved, **options
                )

            if launch_mode == "task":
                assert subagent_md_path is not None
                placed, notes = await run_file_operation(
                    start_inputs.role_inputs, subagent_md_path, extra_params or {}, prompt, place
                )
                params = await run_file_operation(launch_requests.task_start_inputs, subagent_md_path, placed, place)
                launcher = await run_file_operation(_caller().launcher_session_id)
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
                    _caller(),
                    resolved_type,
                    default_type=task_model_type,
                    reason=model_override,
                    evidence=model_override_evidence,
                    launch={**launch, "subagent_md_path": str(document)},
                    launch_kind=launch_kind,
                )
                context = await run_file_operation(_caller().launcher_record_context)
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
                launcher = await run_file_operation(_caller().launcher_session_id)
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
                start_operation = started(
                    step,
                    delegate_prompt,
                    launch_kind="delegate",
                    label=await run_file_operation(lane_naming.write_label, place, launch_label),
                    excluded_candidates=await run_file_operation(_excluded_engine_candidates, step, excluded_engines or ()),
                )
            elif launch_mode in {"explore", "write"}:
                assert body is not None
                delivered = await subagent_contract.prepare_launch(body, body, warnings)
                if launch_mode == "write":
                    launch_label = await run_file_operation(lane_naming.write_label, place, launch_label)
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
                            "message": f"`whole_contract_path`は`role={launch_mode}`で使わないため無視しました",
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

    @mcp.tool(
        name="start",
        title="委譲sessionの開始",
        description=START_DESCRIPTION,
        annotations=ToolAnnotations(destructive_hint=False),
        structured_output=True,
    )
    @tool_argument_types(tool_arguments.START)
    async def start(cwd: str | None = None, **given: Any) -> dict[str, Any]:
        return await launch(**agents_server_tools.canonical_arguments({"cwd": cwd, **given}))

    mcp.confirm_start_argument_boundary()
    mcp.hide_arguments("start", tool_arguments.START)

    class _HandoffOptions(TypedDict, total=False):
        model_override: str
        model_override_evidence: str
        record_only: bool
        cwd: str
        instruction: str

    @mcp.tool(
        name="send_message",
        title="委譲sessionへの指示の追送",
        description=SEND_MESSAGE_DESCRIPTION,
        annotations=ToolAnnotations(destructive_hint=False),
        structured_output=True,
    )
    @tool_argument_types(tool_arguments.SEND)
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
            direct_context.current().forward(
                "send_message",
                {**arguments, "new_assignment": new_assignment or None},
            )
        )

    mcp.hide_arguments("send_message", tool_arguments.SEND)

    @mcp.tool(
        name="collect_handoff",
        title="引き継いだ子sessionの通知・結果の回収",
        description=(
            "更新の前の版が会話の後任へ示した手順のために残すツールで、この版では対象がなく、常にexpiredを返す。"
            "引き継いだ子の通知と終了結果も`atk agents wait`で受け取る。"
            "初回はcollection_seq=1を控えてから送る。応答欠落時と通知・結果を含まないrunningでは、同じ番号で再照会する。"
            "通知・終了結果を受領して次へ進む時だけ番号に1を足す。expiredなら対象がないか保持期限切れのため、"
            "その照会を終え、応答に`next_action`があれば従う。"
            "番号を省く旧形式では応答欠落後の再取得はできない。"
        ),
        annotations=ToolAnnotations(read_only_hint=True),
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
        del timeout, collection_seq
        return nothing_to_collect()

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
            "終了時の結果の保持期限を過ぎたsessionでは中断する実行中turnが無いため、`status`へ`expired`、"
            "`kill_requested`へ`false`を設定した応答を返す。\n"
            "`show`の`result_held`が真なら保留を確定し、以後の`send_message`を受け付ける。\n"
            "`stop=True`で未回収の本文を読み手へ残した場合、終了状態と中断情報だけを返す。"
            "本文は`atk agents wait`で回収する。\n"
            "`show`の`ownership`が`owner_lost`のsessionでは、登録簿のpidと起動時刻が一致する委譲先CLIだけを停止し、\n"
            "停止を確かめてから`interrupted`を返す。所有していたagents_serverのプロセスは止めない。"
            "以後の`send_message`は同じ会話を再開する。"
        ),
        annotations=ToolAnnotations(destructive_hint=True),
        structured_output=True,
    )
    @tool_argument_types(tool_arguments.KILL)
    async def kill(
        session_id: str, timeout: float = state.DEFAULT_KILL_TIMEOUT, stop: bool = False, force: bool = False
    ) -> dict[str, Any]:
        if agents_db.is_agent_id(session_id):
            return await runner_client.call(
                "kill", {"session_id": session_id, "timeout": timeout, "stop": stop, "force": force}
            )
        return await direct_context.current().kill(session_id, timeout, stop=stop, force=force)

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
    @tool_argument_types(tool_arguments.STOP)
    async def stop_session(session_id: str) -> dict[str, Any]:
        if agents_db.is_agent_id(session_id):
            return await runner_client.call("stop", {"session_id": session_id})
        return await direct_context.current().release(session_id)

    @mcp.tool(
        name="list",
        title="委譲sessionの一覧",
        description=(
            "保持中のsessionの状態を開始順に返す。\n"
            "\n"
            "保持していた`session_id`を失った時と、並行する委譲先の残作業を把握する時に使う。\n"
            "停滞の可能性は最後の活動からの経過秒数`seconds_since_activity`で見る。\n"
            "`api_error`がある間（APIの再試行中と、`type`が`usage_limit`の利用上限の解除待ち）は停滞ではない。"
            "利用上限の続け方は`atk agents wait`の`next_action`に従う。\n"
            "終了済みで未回収の結果がないsessionは省く（全件は`include_terminated`）。\n"
            "起動条件は`show`、終了の観測と結果本文は`atk agents wait`で受け取る。"
        ),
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
        conversation = direct_context.current()
        if predecessor_session_id is not None:
            return await conversation.transfer(predecessor_session_id, None, inspect=True)
        return await conversation.listing(include_terminated)

    @mcp.tool(
        name="show",
        title="委譲sessionの詳細",
        description=(
            "1件のsessionについて、コンテキストの復旧またはトラブルシューティング用の詳細を返す。\n"
            "\n"
            "担当が動いているか、追送が届いたか、なぜ止まったかを確かめる時に使う。\n"
            "停滞の可能性は、最後の活動からの経過秒数`seconds_since_activity`で見る。\n"
            "次の間は値が増えても停滞ではないため、止めずに待つ。\n"
            "- `result_held`が真: 委譲先のturnは終わり、バックグラウンドタスクか子sessionの"
            "終わりを待って結果を保留している。"
            "後の結果が不要なら`kill`で保留中の結果を受け取れる。\n"
            "- `api_error`がある: APIの再試行中か、`type`が`usage_limit`の利用上限の解除待ち（`resets_at`）である。"
            "利用上限の続け方は`atk agents wait`の`next_action`に従う。\n"
            "- `last_action`がコマンドの実行のまま続く: 長時間のコマンドの実行中のことがある。\n"
            "`delivery_id`を渡すと、追送の配送状態を`delivery`へ返す。\n"
            "失敗・中断・所有者の喪失などでは、原因を`error`、次の操作を`next_action`で返すので、それに従う。\n"
            "結果本文は返さないため、受領には`atk agents wait`を使う。"
        ),
        annotations=ToolAnnotations(read_only_hint=True),
        structured_output=True,
    )
    async def show_session(
        session_id: Annotated[str, Field(description=tool_arguments.SESSION_ID.description)],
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
        return await direct_context.current().show(session_id, delivery_id, verbose=verbose)

    return start, send_message, collect_handoff, kill, stop_session, list_sessions, show_session
