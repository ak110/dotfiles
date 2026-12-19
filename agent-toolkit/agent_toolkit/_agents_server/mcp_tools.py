"""agents_serverのMCPツールの定義と、MCPサーバーのlifespanおよび依存の確認。"""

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
import sys
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolRequestParams, CallToolResult, InputRequiredResult, TextContent, ToolAnnotations
from pydantic import Field

from agent_toolkit._agents_server import (
    child_environment,
    lifetime,
    logging_config,
    manager_types,
    send_retry,
    shared_roots,
    state,
    status_file,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.mcp_session_tools import register_session_tools
from agent_toolkit._agents_server.mcp_transport import AgentsServerMCP
from agent_toolkit._agents_server.service_start_requests import register_start_request_tools
from agent_toolkit._agents_server.tool_descriptions import (
    KIND_MCP_INSTRUCTIONS,
    schema_text,
)
from agent_toolkit._common import (
    delegated_session,
    function_hook_requests,
    mcp_environment,
    response_language_check,
    runtime_environment,
    runtime_inserted,
)
from agent_toolkit._common import inherited_venv as _inherited_venv
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.send_to_user import (
    CLAUDE_TOOL_NAME,
    COMPLETION_KIND,
    DELIVERED_NEXT_ACTION,
    UNKNOWN_DELIVERY_ACTION,
    normalize_completion_message,
    requests_decision,
)
lazy from agent_toolkit._atk.send_to_user_recovery import resend_guidance
lazy from agent_toolkit._atk.wi import operation_permissions
lazy from agent_toolkit._common import completion_exit, send_misdetection, sent_warnings
lazy from agent_toolkit._common.operation_approvals import request_display

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager import AgentsServerManager
    from agent_toolkit._agents_server.service_context import ServiceManagers


_MANAGER: AgentsServerManager | None = None
_SERVICE_MANAGERS: ServiceManagers | None = None
_UI_DELEGATED = delegated_session.is_delegated(os.environ)
_SELECTED_MANAGER: contextvars.ContextVar[AgentsServerManager | None] = contextvars.ContextVar(
    "agents_server_request_manager", default=None
)


def _default_manager() -> AgentsServerManager:
    global _MANAGER
    if _MANAGER is None:
        from agent_toolkit._agents_server.manager import AgentsServerManager

        _MANAGER = AgentsServerManager()
    return _MANAGER


def _manager() -> AgentsServerManager:
    return _SELECTED_MANAGER.get() or _default_manager()


# 会話内modが応答しない場合（ホストUIのない実行、mod未導入、Codex）の、要求とホストごとの回復操作。
# Codexには会話内modがなく、MCPサーバーとpluginは会話の起動時に読み込まれる。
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
    manager = _manager()
    identifier = manager.launcher_session_id()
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
            is_codex = manager.launcher_is_codex(identifier)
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


@contextlib.asynccontextmanager
async def _manager_lifespan(
    manager: AgentsServerManager, *, ready_for_requests: bool = False, shared_monitor: bool = False
) -> AsyncGenerator[None]:
    _LOG.info("manager activateを開始します")
    try:
        if shared_monitor:
            await manager.activate_async(shared_monitor=True)
        else:
            await manager.activate_async()
        await manager.prepare_delegation_recovery()
        if ready_for_requests:
            await manager.initialize_delegation_recovery()
            identifier = manager.launcher_session_id()
            root, _ = manager.status_owner()
            assert identifier is not None and root is not None
            await run_file_operation(shared_roots.write_root_alias, identifier, root)
    except BaseException:
        _LOG.exception("manager activateに失敗しました: stage=manager_activate")
        await manager.close()
        await run_file_operation(logging_config.flush_logging)
        raise
    _LOG.info("manager activateが完了しました")
    root_session_id, owner_status_file = manager.status_owner()
    logging_config.record_instance_event("bound", root_session_id=root_session_id, owner_status_file=owner_status_file)
    recovery = asyncio.create_task(manager.monitor_delegation_recovery())
    try:
        yield
    finally:
        _LOG.info("manager closeを開始します")
        try:
            try:
                recovery.cancel()
                await lifetime.wait_for_shutdown((recovery,))
            finally:
                await manager.close()
        except BaseException:
            _LOG.exception("manager closeに失敗しました: stage=manager_close")
            await run_file_operation(logging_config.flush_logging)
            raise
        _LOG.info("manager closeが完了しました")
        await run_file_operation(logging_config.flush_logging)


class _RequestManagers:
    """同じMCP接続から受けたCodexの会話を、所有者と終了処理ごとに分離する。"""

    def __init__(self, stack: contextlib.AsyncExitStack) -> None:
        self._stack = stack
        self._managers: dict[str, AgentsServerManager] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, identifier: str) -> AgentsServerManager:
        from agent_toolkit._agents_server.manager import AgentsServerManager

        async with self._locks.setdefault(identifier, asyncio.Lock()):
            if identifier not in self._managers:
                # Codexの通常MCP起動には会話IDの環境値がない。リクエストのthreadIdを元に既存のrootを確定する。
                sessions: dict[str, state.SessionState] = {}
                writer = status_file.StatusFileWriter(sessions, shared_roots.StatusFileIdentity(identifier, "root.json", None))
                manager = AgentsServerManager(writer, launcher_environment={"CODEX_THREAD_ID": identifier})
                await self._stack.enter_async_context(_manager_lifespan(manager, ready_for_requests=True))
                self._managers[identifier] = manager
            return self._managers[identifier]


