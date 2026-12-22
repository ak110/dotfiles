"""runnerで動く担当（IDが`a2-`で始まる）を、起動・追送・中断・照会する側の処理。  pyfltr: allow-comment

どの操作もDBへ1行を足し、runnerの返答を待つだけで、担当の状態を変えない。
MCPのツールと`atk agents`は同じ関数を使う。
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from agent_toolkit._agents_server import launch_models, manager_types, result_projection, state, steward, tool_names
from agent_toolkit._agents_server.session_errors import CALLER_EXCLUDED_REASON
from agent_toolkit._atk import claude_connection as claude_settings
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._common import (
    agents_db,
    claude_connection,
    delegated_session,
    delivery_class,
    diagnostic_redaction,
    env_values,
    mcp_environment,
    runtime_environment,
    startup_features,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager import AgentsServerManager
    from agent_toolkit._agents_server.manager_base import ManagerBase

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")

MODES = frozenset({"explore", "shell"})
ENGINE = "claude"
NEW_STARTS = "new_starts"
"""新しい起動をどちらの側で始めるかの内部の設定。`legacy`なら今の側で始める。  pyfltr: allow-comment"""
_CREDENTIAL_WORDS = frozenset({"auth", "authorization", "cookie", "cookies", "credential", "credentials", "jwt", "pass", "pat"})
_PLAIN_NAMES = frozenset({"PWD", "OLDPWD", "SSH_AUTH_SOCK"})
POLL_SECONDS = 0.2
SEND_TIMEOUT_SECONDS = 60.0
TAKE_SECONDS = 60.0
"""runnerが起動を引き受けるまで待つ時間。過ぎれば取り下げて今の側で始める。  pyfltr: allow-comment"""
_CHILD_NEXT_ACTION = (
    "この担当が起動できる子は、Claudeで動く`mode=explore`と`mode=shell`だけである。"
    "ほかの作業は自分で行うか、必要な担当と理由を結果に書いて起動した側へ返す"
)


def _caller_payload(caller: runtime_environment.CallerContext) -> dict[str, Any] | None:
    """runnerが後から同じ条件で動かせる呼出元の情報を返す。保存できない認証を使う会話ではNoneを返す。  pyfltr: allow-comment"""
    environment = dict(caller.environment)
    for name in (agents_db.AGENT_ENV, agents_db.RUN_ENV):
        environment.pop(name, None)
    # 会話ごとの印は渡さず、残りに資格情報があれば、保存せずに渡せる今の側で動かす。  # pyfltr: allow-comment
    mcp_environment.strip_conversation_context(environment)
    keys = claude_connection.api_environment_keys(claude_settings.isolation_env_files())
    if any(value and (name in keys or _is_credential(name, value)) for name, value in environment.items()):
        return None
    settings = caller.parent_settings
    if settings and settings.lstrip().startswith("{") and ('"env"' in settings or "apiKeyHelper" in settings):
        return None
    if settings and not settings.lstrip().startswith("{") and not pathlib.Path(settings).is_absolute():
        settings = str(caller.cwd / settings)
    return {"environment": environment, "cwd": str(caller.cwd), "parent_settings": settings}


def _is_credential(name: str, value: str) -> bool:
    """名前か値の形から資格情報かを返す。誤って当たっても、保存せずに今の側で動くだけである。  pyfltr: allow-comment"""
    lowered = name.casefold()
    return (
        name not in _PLAIN_NAMES
        and (
            f"_{lowered}".endswith(mcp_environment.CREDENTIAL_SUFFIXES)
            or env_values.secret(name)
            or lowered.endswith(("passwd", "pwd", "passphrase"))
            or not _CREDENTIAL_WORDS.isdisjoint(lowered.split("_"))
        )
    ) or diagnostic_redaction.redact_secrets(value) != value


async def _first_engine(manager: AgentsServerManager, model_type: str, launch_kind: state.LaunchKind) -> str | None:
    models = launch_models.LaunchModels(model_type, model_type not in _atk_config.MODEL_TYPES)
    try:
        candidates, excluded, _preferred = await manager._resolve_start_candidates(
            model_type, models=models, launch_kind=launch_kind, excluded_candidates=None
        )
    except ValueError, RuntimeError:
        # 候補の誤りは、今の側の起動が案内付きで返す。  # pyfltr: allow-comment
        return None
    return next((candidate[0] for candidate in candidates if candidate not in excluded), None)


async def start(
    manager: AgentsServerManager,
    mode: str,
    prompt: str,
    cwd: str,
    *,
    label: str | None,
    model_type: str | None,
    legacy: Callable[[], Awaitable[manager_types.Started]],
) -> manager_types.Started:
    """対話のセッションか新しい側の担当からの起動をrunnerで始め、対象でない起動は今の側へ渡す。  pyfltr: allow-comment"""
    caller = runtime_environment.current()
    environment = runtime_environment.environment()
    parent = environment.get(agents_db.AGENT_ENV)
    if parent is None and (caller is None or delegated_session.is_delegated(environment)):
        return await legacy()
    if parent is None and await asyncio.to_thread(_starts_legacy):
        return await legacy()
    resolved = model_type or tool_names.START_MODE_MODEL_TYPES[mode]
    launch_kind = cast(state.LaunchKind, mode)
    engine = await _first_engine(manager, resolved, launch_kind)
    payload = None if caller is None else await asyncio.to_thread(_caller_payload, caller)
    if engine != ENGINE or payload is None or manager._status_writer is None:
        if parent is not None:
            raise refuse_child()
        return await legacy()
    others = [
        [list(candidate), CALLER_EXCLUDED_REASON]
        for candidate in _atk_config.parse_unresolved_model_candidates(resolved)
        if candidate[0] != ENGINE
    ]
    launch = {
        "mode": mode,
        "prompt": prompt,
        "label": label,
        "model_type": resolved,
        "excluded_candidates": others,
        "startup_profile": startup_features.effective(launch_kind),
        "model_override_record": state.MODEL_OVERRIDE_RECORD.get(),
    }
    moment = agents_db.now()
    agent_id = agents_db.new_agent_id()
    row = {
        "session_id": agent_id,
        "turn_seq": 1,
        "finalized_at": None,
        "status": "starting",
        "engine": ENGINE,
        "model": None,
        "effort": None,
        "model_type": resolved,
        "launch_kind": mode,
        "label": label or mode,
        "prompt": prompt,
        "cwd": cwd,
        "progress": "",
        "last_action": "",
        "created_at": moment,
        "started_at": moment,
        "updated_at": moment,
    }
    writer = manager._status_writer
    creation = asyncio.ensure_future(
        asyncio.to_thread(
            _create,
            agent_id=agent_id,
            owner_root=writer.root_session_id,
            owner_writer=writer.path.name,
            launcher=manager.launcher_session_id(),
            parent_id=parent,
            cwd=cwd,
            caller=payload,
            plugin_root=str(pathlib.Path(__file__).resolve().parents[2]),
            launch=launch,
            row=row,
        )
    )
    try:
        message_id = await asyncio.shield(creation)
        try:
            response = await _response(message_id, TAKE_SECONDS)
        except TimeoutError:
            if await asyncio.to_thread(_withdraw, agent_id):
                _LOG.warning("runner_not_started agent=%s", agent_id)
                if await asyncio.to_thread(_stop_requested, agent_id):
                    raise _interrupted(agent_id) from None
                if parent is not None:
                    raise refuse_child() from None
                return await legacy()
            # runnerが引き受けた後は、同時に動く数の空きを待つ間も含めて返答を待つ。  # pyfltr: allow-comment
            response = await _response(message_id)
    except asyncio.CancelledError:
        # 応答を待たなくなった起動だけを取り消す。出し直した同じ依頼と2重に動かさない。  # pyfltr: allow-comment
        await asyncio.shield(_cancel_start(creation, agent_id))
        raise
    if (error := response.get("error")) is not None:
        # 止めるよう頼まれた依頼を、今の側で始め直さない。  # pyfltr: allow-comment
        if await asyncio.to_thread(_stop_requested, agent_id):
            raise _interrupted(agent_id)
        if parent is None and error.get("not_created"):
            # Claudeの候補が1つも始まらなかった。残りの候補は今の側で試す。  # pyfltr: allow-comment
            return await legacy()
        raise _raised(error)
    return cast(manager_types.Started, response)


async def _cancel_start(creation: asyncio.Future[int], agent_id: str) -> None:
    # 書き込みのスレッドは取り消しで止まらないため、担当の行ができてから破棄を頼む。  # pyfltr: allow-comment
    await creation
    await asyncio.to_thread(_post, agent_id, "close", {})


def refuse_child() -> ActionableError:
    return ActionableError(Check.OWNER.explain("この担当からは、この種類の子を起動できません"), next_action=_CHILD_NEXT_ACTION)


def is_runner_child(environment: Mapping[str, str]) -> bool:
    return bool(environment.get(agents_db.AGENT_ENV))


def _starts_legacy() -> bool:
    if not agents_db.exists():
        return False
    with agents_db.connect() as connection:
        return agents_db.setting(connection, NEW_STARTS) == "legacy"


def _create(**values: Any) -> int:
    with agents_db.connect() as connection:
        return agents_db.create(connection, **values)


def _withdraw(agent_id: str) -> bool:
    with agents_db.connect() as connection:
        return agents_db.withdraw(connection, agent_id)


def _post(agent_id: str, kind: agents_db.Kind, body: Mapping[str, Any], dedup_key: str | None = None) -> int:
    with agents_db.connect() as connection:
        message_id = agents_db.post(connection, agent_id, kind, body, dedup_key=dedup_key)
        if message_id is not None:
            return message_id
        known = agents_db.agent(connection, agent_id) is not None
    raise delivery_class.mark(_closed(agent_id) if known else unknown(agent_id), delivery_class.REJECTED)


def _stop_requested(agent_id: str) -> bool:
    with agents_db.connect() as connection:
        return agents_db.stop_requested(connection, agent_id)


def _interrupted(agent_id: str) -> ActionableError:
    return ActionableError(
        f"起動の途中で中断された: {agent_id}",
        next_action="中断を頼んでいない場合だけ、同じ依頼で新しい担当を起動する",
    )


def _closed(agent_id: str) -> ActionableError:
    return ActionableError(
        Check.MISTAKE.explain(f"session is stopped: {agent_id}"),
        next_action="破棄した担当は続けられない。必要な内容を書いて新しい担当を起動する",
    )


def unknown(agent_id: str) -> ActionableError:
    return ActionableError(
        Check.MISTAKE.explain(f"unknown session: {agent_id}"),
        next_action="`atk agents list --include-terminated`で対象のsession_idを確かめる",
    )


def _raised(error: Mapping[str, Any]) -> Exception:
    raised = ActionableError(
        error["message"],
        next_action=error.get("next_action") or "`atk agents show <session_id>`で状態を確かめてから、必要な操作を選ぶ",
    )
    if classification := error.get("delivery_class"):
        delivery_class.mark(raised, classification)
    return raised


def _read_response(message_id: int) -> dict[str, Any] | None:
    with agents_db.connect() as connection:
        value = agents_db.message(connection, message_id)["response"]
    return None if value is None else json.loads(value)


async def _response(message_id: int, timeout: float | None = None) -> dict[str, Any]:
    """runnerの返答を待つ。常駐が入れ違いで終わった時のため、待つ間も常駐を確かめる。  pyfltr: allow-comment"""
    started = checked = time.monotonic()
    await asyncio.to_thread(steward.ensure)
    while (response := await asyncio.to_thread(_read_response, message_id)) is None:
        moment = time.monotonic()
        if timeout is not None and moment - started >= timeout:
            raise TimeoutError
        if moment - checked >= 2.0:
            checked = moment
            await asyncio.to_thread(steward.ensure)
        await asyncio.sleep(POLL_SECONDS)
    return response


async def send(agent_id: str, prompt: str | None, *, timeout: float, delivery_id: str | None = None) -> dict[str, Any]:
    from agent_toolkit._agents_server.input_validation import validate_prompt

    if prompt is None:
        raise delivery_class.mark(
            ActionableError(
                Check.MISTAKE.explain("この担当への追送には`prompt`が必要です。配送していません。"),
                next_action="本文を`prompt`に入れて再実行する",
            ),
            delivery_class.REJECTED,
        )
    validate_prompt(prompt)
    key = None if delivery_id is None else f"send:{agent_id}:{delivery_id}"
    message_id = await asyncio.to_thread(_post, agent_id, "send", {"prompt": prompt}, key)
    try:
        response = await _response(message_id, timeout)
    except TimeoutError:
        # 追送は残っているので失われない。担当が受け取れるようになった時に届く。  # pyfltr: allow-comment
        return {
            "delivery": "reply_queued",
            "next_action": (
                "追送は保存済みで、担当が受け取れる時に届く。同じ本文を送り直さず、`atk agents wait`で結果を受け取る"
            ),
        }
    if (error := response.get("error")) is not None and "message" in error:
        raise _raised(error)
    return response


async def kill(agent_id: str, *, timeout: float, stop: bool) -> dict[str, Any]:
    message_id = await asyncio.to_thread(_post, agent_id, "interrupt", {"timeout": timeout, "stop": stop})
    try:
        # runnerの起動と、runnerの中での中断の期限を足した時間まで待つ。  # pyfltr: allow-comment
        response = await _response(message_id, timeout + SEND_TIMEOUT_SECONDS)
    except TimeoutError:
        raise ActionableError(
            f"kill timed out: {agent_id}",
            next_action="中断の依頼は保存済みなので再発行せず、`atk agents show <session_id>`で状態を確かめる",
        ) from None
    if (error := response.get("error")) is not None and set(response) == {"error"}:
        raise _raised(error)
    return response


async def stop(agent_id: str) -> dict[str, Any]:
    selected = await asyncio.to_thread(agents_db.read, agent_id)
    if selected is None:
        raise unknown(agent_id)
    if selected["status"] in {"starting", "running"}:
        raise ActionableError(
            Check.OWNER.explain(f"session has a running turn: {agent_id}"),
            next_action="中断が必要なら`kill`を発行してから破棄する",
        )
    message_id = await asyncio.to_thread(_post, agent_id, "close", {})
    await _response(message_id, SEND_TIMEOUT_SECONDS)
    return {}


async def call(tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    agent_id = arguments["session_id"]
    match tool:
        case "send_message":
            unsupported = sorted(
                name
                for name in ("instruction", "extra_params", "contract_changes", "supplement", "new_assignment")
                if arguments.get(name)
            )
            if unsupported:
                raise delivery_class.mark(
                    ActionableError(
                        Check.MISTAKE.explain(f"調査とコマンドの担当への追送では使えない引数です: {'、'.join(unsupported)}"),
                        next_action="伝える内容を全部`prompt`に書いて再実行する。別の仕事は新しい担当を起動する",
                    ),
                    delivery_class.REJECTED,
                )
            return await send(
                agent_id,
                arguments.get("prompt") or arguments.get("message"),
                timeout=float(arguments.get("timeout", SEND_TIMEOUT_SECONDS)),
                delivery_id=arguments.get("delivery_id"),
            )
        case "kill":
            return await kill(
                agent_id,
                timeout=float(arguments.get("timeout", state.DEFAULT_KILL_TIMEOUT)),
                stop=bool(arguments.get("stop")),
            )
        case "stop":
            return await stop(agent_id)
        case _:
            raise ValueError(tool)


_LIST_FIELDS = ("session_id", "status", "label", "engine", "model", "effort", "last_action", "api_error")
_SHOW_FIELDS = (
    *_LIST_FIELDS,
    "cwd",
    "model_type",
    "launch_kind",
    "prompt",
    "progress",
    "result_held",
    "result_available",
    "error",
)
_VERBOSE_FIELDS = ("created_at", "started_at", "updated_at", "turn_seq", "launch_preference", "conversation_id")


def _public(row: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    result = {key: row[key] for key in fields if row.get(key) is not None}
    if row.get("status") == "running":
        result["seconds_since_activity"] = result_projection.elapsed_seconds(row.get("updated_at"))
    return result


def listed(manager: ManagerBase, include_terminated: bool) -> list[Any]:
    writer = manager._status_writer
    if writer is None:
        return []
    return [
        _public(row, _LIST_FIELDS)
        for row in agents_db.rows(writer.root_session_id, owner_writer=writer.path.name)
        if include_terminated or row["status"] in {"starting", "running"} or row["result_available"]
    ]


def shown(agent_id: str, verbose: bool, delivery_id: str | None) -> dict[str, Any]:
    row = agents_db.read(agent_id)
    if row is None:
        raise unknown(agent_id)
    result = _public(row, (*_SHOW_FIELDS, *_VERBOSE_FIELDS) if verbose else _SHOW_FIELDS)
    if delivery_id is not None:
        with agents_db.connect() as connection:
            sent = connection.execute(
                "SELECT consumed_at, response FROM messages WHERE dedup_key=?", (f"send:{agent_id}:{delivery_id}",)
            ).fetchone()
        if sent is None:
            status = "not_delivered"
        elif sent["consumed_at"] is None:
            status = "reserved"
        else:
            status = "not_delivered" if "message" in (json.loads(sent["response"]).get("error") or {}) else "accepted"
        result["delivery"] = {"status": status}
    return result
