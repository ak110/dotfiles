from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import os
import pathlib
import subprocess
import tempfile
import threading
from collections.abc import AsyncGenerator, Mapping
from typing import Annotated, Any, Literal

from mcp.types import CallToolRequestParams, InitializeRequestParams, ListToolsResult, ToolAnnotations
from pydantic import Field

from agent_toolkit._agents_server import (
    child_environment,
    direct_context,
    logging_config,
    manager_types,
    send_retry,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.mcp_transport import AgentsServerMCP
from agent_toolkit._agents_server.tool_descriptions import (
    KIND_MCP_INSTRUCTIONS,
    schema_text,
)
from agent_toolkit._common import (
    agents_db,
    agents_server_tools,
    delegated_session,
    function_hook_requests,
    mcp_environment,
    process_tree,
    response_language_check,
    runtime_environment,
)
from agent_toolkit._common import inherited_venv as _inherited_venv
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.send_to_user import (
    CLAUDE_TOOL_NAME,
    COMPLETION_KIND,
    COMPLETION_NEXT_ACTION,
    DELIVERED_NEXT_ACTION,
    UNKNOWN_DELIVERY_ACTION,
    normalize_completion_message,
    requests_decision,
)
lazy from agent_toolkit._agents_server import runner_wait
lazy from agent_toolkit._atk import child_atk
lazy from agent_toolkit._atk.loop_state import orchestrator_identity
lazy from agent_toolkit._atk.send_to_user_recovery import resend_guidance
lazy from agent_toolkit._atk.wi import operation_permissions
lazy from agent_toolkit._common import completion_exit, send_misdetection, sent_warnings
lazy from agent_toolkit._common.operation_approvals import request_display

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

_UI_DELEGATED = delegated_session.is_delegated(os.environ)


_UI_UNAVAILABLE_NEXT_ACTIONS: dict[str, dict[str, str]] = {
    "apply_runtime_changes": {
        "claude": (
            "反映は予約されていない。対話版のmodツール `mcp__agent-toolkit__reconnect_mcp` があれば自分でMCPを再接続する。"
            "なければユーザーに `/mcp` を案内する。"
            "プラグインは `/reload-plugins` を案内する。ホストUIのない実行（`claude -p`など）では次の起動から反映される"
        ),
        "codex": (
            "Codexには会話内modが無く、反映を予約できない。"
            "ユーザーへ、この会話を終了して`codex resume`で再開し、MCPサーバーとpluginを読み込み直すよう依頼する"
        ),
    },
    "compact_conversation": {
        "claude": "圧縮は予約されていない。ユーザーへ`/compact`の実行を依頼する",
        "codex": "Codexには会話内modが無く、圧縮を予約できない。ユーザーへ`/compact`の実行を依頼する",
    },
    "send_to_user": {
        "claude": "本文は表示されていない。同じ本文を最終応答に書く",
        "codex": "Codexには会話内modが無く、本文を表示できない。同じ本文を最終応答に書く",
    },
}


async def _ui_request(operation: str, inputs: dict[str, Any], *, original_message: str | None = None) -> dict[str, Any]:
    caller = runtime_environment.current()
    if _UI_DELEGATED if caller is None else delegated_session.is_delegated(caller.environment):
        raise ValueError(Check.OWNER.explain("メイン専用ツール。結果本文は委譲元へ最終応答で返せ。"))
    conversation = direct_context.caller()
    identifier = conversation.launcher_session_id()
    if identifier is None:
        raise ValueError("呼出元会話を解決できない。Claude CodeでMCPへ再接続する。")
    try:
        return await function_hook_requests.request(identifier, operation, inputs)
    except function_hook_requests.HookRequestRejected as error:
        if operation == "send_to_user" and error.resend:
            next_action = await run_file_operation(
                resend_guidance,
                identifier,
                original_message if original_message is not None else inputs.get("message"),
                tool_name=CLAUDE_TOOL_NAME,
                tool_use_id=inputs.get("tool_use_id"),
                kind=inputs.get("kind"),
                check=send_misdetection.rejection_check(str(error)),
            )
        elif operation == "send_to_user":
            next_action = _UI_UNAVAILABLE_NEXT_ACTIONS[operation]["claude"] if error.not_delivered else UNKNOWN_DELIVERY_ACTION
        elif operation == "apply_runtime_changes":
            next_action = (
                "先行の予約があればすぐにターンを終え、結果を待つ。通知を失った場合は、適用状況を確認してから再予約する"
            )
        else:
            raise
        raise ActionableError(str(error), next_action=next_action) from error
    except TimeoutError as error:
        if caller is None:
            is_codex = conversation.launcher_is_codex(identifier)
        else:
            is_codex = identifier == caller.environment.get("CODEX_THREAD_ID") and identifier != caller.environment.get(
                "CLAUDE_CODE_SESSION_ID"
            )
        host = "codex" if is_codex else "claude"
        next_action = (
            UNKNOWN_DELIVERY_ACTION
            if operation == "send_to_user" and not is_codex
            else _UI_UNAVAILABLE_NEXT_ACTIONS[operation][host]
        )
        raise ActionableError(str(error), next_action=next_action) from error


_TOOL_USE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("agents_server_tool_use_id", default=None)
"""Claude CodeがMCPリクエストの`_meta`へ渡す呼び出しのtool_use_id。 pyfltr: allow-comment(外部制約)"""


@contextlib.asynccontextmanager
async def _request_scope(params: CallToolRequestParams) -> AsyncGenerator[None]:
    tool_use_id = (params.meta or {}).get("claudecode/toolUseId")
    token = _TOOL_USE_ID.set(tool_use_id if isinstance(tool_use_id, str) and tool_use_id else None)
    try:
        yield
    finally:
        _TOOL_USE_ID.reset(token)


_DELEGATED_INSTRUCTIONS = (
    "委譲は`atk agents start`・`atk agents send-message`・`atk agents wait`で行う。"
    "起動した担当は、`wait`で終了を受け取るか`atk agents kill`で止めてからターンを終える。"
)

_ORCHESTRATOR_INSTRUCTIONS = (
    "委譲は`atk agents start`・`atk agents send-message`で行う。"
    "起動した担当の終了と結果は、スーパーバイザーが本文つきの伝言で届ける。"
    "`atk agents wait`で待たず、要る起動と記録を済ませたらターンを終える。結果が不要な担当は`atk agents kill`で止める。"
)

_MAIN_INSTRUCTIONS = (
    "担当（Codex・Claude・Antigravity・OpenCodeの委譲先）の起動・追送・中断・破棄・引き取りは、"
    "シェルのコマンド`atk agents`で行う。\n"
    "- 起動: `atk agents start '<依頼本文>'`。定型作業は`--role <役割名>`、読み取りだけの調査・決まった内容の書き込み・"
    "コマンドの実行は`--role explore`・`write`・`shell`を付ける。終了した前任からの交代は`--handoff-from <前任のID>`を使う。\n"
    "- 追送と中断: `atk agents send-message <ID> '<本文>'`、`atk agents kill <ID>`。\n"
    "- 終了と結果本文: 引数なしの単独コマンド`atk agents wait`。残りの担当は同じコマンドを再発行して待つ。\n"
    "起動した担当と、新しい指示を送った担当は、`atk agents wait`で終わりを受け取るか、結果が不要なら`atk agents kill`で止める。"
    "どちらもせずにターンを終えると、その結果を受け取る主体が残らない。\n"
    "引数は`atk agents <操作> --help`で確かめる。\n"
    "Codexで、シェルの`atk agents`がサンドボックスの`Read-only file system`で失敗し、承認も求められない時は、"
    "保存先を変えて試さず、同じ引数をこのサーバーの`atk_agents`へ渡す。\n"
    "このサーバーのほかのツールは、会話そのものに作用する操作（操作の承認、ユーザー画面への表示、圧縮、変更の反映）だけを行う。"
)


def instructions_for(environment: Mapping[str, str]) -> str:
    if not delegated_session.is_delegated(environment):
        text = _MAIN_INSTRUCTIONS
    elif orchestrator_identity.ends_are_delivered(
        delegated_session.current_conversation_session_id(environment), environment.get(agents_db.AGENT_ENV)
    ):
        text = _ORCHESTRATOR_INSTRUCTIONS
    else:
        text = _DELEGATED_INSTRUCTIONS
    return schema_text(text, kind=KIND_MCP_INSTRUCTIONS)


_REMOVED_TOOLS = {
    "start": "start",
    "start_submit": "start-submit",
    "start_status": "start-status",
    "send_message": "send-message",
    "kill": "kill",
    "stop": "stop",
    "list": "list",
    "show": "show",
    "transfer_ownership": "transfer-ownership",
    "collect_handoff": "wait",
}


def removed_tool(name: str) -> ActionableError | None:
    """更新の前から開いている会話は、以前のツールの一覧を持ち続ける。 pyfltr: allow-comment(外部制約)"""
    if (command := _REMOVED_TOOLS.get(name)) is None:
        return None
    return ActionableError(
        Check.MISTAKE.explain(f"MCPの`{name}`はなくなったため、何も実行していません。担当の操作は`atk agents`で行います"),
        next_action=f"シェルで`atk agents {command}`を使う。引数は`atk agents {command} --help`で確かめる",
    )


_CODEX_CLIENT = "codex-mcp-client"
_UNSANDBOXED_ATK = agents_server_tools.UNSANDBOXED_ATK
"""Codexのサンドボックスが`workspace-write`だと、シェルの`atk`は状態の書き込みも担当のプロセスの起動もできない。
`sandbox_workspace_write.writable_roots`を足しても`atk agents start`は終わらず、承認の記録まで書き込みを許すことになる
（2026-12-25、Codex 0.180で確認）。 pyfltr: allow-comment(判断の理由)
"""

_MAIN_ONLY_TOOLS = frozenset(
    {"send_to_user", "send_to_user_preflight", "compact_conversation", "apply_runtime_changes", _UNSANDBOXED_ATK}
)


async def list_tools_for(environment: Mapping[str, str], client: InitializeRequestParams | None = None) -> ListToolsResult:
    listed = await mcp.list_tools()
    if delegated_session.is_delegated(environment):
        listed = [tool for tool in listed if tool.name not in _MAIN_ONLY_TOOLS]
    elif client is None or client.client_info.name != _CODEX_CLIENT:
        listed = [tool for tool in listed if tool.name != _UNSANDBOXED_ATK]
    return ListToolsResult(tools=listed)


mcp = AgentsServerMCP(
    "agents_server",
    instructions=instructions_for(os.environ),
    request_scope=_request_scope,
)


@mcp.tool(
    name="send_to_user_preflight",
    title="完了報告の事前確認",
    description="メイン専用。引数なしで未読・未回収を確認する。改善点や見送りのある報告は送信前にdraftを渡し、処置や現物確認の漏れを調べる。送信は行わない。",
    annotations=ToolAnnotations(read_only_hint=True),
)
async def send_to_user_preflight(
    checked: Annotated[bool, Field(description="PreToolUse専用。呼出元は指定しない。")] = False,
    ready: Annotated[bool, Field(description="PreToolUse専用。未読・未回収がなければ真。")] = False,
    draft: Annotated[str | None, Field(description="送信前に改善点や見送りを確認する報告の原稿。")] = None,
) -> dict[str, Any]:
    del draft
    caller = runtime_environment.current()
    if (_UI_DELEGATED if caller is None else delegated_session.is_delegated(caller.environment)) or not checked:
        raise ValueError(Check.MISTAKE.explain("完了報告の事前確認を証明できない。メイン会話でPreToolUseを有効にする。"))
    return dict(manager_types.Preflight(ready=ready))


@mcp.tool(
    name="send_to_user",
    title="ユーザー画面への本文表示",
    description=(
        "メイン専用。ターンの途中でもユーザーへ本文を届け、表示を確認できた本文だけを送達済みとして扱えるようにする。"
        "会話内modが表示を確認した場合だけ成功を返す。表示後の本文は再掲しない。"
    ),
    annotations=ToolAnnotations(destructive_hint=False),
)
async def send_to_user(
    message: Annotated[str | None, Field(description="表示する日本語のMarkdown本文。body_refとは排他的。")] = None,
    kind: Annotated[
        str | None,
        Field(
            description="後にツール呼び出しが続く完了報告では completion。それ以外は省略する。",
            json_schema_extra={"enum": ["completion", None]},
        ),
    ] = None,
    misdetection: Annotated[
        list[dict[str, str]] | None,
        Field(description="誤検出のときだけcheckとreasonを指定する。"),
    ] = None,
    body_ref: Annotated[str | None, Field(description="拒否通知に示されたこの会話の参照。messageとは排他的。")] = None,
) -> dict[str, Any]:
    caller = runtime_environment.current()
    if _UI_DELEGATED if caller is None else delegated_session.is_delegated(caller.environment):
        raise ValueError(Check.OWNER.explain("メイン専用ツール。結果本文は委譲元へ最終応答で返せ。"))
    if (message is None) == (body_ref is None):
        raise ValueError(Check.MISTAKE.explain("messageとbody_refの一方だけを指定する。本文は表示していない。"))
    if message is None:
        raise ValueError(
            Check.MISTAKE.explain("保存本文の事前検査を確認できない。送達のPreToolUseを有効にする。本文は表示していない。")
        )
    tool_use_id = _TOOL_USE_ID.get()
    claims, error = send_misdetection.parse(misdetection)
    session_id = direct_context.caller().launcher_session_id()
    retry = send_misdetection.retry_checks(claims)
    if not error and retry and retry - send_misdetection.rejection_sources(session_id or "", retry, message).keys():
        error = "同じ本文と判定の未送達記録を確認できない。"
    if error:
        claims, retry = [], set()
    misdetection_warning = f"誤検出の申告は受理しなかった: {error}" if error else ""
    rejection: tuple[str, str] | None = None
    if "decision-request" not in retry and requests_decision(message):
        rejection = (
            "decision-request",
            "報告に判断を求める文があるため表示していない。確定した事実と採用済みWIを照合し、既決なら適用し、技術判断は自分で行う。"
            "必要な問いだけを報告から分け、agent-toolkit:confirm-with-userの「手段の選択」に従う。",
        )
    elif (
        "response-language" not in retry
        and response_language_check.check_text(message)[0] is response_language_check.CheckOutcome.WARN
    ):
        rejection = ("response-language", "本文を日本語で書き直すまで画面へ表示していない。")
    if rejection:
        check, explanation = rejection
        action = await run_file_operation(
            resend_guidance,
            direct_context.caller().launcher_session_id(),
            message,
            tool_name=CLAUDE_TOOL_NAME,
            tool_use_id=tool_use_id,
            kind=kind,
            check=check,
        )
        raise ActionableError(
            Check.MISTAKE.explain(explanation + send_misdetection.retry_hint(check)),
            next_action=action,
        )
    guidance = ""

    visible = normalize_completion_message(message) if kind == COMPLETION_KIND else message
    inputs: manager_types.UserMessage = {"message": visible}
    if kind is not None:
        inputs["kind"] = kind
    if tool_use_id:
        inputs["tool_use_id"] = tool_use_id
    request = functools.partial(_ui_request, original_message=message)
    result, sources = await send_retry.deliver(request, dict(inputs), session_id, retry, message)
    if kind == COMPLETION_KIND:
        guidance += await run_file_operation(completion_exit.keep_delivered_report, session_id, result, visible)
    if (
        claims
        and session_id
        and not await run_file_operation(
            send_misdetection.record, session_id, claims, result.get("id") or tool_use_id, sources=sources
        )
    ):
        guidance += "\n本文は表示済みだが、誤検出の申告は記録できなかった。本文は再掲しない。"
    if result.get("ok") is True:
        result["next_action"] = COMPLETION_NEXT_ACTION if kind == COMPLETION_KIND else DELIVERED_NEXT_ACTION
    warnings = [text for text in (guidance, misdetection_warning) if text]
    if (
        warnings
        and tool_use_id
        and (session_id := direct_context.caller().launcher_session_id())
        and sent_warnings.stash(session_id, tool_use_id, warnings)
    ):
        pass
    elif warnings:
        reason = result.get("reason")
        unrelayed = [warning for warning in warnings if not isinstance(reason, str) or warning not in reason]
        if unrelayed:
            result["guidance"] = "\n".join(unrelayed)
    return result


@mcp.tool(
    name="permissions",
    title="操作権限の状態・要求・取消",
    description=(
        "操作の承認をユーザーが決めた範囲に限って準備・引き継ぎ・取消し、承認の範囲を超える操作を防ぐ。"
        "listで入力本文を除く一覧、getとrequest_idで1要求の全文を得る。"
        "prepare/adopt/revokeは要求の準備・子からの引き継ぎ・取消。承認や回答は書き込まない。scopeはonceかcount:N。"
    ),
    annotations=ToolAnnotations(destructive_hint=True),
)
async def permissions(
    action: Annotated[
        Literal["list", "get", "prepare", "adopt", "revoke"],
        Field(description="一覧・詳細取得・要求準備・所有子からの引き継ぎ・取消を選ぶ。承認は書き込まない"),
    ] = "list",
    request_id: Annotated[str | None, Field(description="list以外で対象とする要求ID")] = None,
    source_session: Annotated[
        str | None, Field(description="adoptで拒否を引き継ぐ、現在のManagerが所有する子のsession ID")
    ] = None,
    scope: Annotated[str | None, Field(description="prepareで表示する試行範囲。onceまたはcount:N")] = None,
) -> dict[str, Any]:
    conversation = direct_context.caller()
    identifier = conversation.launcher_session_id()
    if identifier is None:
        raise ValueError("呼出元会話を解決できない")
    if action == "list":
        if any(value is not None for value in (request_id, source_session, scope)):
            raise ValueError(Check.MISTAKE.explain("listはaction以外の入力を受け取らない"))
        return dict(await run_file_operation(operation_permissions.permission_status, identifier))
    if not request_id:
        raise ValueError(Check.MISTAKE.explain("request_idが必要"))
    if action != "prepare" and scope is not None:
        raise ValueError(Check.MISTAKE.explain("scopeはprepareだけに指定する"))
    if action != "adopt" and source_session is not None:
        raise ValueError(Check.MISTAKE.explain("source_sessionはadoptだけに指定する"))
    if action == "get":
        return dict(await run_file_operation(operation_permissions.permission_status, identifier, request_id=request_id))
    if action == "prepare":
        request = await run_file_operation(
            operation_permissions.prepare_request,
            identifier,
            request_id,
            scope="once" if scope is None else scope,
        )
    elif action == "adopt":
        owned = await direct_context.current().listing(include_terminated=True)
        if source_session is None or not any(child["session_id"] == source_session for child in owned["sessions"]):
            raise ValueError(Check.OWNER.explain("source_sessionが現在のManagerの所有する子ではない"))
        request = await run_file_operation(operation_permissions.adopt_request, identifier, source_session, request_id)
    elif action == "revoke":
        return await run_file_operation(operation_permissions.revoke_permission, identifier, request_id)
    else:
        raise ValueError(Check.MISTAKE.explain("actionはlist、get、prepare、adopt、revokeだけを指定する"))
    if request is None:
        raise ValueError(Check.OWNER.explain("要求が存在しないか、指定した範囲で準備・引き継ぎできない"))
    display = request_display(request)
    status = await run_file_operation(operation_permissions.permission_status, identifier, request_id=request["request_id"])
    if status["legacy_answers"]:
        display += "\n既存UWIの回答原文と出所:\n" + json.dumps(status["legacy_answers"], ensure_ascii=False, indent=2)
    return {"request": request, "display": display}


@mcp.tool(
    name="compact_conversation",
    title="会話圧縮の予約",
    description=(
        "メイン専用。会話圧縮を予約し、コンテキストの上限で作業が途切れる前に同じ会話を続けられるようにする。"
        "resumeを指定すると対話画面で圧縮成功後に次のターンを開始する。受付は完了ではない。"
    ),
    annotations=ToolAnnotations(destructive_hint=False),
)
async def compact_conversation(
    resume: Annotated[bool, Field(description="trueなら圧縮成功後に対話画面の次のターンを開始する")] = False,
) -> dict[str, Any]:
    inputs: manager_types.Compact = {"resume": resume} if resume else {}
    return await _ui_request("compact_conversation", dict(inputs))


@mcp.tool(
    name="apply_runtime_changes",
    title="同一会話への変更反映予約",
    description=(
        "メイン専用。プラグインの再読込とMCPの再接続を予約し、会話を終えずに変更したhook・MCPを同じ会話へ反映する。"
        "受理されたら別の作業を始めず、すぐに現在のターンを終える。反映後の通知で同じ会話の作業に戻る。"
        "受付は反映完了ではない。agents_server再接続で中断した子は既存の復旧経路で再開する。"
    ),
    annotations=ToolAnnotations(destructive_hint=False),
)
async def apply_runtime_changes(
    targets: Annotated[
        list[Literal["plugins", "agents_server"]], Field(min_length=1, description="pluginsとagents_serverから重複せず指定")
    ],
) -> dict[str, Any]:
    if len(set(targets)) != len(targets):
        raise ValueError(Check.MISTAKE.explain("targetsはpluginsとagents_serverから重複せず指定する"))
    return await _ui_request("apply_runtime_changes", dict(manager_types.RuntimeChanges(targets=list(targets))))


@mcp.tool(
    name=_UNSANDBOXED_ATK,
    title="サンドボックスの外での`atk agents`の実行",
    description=(
        "Codexのメイン専用。シェルの`atk agents`がサンドボックス（`workspace-write`など）の書き込みの制限で失敗し、"
        "承認も求められない時だけ、同じコマンドをサンドボックスの外で実行し、担当の起動・追送・待機・中断を続けられるようにする。"
        '例: シェルの`atk agents start --role explore \'<質問>\'`は、argsへ`["start", "--role", "explore", "<質問>"]`を渡す。'
        '`["wait"]`は約4分半で戻り、終わっていなければexit_codeが3になるので、同じ引数で呼び直す。'
        "シェルで実行できる時はシェルを使う。"
    ),
    annotations=ToolAnnotations(destructive_hint=True),
)
async def atk_agents(
    args: Annotated[list[str], Field(min_length=1, description="`atk agents`に続く引数。1つの引数を1つの要素にする。")],
    cwd: Annotated[
        str, Field(description="コマンドの作業ディレクトリの絶対パス。`-C`を省いた起動では、担当の作業場所にもなる。")
    ],
) -> dict[str, Any]:
    if not pathlib.Path(cwd).is_absolute() or not pathlib.Path(cwd).is_dir():
        raise ValueError(Check.MISTAKE.explain(f"cwdは実在するディレクトリの絶対パスで指定する: {cwd}"))
    environment = {**runtime_environment.environment(), "PYTHONPATH": str(child_atk.PLUGIN_ROOT)}
    cancelled = threading.Event()
    with tempfile.TemporaryDirectory(prefix="atk-agents-", ignore_cleanup_errors=True) as directory:
        receipt = pathlib.Path(directory) / "receipt.json"
        try:
            process = await asyncio.to_thread(
                process_tree.run_with_timeout,
                child_atk.argv(["agents", *args, *(("--receipt-file", str(receipt)) if args[0] == "wait" else ())]),
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                cancelled=cancelled,
            )
        finally:
            cancelled.set()
        # 取り消された呼び出しの出力は誰も読まないため、返す直前まで受領にしない。待ちを挟むと、その間の取り消しで失う。
        # pyfltr: allow-comment(判断の理由)
        runner_wait.receive(receipt)
    return {"exit_code": process.returncode, "stdout": process.stdout, "stderr": process.stderr}


def _prepare_child_environment() -> None:
    """Claude backendが渡す`ClaudeAgentOptions.env`は継承環境へ重なる仕様であり、キーの削除を表現できない。
    Codex backendのApp Server子プロセスも本プロセスの環境を継承する。 pyfltr: allow-comment(外部制約)
    """
    from agent_toolkit._agents_server import launch_requests

    launch_requests.capture_handoff_session()
    child_environment.prepare(os.environ)
    _inherited_venv.strip_inherited_venv(os.environ)
    mcp_environment.strip_conversation_context(os.environ)

    os.environ.pop(logging_config.LAUNCH_RECORD_ENV, None)


def _configure_logging() -> pathlib.Path:
    return logging_config.configure_logging()


def check_dependencies() -> int:
    from agent_toolkit._agents_server import claude as claude_backend

    _prepare_child_environment()
    log_path = _configure_logging()
    _LOG.info("agents_serverを起動します: mode=check-dependencies log=%s", log_path)
    try:
        claude_backend.check_dependencies()
    except BaseException:
        _LOG.exception("agents_serverが異常終了しました: mode=check-dependencies")
        raise
    else:
        _LOG.info("agents_serverが正常終了しました: mode=check-dependencies")
    finally:
        logging_config.close_logging()
    return 0