_REQUEST_MANAGERS: contextvars.ContextVar[_RequestManagers | None] = contextvars.ContextVar(
    "agents_server_request_managers", default=None
)
_TOOL_USE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("agents_server_tool_use_id", default=None)
"""Claude CodeがMCPリクエストの`_meta`へ渡す呼び出しのtool_use_id。送達表示を呼び出し単位で区別するために使う。"""


@contextlib.asynccontextmanager
async def _mcp_lifespan(_server: MCPServer[None]) -> AsyncGenerator[None]:
    if _SERVICE_MANAGERS is not None:
        yield
        return
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(_manager_lifespan(_default_manager()))
        token = _REQUEST_MANAGERS.set(_RequestManagers(stack))
        try:
            yield
        finally:
            _REQUEST_MANAGERS.reset(token)


@contextlib.asynccontextmanager
async def _request_scope(params: CallToolRequestParams) -> AsyncGenerator[None]:
    tool_use_id = (params.meta or {}).get("claudecode/toolUseId")
    token = _TOOL_USE_ID.set(tool_use_id if isinstance(tool_use_id, str) and tool_use_id else None)
    try:
        async with _manager_scope(params):
            yield
    finally:
        _TOOL_USE_ID.reset(token)


@contextlib.asynccontextmanager
async def _manager_scope(params: CallToolRequestParams) -> AsyncGenerator[None]:
    if _SELECTED_MANAGER.get() is not None:
        yield
        return
    if _SERVICE_MANAGERS is not None:
        async with _SERVICE_MANAGERS.scope(params) as manager:
            token = _SELECTED_MANAGER.set(manager)
            try:
                yield
            finally:
                _SELECTED_MANAGER.reset(token)
        return
    metadata = params.meta
    identifier = metadata.get("threadId") if metadata else None
    if identifier is None:
        yield
        return
    if not isinstance(identifier, str) or not shared_roots.valid_session_id(identifier):
        raise ActionableError(
            Check.MISTAKE.explain("MCPリクエストのthreadIdが不正"),
            next_action="CodexのバージョンとMCPリクエストの会話IDを確認して再接続する",
        )
    if identifier == _default_manager().launcher_session_id():
        yield
        return
    pool = _REQUEST_MANAGERS.get()
    if pool is None:
        raise ActionableError("MCP接続が未初期化", next_action="CodexからMCPサーバーへ再接続する")
    manager = await pool.get(identifier)
    token = _SELECTED_MANAGER.set(manager)
    try:
        yield
    finally:
        _SELECTED_MANAGER.reset(token)


