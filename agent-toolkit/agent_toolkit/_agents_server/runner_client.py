"""runnerで動く担当（IDが`a2-`で始まる）を、起動・追送・中断・照会する側の処理。  pyfltr: allow-comment

どの操作もDBへ1行を足し、runnerの返答を待つだけで、担当の状態を変えない。
MCPのツールと`atk agents`は同じ関数を使う。
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import logging
import pathlib
import sqlite3
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from agent_toolkit._agents_server import (
    admission,
    adoption,
    caller_credentials,
    conversation_inputs,
    delivery_records,
    launch_requests,
    managed_interrupt,
    manager_start_lifecycle,
    manager_types,
    peer_sessions,
    responses,
    result_projection,
    session_errors,
    state,
    steward,
    tool_names,
)
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._common import (
    agents_db,
    agents_replacement,
    agents_replies,
    delegated_session,
    delivery_class,
    runtime_environment,
    startup_features,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import allocation_trigger, plugin_root
lazy from agent_toolkit._atk import managed_temp

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager import AgentsServerManager
    from agent_toolkit._agents_server.manager_base import ManagerBase

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")

REQUEST_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("runner_request_id", default=None)
"""非同期の受付（`start_submit`）の要求ID。担当のIDを同じ値から決め、受付のプロセスが終わっても照会できるようにする。