mcp = AgentsServerMCP(
    "agents_server",
    instructions=schema_text(
        "Codex、Claude、AntigravityまたはOpenCodeの委譲先sessionを非同期に起動・操作する。承認操作は公開しない。\n"
        "担当交代は、終了した前任のIDを`start(handoff_from=前任ID)`へ渡す。前任の作業場・依頼・進捗から後任を起動する。\n"
        "新規起動は`start`の`mode`で`<役割名>.subagent.md`の定型作業（task）、自由本文の委譲（delegate）、"
        "読み取り専用の調査（explore）、確定済みの書込（write）、コマンド実行（shell）を選ぶ。"
        "入力とmodeごとの条件は`start`と各引数の説明が定める。"
        "Codexでは新規起動を`start_submit`で受け付け、同じ要求IDを`start_status`へ渡して起動結果を受け取る。\n"
        "終了と結果本文は引数なしの単独コマンド`atk agents wait`で受け取る。"
        "`wait`はsession_idの位置引数を取らず、登録済みsessionの終了を待ち、応答の時点で終了したsessionの結果を返す。"
        "残りのsessionは同じコマンドを再発行して待つ。"
        "`list`は最小状態、`show`は個別の診断情報を返し、どちらも結果本文は返さない。"
        "継続は`send_message`、実行中turnの中断は`kill`、終了済みsessionの明示的な破棄は`stop`で行う。\n"
        "`start`が返した`session_id`と、`send_message`で新しい指示を配送したsessionは、"
        "実行ホストで`atk agents wait`を発行して観測するか、結果が不要なら`kill`で破棄する。"
        "観測しないままターンを終えると、その結果を受け取る主体が残らない。",
        kind=KIND_MCP_INSTRUCTIONS,
    ),
    request_scope=_request_scope,
)


start, send_message, collect_handoff, kill, stop_session, list_sessions, show_session = register_session_tools(
    # テストはリクエストを処理する前の例外を確かめるため、マネージャーの解決自体を差し替える。 pyfltr: allow-comment
    mcp,
    lambda: _manager(),
    lambda: _SERVICE_MANAGERS,
)
register_start_request_tools(mcp)


@mcp.tool(
    name="transfer_ownership",
    title="委譲先の所有を引き取る",
    description="実行中の作業を止めず、待機・追送・停止を担う委譲元を呼出元へ移す。",
    annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True),
    structured_output=True,
)
async def transfer_ownership(
    predecessor_session_id: Annotated[
        str | None, Field(description="前任の会話ID。省略してsession_idを渡すと孫を引き取る。")
    ] = None,
    session_id: Annotated[
        str | None, Field(description="対象のsession_id。前任のみを指定した場合はその子をすべて引き取る。")
    ] = None,
) -> dict[str, Any]:
    del predecessor_session_id, session_id
    raise ActionableError(
        "所有の引き取りには共有管理サービスが必要です",
        next_action="agents_serverへの接続を確認してから再実行する",
    )


def relay_result(
    name: str, result: CallToolResult | InputRequiredResult, owner: dict, queried: dict
) -> CallToolResult | InputRequiredResult:
    """別世代のshow成功応答へ、実行所有者と照会の受付先を同じ形式で示す。"""
    if name != "show" or not isinstance(result, CallToolResult) or result.is_error or result.structured_content is None:
        return result
    detail = {
        **result.structured_content,
        "owner_server_instance": owner["server_instance"],
        "queried_server_instance": queried["server_instance"],
    }
    return result.model_copy(
        update={
            "structured_content": detail,
            "content": [TextContent(type="text", text=json.dumps(detail, ensure_ascii=False, indent=2))],
        }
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
        str | None, Field(description="後にツール呼び出しが続く完了報告では completion。それ以外は省略する。")
    ] = None,
    misdetection: Annotated[
        list[dict[str, str]] | None,
        Field(description="誤検出のときだけcheckとreasonを指定する。表示済みの警告にはさらにdelivery_idを指定する。"),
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
    session_id = _manager().launcher_session_id()
    if not error and claims:
        error = send_misdetection.validate_displayed(session_id or "", claims)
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
            _manager().launcher_session_id(),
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
    try:
        guidance = ""
        if runtime_inserted.improvement_report_items(message):
            root = pathlib.Path(__file__).resolve().parents[2]
            cwd = caller.cwd if caller is not None else pathlib.Path.cwd()
            checked = await run_file_operation(
                subprocess.run,
                [sys.executable, str(root / "scripts/launch.py"), "agent_toolkit/hook.py", "improvement_status_advisor"],
                input=json.dumps(
                    {"session_id": _manager().launcher_session_id(), "last_assistant_message": message, "cwd": str(cwd)}
                ),
                capture_output=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
            if checked.returncode != 0:
                raise ValueError("報告の案内を取得するhookが失敗した")
            guidance = json.loads(checked.stdout)["hookSpecificOutput"]["additionalContext"]
    except Exception:  # noqa: BLE001 -- 補助案内の失敗で本文の送達を止めない
        _LOG.exception("報告の取得案内を作成できない")
        guidance = (
            "報告の案内を取得できなかった。報告した改善点は原因と影響を確かめてその場で是正するか、是正しない理由と担当を報告へ書く。"
            "報告した逸脱は`agent-basics:bugfix`を起動して診断・是正する。"
        )

    visible = normalize_completion_message(message) if kind == COMPLETION_KIND else message
    inputs: manager_types.UserMessage = {"message": visible}
    if kind is not None:
        inputs["kind"] = kind
    if tool_use_id:
        inputs["tool_use_id"] = tool_use_id
    if retry:
        inputs["misdetection_checks"] = sorted(retry)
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
        result["next_action"] = DELIVERED_NEXT_ACTION
    relayed = result.pop("warnings", None)
    warnings = [
        text
        for text in [*(relayed if isinstance(relayed, list) else []), guidance, misdetection_warning]
        if isinstance(text, str) and text
    ]
    if warnings and (warning_session := _manager().launcher_session_id()):
        await run_file_operation(send_misdetection.remember_warnings, warning_session, warnings)
    if (
        warnings
        and tool_use_id
        and (session_id := _manager().launcher_session_id())
        and sent_warnings.stash(session_id, tool_use_id, warnings)
    ):
        # pyfltr: allow-comment -- 警告は送信結果の本文（データとして読まれる）に入れない。
        # pyfltr: allow-comment -- PostToolUseのhookが同じ呼び出しの添付として届ける。預けられなければ結果に残す。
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
    manager = _manager()
    identifier = manager.launcher_session_id()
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
        owned = await manager.list_sessions(include_terminated=True)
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
    targets: Annotated[list[str], Field(min_length=1, description="pluginsとagents_serverから重複せず指定")],
) -> dict[str, Any]:
    if len(set(targets)) != len(targets) or not set(targets) <= {"plugins", "agents_server"}:
        raise ValueError(Check.MISTAKE.explain("targetsはpluginsとagents_serverから重複せず指定する"))
    return await _ui_request("apply_runtime_changes", dict(manager_types.RuntimeChanges(targets=targets)))


def _prepare_child_environment() -> None:
    """起動元の仮想環境と会話contextを、以降に起動する委譲先から取り除く。

    Claude backendが渡す`ClaudeAgentOptions.env`は継承環境へ重なる仕様であり、
    キーの削除を表現できない。Codex backendのApp Server子プロセスも本プロセスの環境を継承する。
    このため両方の処理を起動する本プロセスの環境を、起動時に1回だけ整える。
    """
    from agent_toolkit._agents_server import launch_requests

    launch_requests.capture_handoff_session()
    child_environment.prepare(os.environ)
    _inherited_venv.strip_inherited_venv(os.environ)
    mcp_environment.strip_conversation_context(os.environ)

    os.environ.pop(logging_config.LAUNCH_RECORD_ENV, None)


def _configure_logging() -> pathlib.Path:
    """標準エラーと永続ファイルへagents_serverの診断ログを出力する。"""
    return logging_config.configure_logging()


def check_dependencies() -> int:
    """委譲先の環境を整え、Claude Agent SDKの依存を読み込んでoptionsを構築できることを確かめる。"""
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