pyfltr: allow-comment
"""
ON_ACCEPTED: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar("runner_on_accepted", default=None)
"""起動か交代の依頼が、受付のプロセスが終わっても失われなくなった時に呼ぶ。  pyfltr: allow-comment"""
POLL_SECONDS = 0.2
SEND_TIMEOUT_SECONDS = 60.0
TAKE_SECONDS = 60.0
"""runnerが起動を引き受けるまで待つ時間。過ぎれば取り下げる。  pyfltr: allow-comment"""
EFFORT_SECONDS = 30.0
DIRECT_SECONDS = 10.0
"""起動した側が始めたrunnerを、常駐が待つ時間。過ぎても引き受けられていなければ、常駐が始める。  pyfltr: allow-comment"""
REQUIRED_DIRECT_SECONDS = 120.0
"""Claudeの認証を直接渡す時に、常駐が待つ時間。常駐は値なしで始めるため、`TAKE_SECONDS`より長くする。  pyfltr: allow-comment"""
_CHILD_NEXT_ACTION = (
    "しばらく待って同じ依頼で1回だけ起動し直す。続けて失敗する時は、作業を自分で行うか、"
    "必要な担当と理由を結果に書いて起動した側へ返す"
)
_USER_NEXT_ACTION = (
    "しばらく待って同じ依頼で1回だけ起動し直す。続けて失敗する時は、ログの末尾の原因を除くか、"
    "`update-dotfiles`で配布物を入れ直してから起動する"
)
_DISTRIBUTION = pathlib.Path(__file__).resolve().parents[2]


@functools.cache
def _retained_root() -> pathlib.Path:
    try:
        return plugin_root.resolve_stable_plugin_root(_DISTRIBUTION, independent=True)
    except (OSError, ValueError, ActionableError, managed_temp.ManagedTempError) as error:
        _LOG.warning("runner_root_not_retained error=%s", error)
        return _DISTRIBUTION


def _own_root() -> str:
    """担当を動かす配布物の場所を返す。  pyfltr: allow-comment

    ホストのプラグインの置き場所は更新で消えるため、保持する複製を使う。
    """
    root = _retained_root()
    return str(root if root.is_dir() else _DISTRIBUTION)


class _Place(NamedTuple):
    """担当の結果の届け先と、起動した側。  pyfltr: allow-comment"""

    owner_root: str
    owner_writer: str
    launcher: str | None
    parent_id: str | None
    orchestrator: str | None = None
    """process-loopの新しい作業を始めたオーケストレーター。Claudeの週の枠の保護が見分けに使う。  pyfltr: allow-comment"""


def _place(manager: ManagerBase, environment: Mapping[str, str]) -> _Place | None:
    """起動か交代を頼んだ側から、担当の置き場所を決める。状態の書込主体がなければNoneを返す。  pyfltr: allow-comment

    オーケストレーターは親にせず、担当をスーパーバイザーへ預ける。交代で別の担当になるため、親にすると、
    動いている子の親と結果の宛先を交代のたびに移すことになる。
    """
    writer = manager._status_writer
    if writer is None:
        return None
    launcher = manager.launcher_session_id()
    agent_id = environment.get(agents_db.AGENT_ENV)
    supervisor = orchestrator_identity.supervisor_of_agent(agent_id)
    if supervisor is None and orchestrator_identity.in_process_loop([launcher]):
        supervisor = orchestrator_identity.supervisor()
    if supervisor is None:
        return _Place(writer.root_session_id, writer.path.name, launcher, agent_id)
    caller = environment.get(delegated_session.RERUN_CALLER) or agent_id or (launcher if launcher != supervisor else None)
    return _Place(supervisor, "root.json", supervisor, None, caller)


async def adopt(manager: ManagerBase, session_id: str) -> str | None:
    """管理サービスで動いていた、終わった担当の会話を取り込む。取り込めない時はNoneを返す。  pyfltr: allow-comment"""
    caller = runtime_environment.current()
    if caller is None or (place := await asyncio.to_thread(_place, manager, runtime_environment.environment())) is None:
        return None
    payload, _withheld = await asyncio.to_thread(caller_credentials.split, caller)
    if place.orchestrator is not None:
        payload["environment"][delegated_session.RERUN_CALLER] = place.orchestrator
    return await asyncio.to_thread(
        adoption.adopt,
        session_id,
        owner_root=place.owner_root,
        owner_writer=place.owner_writer,
        launcher=place.launcher,
        parent_id=place.parent_id,
        caller=payload,
        plugin_root=await asyncio.to_thread(_own_root),
    )


@session_errors.confirm_before_creation("candidate_resolution")
def _first_engine(model_type: str, launch_kind: state.LaunchKind) -> str:
    """始まるまでの一覧に出すengineとして、候補の先頭を返す。実際のengineはrunnerが決める。  pyfltr: allow-comment"""
    try:
        return _atk_config.parse_unresolved_model_candidates(model_type, launch_kind=launch_kind)[0][0]
    except ValueError as error:
        raise ActionableError(Check.MISTAKE.explain(str(error)), next_action=launch_requests.MODEL_TYPE_NEXT_ACTION) from error


async def start(
    manager: AgentsServerManager,
    mode: str,
    prompt: str,
    cwd: str,
    *,
    label: str | None,
    model_type: str | None,
    startup_document: pathlib.Path | None = None,
    startup_inputs: Mapping[str, str] | None = None,
    explicit_role_model: bool = False,
    excluded_candidates: Mapping[state.ModelCandidate, str] | None = None,
) -> manager_types.Started:
    """担当をrunnerで始める。  pyfltr: allow-comment

    `mode`は起動の種別（`LaunchKind`）である。
    """
    caller = runtime_environment.current()
    assert caller is not None
    place = await asyncio.to_thread(_place, manager, runtime_environment.environment())
    assert place is not None
    parent = place.parent_id
    resolved = model_type or tool_names.START_MODE_MODEL_TYPES[mode]
    launch_kind = cast(state.LaunchKind, mode)
    payload, withheld = await asyncio.to_thread(caller_credentials.split, caller)
    await asyncio.to_thread(_require_credentials_of, parent or place.orchestrator, caller, withheld)
    if place.orchestrator is not None:
        payload["environment"][delegated_session.RERUN_CALLER] = place.orchestrator
    engine = await asyncio.to_thread(_first_engine, resolved, launch_kind)
    launch = {
        "mode": mode,
        "prompt": prompt,
        "label": label,
        "model_type": resolved,
        "startup_profile": startup_features.effective(launch_kind),
        "model_override_record": state.MODEL_OVERRIDE_RECORD.get(),
        "startup_document": None if startup_document is None else str(startup_document),
        "startup_inputs": None if startup_inputs is None else dict(startup_inputs),
        "explicit_role_model": explicit_role_model,
        "excluded_candidates": [[*candidate, reason] for candidate, reason in (excluded_candidates or {}).items()],
        "claude_quota_override": manager_start_lifecycle.CLAUDE_QUOTA_OVERRIDE.get(),
        "payg_only_engines": sorted(manager_start_lifecycle.PAYG_ONLY_ENGINES.get()),
        "reply_awaited": admission.REPLY_AWAITED.get(),
    }
    moment = agents_db.now()
    submitted = REQUEST_ID.get()
    replaces = runtime_environment.environment().get(agents_db.REPLACES_ENV)
    agent_id = replaces or (agents_db.new_agent_id() if submitted is None else agents_db.submitted_agent_id(submitted))
    row = {
        "session_id": agent_id,
        "turn_seq": 1,
        "finalized_at": None,
        "status": "starting",
        "engine": engine,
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
    root = await asyncio.to_thread(_own_root)
    creation = asyncio.ensure_future(
        asyncio.to_thread(
            _create if replaces is None else _create_conversation,
            withheld,
            agent_id=agent_id,
            owner_root=place.owner_root,
            owner_writer=place.owner_writer,
            launcher=place.launcher,
            parent_id=parent,
            cwd=cwd,
            caller=payload,
            plugin_root=root,
            launch=launch,
            row=row,
        )
    )
    try:
        message_id = await asyncio.shield(creation)
        role = None if startup_document is None else startup_document.name
        await asyncio.to_thread(allocation_trigger.after_start, caller, role, pathlib.Path(root))
        # 答えた直後に受付のプロセスが終わっても担当が始まるよう、常駐を先に始める。  # pyfltr: allow-comment
        await asyncio.to_thread(steward.ensure)
        _accepted()
        try:
            response = await _response(message_id, TAKE_SECONDS)
        except TimeoutError:
            refused = refuse_start(parent)
            if await asyncio.to_thread(_withdraw, agent_id, refused):
                _LOG.warning("runner_not_started agent=%s", agent_id)
                if await asyncio.to_thread(_stop_requested, agent_id):
                    raise _interrupted(agent_id) from None
                raise refused from None
            # runnerが引き受けた後は、同時に動く数の空きを待つ間も含めて返答を待つ。  # pyfltr: allow-comment
            response = await _response(message_id)
    except asyncio.CancelledError:
        if submitted is not None:
            # 受付のプロセスが終わるだけで、結果は同じ要求IDの照会がDBから読む。  # pyfltr: allow-comment
            raise
        # 応答を待たなくなった起動だけを取り消す。出し直した同じ依頼と2重に動かさない。  # pyfltr: allow-comment
        await asyncio.shield(_cancel_start(creation, agent_id))
        raise
    if (error := response.get("error")) is not None:
        if await asyncio.to_thread(_stop_requested, agent_id):
            raise _interrupted(agent_id)
        raise _raised(error)
    return cast(manager_types.Started, response)


def _accepted() -> None:
    if (notify := ON_ACCEPTED.get()) is not None:
        notify()


class Submitted(NamedTuple):
    """非同期の受付で保存した起動か交代の、今の結果。返答がまだなら全てNoneとする。  pyfltr: allow-comment"""

    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    """失敗した時の返答の`error`。  pyfltr: allow-comment"""
    reason: str = ""
    next_action: str = ""


def submitted_outcome(request_id: str) -> Submitted | None:
    """要求IDで受け付けた起動か交代の結果を返す。依頼が保存されていなければNoneを返す。  pyfltr: allow-comment"""
    if not agents_db.exists():
        return None
    with agents_db.connect() as connection:
        if (request := agents_db.submission(connection, request_id)) is None:
            return None
        if request["consumed_at"] is None:
            return Submitted()
        response = json.loads(request["response"])
        if (error := response.get("error")) is None or "session_id" in response:
            return Submitted(result=response)
        return Submitted(
            None, error, *agents_replies.failed_opening(error, stopped=agents_db.stopped_after(connection, request))
        )


async def _cancel_start(creation: asyncio.Future[int], agent_id: str) -> None:
    # 書き込みのスレッドは取り消しで止まらないため、担当の行ができてから破棄を頼む。  # pyfltr: allow-comment
    await creation
    await asyncio.to_thread(_post, agent_id, "close", {})


def refuse_start(parent: str | None) -> ActionableError:
    log = agents_db.directory() / "steward.log"
    return ActionableError(
        f"担当を動かすプロセスを{TAKE_SECONDS:.0f}秒以内に始められなかったため、起動していません（ログ: {log}）",
        next_action=_USER_NEXT_ACTION if parent is None else _CHILD_NEXT_ACTION,
    )


@session_errors.confirm_before_creation("credentials")
def _require_credentials_of(source: str | None, caller: runtime_environment.CallerContext, withheld: Mapping[str, str]) -> None:
    """前任か、頼んだ側の担当の課金先を決める値がない時に、新しい会話を別の課金先で始めない。  pyfltr: allow-comment"""
    if source is None or (agent_id := agents_db.seat(source)) is None:
        return
    with agents_db.connect() as connection:
        selected = agents_db.agent(connection, agent_id)
    if selected is None or not (lost := caller_credentials.lost(json.loads(selected["caller"]), caller, withheld)):
        return
    raise ActionableError(
        Check.OWNER.explain(
            f"担当{agent_id}の課金先を決めるClaudeの認証（{'、'.join(lost)}）が、起動を頼んだセッションになく、"
            "新しい会話が別の課金先で動くため、起動していません"
        ),
        next_action=(
            "同じ値を持つセッションから頼む。担当の中から頼んだ時は、作業を自分で行うか、"
            "必要な担当と理由を結果に書いて起動した側へ返す"
        ),
    )


async def hand_off(manager: AgentsServerManager, agent_id: str, **options: Any) -> manager_types.HandoffStarted:
    """終わった担当の会話を新しい会話へ替える。担当のIDは変わらず、結果は頼んだ側へ届く。  pyfltr: allow-comment"""
    place = await asyncio.to_thread(_place, manager, runtime_environment.environment())
    assert place is not None
    caller = runtime_environment.current()
    payload, withheld = (None, {}) if caller is None else await asyncio.to_thread(caller_credentials.split, caller)
    if caller is not None:
        for source in (agent_id, place.parent_id or place.orchestrator):
            await asyncio.to_thread(_require_credentials_of, source, caller, withheld)
    if payload is not None and place.orchestrator is not None:
        payload["environment"][delegated_session.RERUN_CALLER] = place.orchestrator
    options["reply_awaited"] = admission.REPLY_AWAITED.get()
    submitted = REQUEST_ID.get()

    @session_errors.confirm_before_creation("replacement_request")
    def request() -> int:
        root = _own_root()
        with agents_db.connect() as connection:
            message_id = agents_replacement.request_replacement(
                connection,
                agent_id,
                options,
                owner_root=place.owner_root,
                owner_writer=place.owner_writer,
                launcher=place.launcher,
                parent_id=place.parent_id,
                caller=payload,
                plugin_root=root,
                steward_after=_steward_after(withheld, payload) or time.time() + DIRECT_SECONDS,
                request_id=submitted,
            )
            if message_id is None:
                raise _not_replaceable(connection, agent_id)
        # 更新の前から残る常駐は交代の依頼を知らず、見つけられない。  # pyfltr: allow-comment
        _spawn_directly(agent_id, root, withheld)
        return message_id

    message_id = await asyncio.to_thread(request)
    # 空きを待つ間に受付のプロセスが終わっても新しい会話が始まるよう、常駐を先に始める。  # pyfltr: allow-comment
    await asyncio.to_thread(steward.ensure)
    _accepted()
    try:
        response = await _response(message_id, TAKE_SECONDS)
    except TimeoutError:
        if not await asyncio.to_thread(_taken, message_id):
            raise ActionableError(
                f"交代を始めるプロセスが動き出していない: {agent_id}",
                next_action="交代の依頼は保存済みなので再発行せず、`atk agents show <session_id>`で状態を確かめる",
            ) from None
        response = await _response(message_id)
    if (error := response.get("error")) is not None and "session_id" not in response:
        raise _raised(error)
    return cast(manager_types.HandoffStarted, response)


def _not_replaceable(connection: sqlite3.Connection, agent_id: str) -> ActionableError:
    selected = agents_db.agent(connection, agent_id)
    if selected is None:
        return unknown(agent_id)
    if selected["state"] == "closed":
        return _closed(agent_id)
    opening = agents_db.opening_request(connection, agent_id) if selected["state"] == "active" else None
    replaced = opening is not None and agents_db.message(connection, opening)["kind"] == "replace"
    if replaced or any(request["kind"] == "replace" for request in agents_db.open_requests(connection, agent_id)):
        # 前任が動いていると案内すると、応答を失って頼み直した側が、受け付けた交代を`kill`で取り消す。  # pyfltr: allow-comment
        progress = "が動いています" if selected["state"] == "active" else "が始まるのを待っています"
        return ActionableError(
            Check.OWNER.explain(f"交代は受け付け済みで、新しい会話{progress}: {agent_id}"),
            next_action="交代を頼み直さず、`atk agents wait`で新しい会話の結果を待つ。交代をやめる時だけ`kill`で中断する",
        )
    return ActionableError(
        Check.OWNER.explain(f"前任は実行中です: {agent_id}"),
        next_action="前任の終了を`atk agents wait`で待つか、同じ前任へ`kill`で中断を要求して終了後に引き継ぐ",
    )


def _taken(message_id: int) -> bool:
    with agents_db.connect() as connection:
        return agents_db.message(connection, message_id)["taken_by"] is not None


def _create(withheld: Mapping[str, str], **values: Any) -> int:
    with agents_db.connect() as connection:
        message_id = agents_db.create(connection, **values, steward_after=_steward_after(withheld, values["caller"]))
    _spawn_runner(values["agent_id"], values["plugin_root"], withheld)
    return message_id


def _create_conversation(withheld: Mapping[str, str], **values: Any) -> int:
    """新しい担当を作る代わりに、同じIDの担当の会話を、同じ依頼の新しい会話へ替える。  pyfltr: allow-comment"""
    agent_id, plugin_root = values["agent_id"], values["plugin_root"]
    place = {name: values[name] for name in ("owner_root", "owner_writer", "launcher", "parent_id", "caller")}
    with agents_db.connect() as connection:
        message_id = agents_replacement.request_replacement(
            connection,
            agent_id,
            values["launch"],
            **place,
            plugin_root=plugin_root,
            steward_after=_steward_after(withheld, values["caller"]) or time.time() + DIRECT_SECONDS,
            request_id=REQUEST_ID.get(),
            fresh=True,
        )
        if message_id is None:
            raise _not_replaceable(connection, agent_id)
    _spawn_directly(agent_id, plugin_root, withheld)
    return message_id


def _steward_after(withheld: Mapping[str, str], caller: Mapping[str, Any] | None) -> float | None:
    if not withheld:
        return None
    required = caller_credentials.required(caller or {}).intersection(withheld)
    return time.time() + (REQUIRED_DIRECT_SECONDS if required else DIRECT_SECONDS)


def _spawn_runner(agent_id: str, plugin_root: str, withheld: Mapping[str, str]) -> None:
    """DBに残せない値があれば、runnerを直接始めて渡す。  pyfltr: allow-comment"""
    if withheld:
        _spawn_directly(agent_id, plugin_root, withheld)


def _spawn_directly(agent_id: str, plugin_root: str, withheld: Mapping[str, str]) -> None:
    """失敗しても、待った後に常駐が値なしで始める。  pyfltr: allow-comment"""
    try:
        steward.spawn("runner", agent_id, plugin_root=pathlib.Path(plugin_root), withheld=withheld)
    except Exception as error:  # noqa: BLE001 -- 依頼は保存済みで、失敗を返すと、受け取る相手のない担当が動く
        _LOG.warning("runner_not_spawned agent=%s error=%s", agent_id, error)


def _withdraw(agent_id: str, refused: ActionableError) -> bool:
    error = {"type": type(refused).__name__, "message": str(refused), "next_action": refused.next_action}
    with agents_db.connect() as connection:
        return agents_db.withdraw(connection, agent_id, error)


def _post(agent_id: str, kind: agents_db.Kind, body: Mapping[str, Any], dedup_key: str | None = None) -> int:
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, agent_id)
        withheld = _resupplied(agent, runtime_environment.environment()) if agent is not None and kind == "send" else {}
        saved = {} if agent is None else json.loads(agent["caller"])
        root = None
        if agent is not None and (body.get("contract_changes") or body.get("new_assignment")):
            # 会話の一覧を書かない版のrunnerは、この2つを読まずに本文だけを渡す。  # pyfltr: allow-comment
            root = _own_root() if agent["state"] == "done" else None
            if agent["state"] == "active" and not agents_db.records_conversations(connection, agent):
                raise delivery_class.mark(
                    ActionableError(
                        Check.OWNER.explain(f"古い版で動作中の担当には、契約の変更を渡せません: {agent_id}"),
                        next_action="変更の内容を`prompt`にだけ書いて送るか、`atk agents wait`で終了を待って送り直す",
                    ),
                    delivery_class.REJECTED,
                )
        message_id = agents_db.post(
            connection,
            agent_id,
            kind,
            body,
            dedup_key=dedup_key,
            steward_after=_steward_after(withheld, saved),
            plugin_root=root,
            resend=agent is not None and dedup_key is not None and _lost(connection, agent, dedup_key),
        )
    if message_id is not None and agent is not None:
        _spawn_runner(agent_id, root or agent["plugin_root"], withheld)
        return message_id
    known = agent is not None
    raise delivery_class.mark(_closed(agent_id) if known else unknown(agent_id), delivery_class.REJECTED)


def _lost(connection: sqlite3.Connection, agent: sqlite3.Row, dedup_key: str) -> bool:
    """結果不明で終えた前の追送が、終わった担当の会話の記録にないか。  pyfltr: allow-comment"""
    previous = agents_db.sent(connection, dedup_key)
    if agent["state"] != "done" or previous is None or agents_replies.sent_mark(previous) != "unconfirmed":
        return False
    engine = json.loads(agent["row"])["engine"]
    return conversation_inputs.recorded(engine, agent["conv_id"], previous["id"]) is False


def _resupplied(agent: sqlite3.Row, environment: Mapping[str, str]) -> dict[str, str]:
    """終わった担当を続ける時に、起動の時に残さなかった資格情報を、頼む側の環境から渡し直す。  pyfltr: allow-comment"""
    if agent["state"] != "done":
        return {}
    return caller_credentials.resupplied(json.loads(agent["caller"]), environment, runtime_environment.current())


def _holds_credentials(agent_id: str) -> bool:
    with agents_db.connect() as connection:
        selected = agents_db.agent(connection, agent_id)
    if selected is None or selected["state"] != "done":
        return False
    return (
        caller_credentials.required(json.loads(selected["caller"]))
        <= _resupplied(selected, runtime_environment.environment()).keys()
    )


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
    if failure := error.get(session_errors.START_FAILURE_KEY):
        session_errors.attach_start_failure(raised, failure["kind"], failure["excluded"])
    if stage := error.get(session_errors.START_NOT_CREATED_KEY):
        session_errors.mark_start_not_created(raised, stage)
    return raised


def _acknowledge(message_id: int, response: Mapping[str, Any]) -> bool:
    with agents_db.connect() as connection:
        return agents_db.acknowledge(connection, message_id, response)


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


def _compose(agent_id: str, arguments: Mapping[str, Any]) -> str:
    """定型の指示と名前付きの入力を、今の側と同じ検査で本文にする。  pyfltr: allow-comment"""
    from agent_toolkit._agents_server.input_validation import validate_prompt

    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, agent_id)
    if agent is None:
        raise unknown(agent_id)
    resume = peer_sessions.decode_resume(agent)
    prompt = launch_requests.continuation_prompt(
        resume.prompt if resume is not None else json.loads(agent["row"])["prompt"],
        prompt=arguments.get("prompt"),
        instruction=arguments.get("instruction"),
        extra_params=arguments.get("extra_params"),
        supplement=arguments.get("supplement"),
        cwd=agent["cwd"],
    )
    validate_prompt(prompt)
    return prompt


async def send(
    agent_id: str, arguments: Mapping[str, Any], *, timeout: float, delivery_id: str | None = None
) -> dict[str, Any]:
    try:
        prompt = await asyncio.to_thread(_compose, agent_id, arguments)
    except (ActionableError, ValueError) as error:
        raise delivery_class.mark(error, delivery_class.REJECTED) from None
    body = {"prompt": prompt, **{key: arguments[key] for key in ("contract_changes", "new_assignment") if arguments.get(key)}}
    key = None if delivery_id is None else _delivery_key(agent_id, delivery_id)
    message_id = await asyncio.to_thread(_post, agent_id, "send", body, key)
    try:
        response = await _response(message_id, timeout)
        if (
            key is None
            and caller_credentials.MISSING in (response.get("error") or {})
            and await asyncio.to_thread(_holds_credentials, agent_id)
        ):
            # 担当の終わり際に届いた追送は、値を渡せないまま次のrunnerが受ける。終わった後なら渡せる。  # pyfltr: allow-comment
            message_id = await asyncio.to_thread(_post, agent_id, "send", body)
            response = await _response(message_id, timeout)
    except TimeoutError:
        # 追送は残っているので失われない。後で配送できなければ、DBに残すこの答えを見て通知が作られる。  # pyfltr: allow-comment
        queued: dict[str, Any] = {
            "delivery": "reply_queued",
            "next_action": ("追送は保存済みで、担当が受け取れる時に届く。同じ本文を送り直さず、結果は担当の終了の後に受け取る"),
        }
        if await asyncio.to_thread(_acknowledge, message_id, queued):
            return queued
        response = await _response(message_id)
    if (error := response.get("error")) is not None and "message" in error:
        raise _raised(error)
    # 取り込んだ会話へ前のIDで送った側に、今のIDを伝える。  # pyfltr: allow-comment
    return {**responses.public_send_message_response(response), "session_id": agent_id}


def deliver(agent_id: str, delivery_id: str, prompt: str | None, caller: runtime_environment.CallerContext) -> str:
    """伝言を1行だけ足し、担当へ渡ったかを返す。同じ配送IDの行があれば足さず、その状態だけを返す。  pyfltr: allow-comment

    返すのは配送の状態（`agents_replies.DeliveryMark`）か、担当が続けられない時の`gone`である。
    `prompt`がNoneの時は、行を確かめるだけで足さない。
    """
    key = _delivery_key(agent_id, delivery_id)
    with agents_db.connect() as connection:
        request = agents_db.sent(connection, key)
    if request is None:
        if prompt is None:
            return "not_delivered"
        try:
            with runtime_environment.bind(caller):
                message_id = _post(agent_id, "send", {"prompt": _compose(agent_id, {"prompt": prompt}), "watched": True}, key)
        except (ActionableError, ValueError) as error:
            _LOG.warning("wake_refused agent=%s error=%s", agent_id, error)
            return "gone"
        with agents_db.connect() as connection:
            request = agents_db.message(connection, message_id)
    if json.loads(request["response"] or "{}").get("reported"):
        # 届けた後に失われたことは待機の通知が運ぶ。未配送とも答えると、同じ項目が2回渡る。  # pyfltr: allow-comment
        return "accepted"
    mark = agents_replies.sent_mark(request)
    if mark == "reserved":
        steward.ensure()
    return mark


def _delivery_key(agent_id: str, delivery_id: str) -> str:
    return f"send:{agent_id}:{delivery_id}"


def delivery(agent_id: str, delivery_id: str) -> dict[str, str]:
    """`show`向けに、追送の配送の状態を、変えずに返す。  pyfltr: allow-comment"""
    with agents_db.connect() as connection:
        sent = agents_db.sent(connection, _delivery_key(agent_id, delivery_id))
    if sent is None:
        return delivery_records.absent(delivery_id)
    mark = agents_replies.sent_mark(sent)
    error = (json.loads(sent["response"] or "{}").get("error") or {}) if mark != "accepted" else {}
    described = {"delivery_id": delivery_id, "mark": mark, "next_action": delivery_records.RECEIPT_ACTION[mark]}
    if error.get("next_action"):
        described["next_action"] = error["next_action"]
    if error.get("message"):
        described["reason"] = error["message"]
    return described


def effort_target(target: str | None, environment: Mapping[str, str]) -> str | None:
    """段を変えるrunnerの担当を返す。今の側の担当ならNoneを返す。  pyfltr: allow-comment"""
    return environment.get(agents_db.AGENT_ENV) if target is None else agents_db.seat(target)


async def change_effort(agent_id: str, direction: str, environment: Mapping[str, str]) -> dict[str, Any]:
    """自分か、直接起動した担当の段を変える。  pyfltr: allow-comment"""

    def request() -> int | None:
        with agents_db.connect() as connection:
            selected = agents_db.agent(connection, agent_id)
            if selected is None:
                raise unknown(agent_id)
            caller = environment.get(agents_db.AGENT_ENV) or delegated_session.current_conversation_session_id(environment)
            own = set() if caller is None else {caller, *agents_db.same_worker(caller)}
            if own.isdisjoint({agent_id, selected["parent_id"], selected["launcher"]}):
                raise ValueError(Check.OWNER.explain("effortを変更できるのは自身と直接の親だけ"))
            ended = selected["state"] == "done"
            root = _own_root() if ended else None
            # 同じrunnerが続く追送も受けるため、段の変更でも渡し直す。  # pyfltr: allow-comment
            withheld = _resupplied(selected, environment)
            body = {"direction": direction, "actor": caller, "deadline": time.time() + EFFORT_SECONDS}
            message_id = agents_db.post(connection, agent_id, "effort", body, plugin_root=root)
        if root is not None and message_id is not None:
            _spawn_directly(agent_id, root, withheld)
        return message_id

    if (message_id := await asyncio.to_thread(request)) is None:
        raise _closed(agent_id)
    try:
        response = await _response(message_id, EFFORT_SECONDS)
    except TimeoutError:
        refusal = {"error": {"type": "Expired", "message": "段の変更を頼んだ側の待つ時間が過ぎた"}}
        await asyncio.to_thread(_answer, message_id, refusal)
        raise
    if (error := response.get("error")) is not None:
        return {"session_id": agent_id, "error": error["message"], "next_action": "`atk agents show`で対象と現在値を確かめる"}
    return {"session_id": agent_id, **response}


def _answer(message_id: int, response: Mapping[str, Any]) -> None:
    with agents_db.connect() as connection:
        agents_db.answer(connection, message_id, response)


async def kill(agent_id: str, *, timeout: float, stop: bool, force: bool = False) -> dict[str, Any]:
    message_id = await asyncio.to_thread(_post, agent_id, "interrupt", {"timeout": timeout, "stop": stop, "force": force})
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
    if result_projection.is_finalized_wait_statement(response) or (
        not stop and result_projection.has_unobserved_children(response)
    ):
        # 中断した側が残った子の結果を受け取れるよう、`atk agents wait`の結果と同じ案内を付ける。  # pyfltr: allow-comment
        agent = await asyncio.to_thread(agents_db.read, agent_id) or {}
        return result_projection.with_result_next_action(response, agent.get("label"))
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
    if tool in {"kill", "stop"}:
        environment = runtime_environment.environment()
        checked = {**arguments, "stop": tool == "stop" or arguments.get("stop")}
        await asyncio.to_thread(managed_interrupt.check_agent, checked, environment)
    match tool:
        case "send_message":
            return await delivery_class.classified(
                send(
                    agent_id,
                    arguments,
                    timeout=float(arguments.get("timeout", SEND_TIMEOUT_SECONDS)),
                    delivery_id=arguments.get("delivery_id"),
                )
            )
        case "kill":
            return await kill(
                agent_id,
                timeout=float(arguments.get("timeout", state.DEFAULT_KILL_TIMEOUT)),
                stop=bool(arguments.get("stop")),
                force=bool(arguments.get("force")),
            )
        case "stop":
            return await stop(agent_id)
        case _:
            raise ValueError(tool)


_SHOW_FIELDS = (
    "session_id",
    "status",
    "label",
    "engine",
    "model",
    "effort",
    "last_action",
    "api_error",
    "cwd",
    "model_type",
    "launch_kind",
    "prompt",
    "progress",
    "result_held",
    "result_available",
    "error",
    "quota_failure",
)
_VERBOSE_FIELDS = ("created_at", "started_at", "updated_at", "turn_seq", "launch_preference", "conversation_id")


def _public(row: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    result = {key: row[key] for key in fields if row.get(key) is not None}
    error = result.pop("api_error", None)
    if row.get("status") == "running":
        result.update(
            result_projection.activity_projection(
                updated_at=row.get("updated_at"),
                output_updated_at=row.get("output_updated_at"),
                started_at=row.get("started_at"),
                api_error=error,
            )
        )
    return result


def shown(agent_id: str, verbose: bool, delivery_id: str | None) -> dict[str, Any]:
    row = agents_db.read(agent_id)
    if row is None:
        raise unknown(agent_id)
    result = _public(row, (*_SHOW_FIELDS, *_VERBOSE_FIELDS) if verbose else _SHOW_FIELDS)
    if delivery_id is not None:
        result["delivery"] = delivery(agent_id, delivery_id)
    return result
