from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import pathlib
import uuid
from collections.abc import Awaitable, Callable, Collection
from typing import Annotated, Any, Literal, TypedDict, cast

from mcp.types import CallToolRequestParams, CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from agent_toolkit._agents_server import service_types
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.input_validation import validate_cwd
from agent_toolkit._agents_server.launch_requests import REJECTED_START_VALUE
from agent_toolkit._agents_server.mcp_transport import AgentsServerMCP
from agent_toolkit._agents_server.service_transport import process_alive, process_identity
from agent_toolkit._agents_server.session_errors import (
    START_FAILURE_KEY,
    START_NOT_CREATED_EXCEPTION_KEY,
    START_NOT_CREATED_KEY,
    START_NOT_CREATED_NEXT_ACTION_KEY,
    refused_full,
    start_not_created_evidence,
    stated_next_action,
)
from agent_toolkit._agents_server.shared_roots import valid_session_id
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._common import agents_db, agents_server_tools, file_lock, session_registry
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import runner_client

_LOG = logging.getLogger(__name__)
_USE_SAME_ID = "同じ要求IDで`start_status`を照会する。pending・unknownの間は別のIDで起動し直さない"
_NOT_CREATED = "この要求では担当を作成していない。診断にある段階の失敗原因を確認し、解消したら新しい要求IDで再試行できる"
_REQUEST_SETTLED = "この要求IDは失敗で確定したので、次に依頼する時は新しい要求IDを使う"
_SHOW_STARTED = "この応答は起動の成立だけを示す。今の状態は、`show`に`session_id`を指定して確かめる"
_HANDOFF_PREFIX = "handoff-"
HANDOFF_FAILED = "後任を起動できませんでした"
_HANDOFF_ABANDONED = "起動の処理が打ち切られた（後任のsessionは作られていない）"


def note_start_result(
    previous: bytes | None,
    arguments: dict[str, Any],
    result: CallToolResult,
    *,
    resolved_role: pathlib.Path | None = None,
) -> tuple[bytes | None, CallToolResult]:
    if not result.is_error or not result.content or not isinstance(detail := result.content[0], TextContent):
        return None, result
    if refused_full(result.structured_content):
        # 満員は時間がたてば変わるため、同じ入力の出し直しを止めない。  # pyfltr: allow-comment
        return previous, result
    role = arguments.get("subagent_md_path")
    mode = arguments.get("mode") or agents_server_tools.default_start_mode(
        subagent_md_path=role, prompt=arguments.get("prompt"), whole_contract_path=arguments.get("whole_contract_path")
    )
    group = "handoff" if arguments.get("handoff_from") is not None else mode
    if group == "task":
        group = str(resolved_role) if resolved_role is not None else role
    reason = detail.text.partition("\n次の操作:")[0].partition(REJECTED_START_VALUE)[0]
    fingerprint = hashlib.sha256(json.dumps([group, reason], ensure_ascii=False).encode()).digest()
    if fingerprint == previous:
        hint = (
            "同じ理由で続けて拒否された。同じ入力での起動を繰り返さない。"
            "公開説明で受理する形式を確かめて入力を直すか、目的に合う別の委譲手段を選ぶ。"
            "先行要求の成否が不明なら、後任や別の担当を起動せず`show`や`start_status`で確認する"
        )
        result = result.model_copy(
            update={"content": [detail.model_copy(update={"text": f"{detail.text}\n{hint}"}), *result.content[1:]]}
        )
    return fingerprint, result


class _Full(Exception):
    """満員で断られた受付。要求の記録を残さず、同じ要求IDで出し直せる。  pyfltr: allow-comment"""

    def __init__(self, result: CallToolResult) -> None:
        text = "\n".join(item.text for item in result.content if isinstance(item, TextContent))
        super().__init__(text)
        self.reason = redact_secrets(text.partition("\n次の操作:")[0])
        self.next_action = redact_secrets((result.structured_content or {}).get(START_NOT_CREATED_NEXT_ACTION_KEY) or "")

    def response(self, request_id: str) -> CallToolResult:
        value = {
            "request_id": request_id,
            "request_status": "full",
            "diagnostics": [self.reason],
            "next_action": f"{self.next_action}。この要求は残っていないので、同じ要求IDで出し直せる",
        }
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
            structured_content=value,
            is_error=True,
        )


def settle_failure(record: service_types.StartRecord, outcome: object) -> service_types.StartRecord | None:
    """起動の誤り応答か例外を、担当を作っていない失敗（`failed`）と成否不明（`unknown`）に分ける。  pyfltr: allow-comment

    誤りでなければNoneを返す。新規の起動と引き継ぎの両方が、この1つの判定で記録する。
    """
    if isinstance(outcome, BaseException):
        diagnostic = redact_secrets(f"{type(outcome).__name__}: {outcome}")
        if (evidence := start_not_created_evidence(outcome)) is None:
            return service_types.unknown(record, [diagnostic])
        return _refused(record, [f"stage={evidence[0]} ({evidence[1]}): {diagnostic}"], stated_next_action(outcome))
    if not isinstance(outcome, CallToolResult) or not outcome.is_error:
        return None
    detail = outcome.structured_content or {}
    diagnostics = [redact_secrets(item.text) for item in outcome.content if isinstance(item, TextContent)]
    if not (isinstance((stage := detail.get(START_NOT_CREATED_KEY)), str) and stage):
        # 作成前と確かめられない誤り応答は成否不明のまま、理由だけを残す。  pyfltr: allow-comment
        return service_types.unknown(record, diagnostics)
    if isinstance(exception_name := detail.get(START_NOT_CREATED_EXCEPTION_KEY), str):
        diagnostics = [f"stage={stage} ({exception_name}): {item}" for item in diagnostics]
    failure = _refused(record, diagnostics, detail.get(START_NOT_CREATED_NEXT_ACTION_KEY))
    if isinstance(excluded := detail.get(START_FAILURE_KEY), dict):
        failure[START_FAILURE_KEY] = excluded
    return failure


def _refused(record: service_types.StartRecord, diagnostics: list[str], next_action: object) -> service_types.Failed:
    """断った側が決めた次の操作を残す。  pyfltr: allow-comment

    固定の文だけを示すと、頼み直してはいけない交代まで頼み直させる。
    """
    failure = service_types.failed(record, diagnostics)
    if isinstance(next_action, str) and next_action:
        failure["next_action"] = f"{redact_secrets(next_action).rstrip('。')}。{_REQUEST_SETTLED}"
    return failure


class StartRequests:
    def __init__(self, directory: pathlib.Path, process: str) -> None:
        self.directory = directory / "start-requests"
        self._state_root = directory.parent.parent
        self.process = process
        self.tasks: set[asyncio.Task[Any]] = set()

    async def _owned_record(self, owner: str, path: pathlib.Path) -> service_types.StartRecord | None:
        return await self._owned_record_any({owner}, path)

    async def _owned_record_any(self, owners: Collection[str], path: pathlib.Path) -> service_types.StartRecord | None:
        record = await run_file_operation(_read, path)
        if record is None:
            return None
        for owner in owners:
            if await self.same_owner(record["owner"], owner):
                return record
        return None

    async def same_owner(self, recorded: str | None, caller: str | None) -> bool:
        return recorded is not None and caller is not None and await run_file_operation(self._same_owner, recorded, caller)

    def _same_owner(self, recorded: str, caller: str) -> bool:
        return recorded == caller or recorded in orchestrator_identity.owner_conversations(caller, self._state_root)

    def _settle_abandoned(self, path: pathlib.Path) -> service_types.StartRecord | None:
        """打ち切られた引き継ぎを、後任の候補の状態で成功か失敗に確定して保存する。  pyfltr: allow-comment

        世代交代などで起動の処理が外から止められると、記録は`pending`のまま残る。
        候補がなければ後任は作られておらず、候補が失敗で終わっていれば後任は動いていないため、失敗として同じ前任からの
        `handoff_retry_failed`を許す。候補が実行中か終了済み（失敗以外）なら成功とし、二重に起動しない。
        候補の状態を読めなければ`unknown`のまま残す。
        """
        with (self.directory / "reserve.lock").open("a+", encoding="utf-8") as lock:
            file_lock.acquire_lock(lock)
            try:
                record = _read(path)
                if record is None or not _abandoned(record):
                    return record
                predecessor = path.name.removeprefix(_HANDOFF_PREFIX)
                candidate = record.get("candidate")
                if candidate is None:
                    record = service_types.failed(record, [HANDOFF_FAILED, _HANDOFF_ABANDONED])
                    session_registry.finish_handoff(predecessor, None, state_root=self._state_root)
                else:
                    try:
                        resolution = session_registry.resolve(candidate, state_root=self._state_root)
                    except ValueError:
                        return record
                    ended = resolution.phase in session_registry.END_PHASES | session_registry.RELEASED_PHASES
                    status = resolution.resume_info.status if resolution.resume_info is not None else None
                    if resolution.phase in session_registry.ACTIVE_PHASES or (ended and status not in {None, "failed"}):
                        record = service_types.started(record, {"session_id": candidate, "cwd": record["cwd"]})
                        session_registry.finish_handoff(predecessor, candidate, state_root=self._state_root)
                    elif ended and status == "failed":
                        record = service_types.failed(
                            record, [HANDOFF_FAILED, f"後任の候補 {candidate} は失敗で終了した（status: failed）"]
                        )
                        session_registry.finish_handoff(predecessor, None, state_root=self._state_root)
                    else:
                        return record
                    record.pop("candidate", None)
                atomic_write(path, json.dumps(record))
                return record
            finally:
                file_lock.release_lock(lock)

    async def call(
        self,
        owner: str,
        params: CallToolRequestParams,
        start: Callable[[CallToolRequestParams], Awaitable[Any]],
        *,
        admit: Callable[[], None] | None = None,
        handoff_owners: Callable[[str], Awaitable[Collection[str]]] | None = None,
    ) -> CallToolResult:
        inputs = params.arguments or {}
        request_id = inputs.get("request_id")
        handoff = _handoff_status_id(request_id)
        if not isinstance(request_id, str) or not (handoff is not None or _valid_request_id(request_id)):
            raise ActionableError(Check.MISTAKE.explain("request_idには標準形式のUUID v4が必要です"), next_action=_USE_SAME_ID)
        path = self.directory / request_id
        if handoff is not None and agents_db.is_agent_id(handoff[0].removeprefix(_HANDOFF_PREFIX)):
            raise ActionableError(
                Check.MISTAKE.explain("`a2-`で始まる担当の引き継ぎでは、前任のIDからrequest_idを作れません"),
                next_action="新規起動と同じUUID v4をrequest_idにし、argumentsへ`handoff_from`を渡す",
            )
        if params.name == "start_status":
            if set(inputs) != {"request_id"}:
                raise ActionableError(Check.MISTAKE.explain("start_statusの引数はrequest_idだけです"), next_action=_USE_SAME_ID)
            if handoff is not None:
                key, attempt = handoff
                predecessor = key.removeprefix(_HANDOFF_PREFIX)
                owners = await handoff_owners(predecessor) if handoff_owners is not None else {owner}
                record = await self._owned_record_any(owners, self.directory / key)
                if record is not None and _abandoned(record):
                    record = await run_file_operation(self._settle_abandoned, self.directory / key)
                if record is None or attempt > record.get("attempt", 1):
                    return _response(request_id, None)
                if attempt < record.get("attempt", 1):
                    return _response(request_id, {"cwd": record["cwd"], "state": "failed", "diagnostics": [HANDOFF_FAILED]})
                return _response(request_id, record)
            record = await self._owned_record(owner, path)
            if record is not None:
                record = await run_file_operation(_settle_from_runner, path, record)
            return _response(request_id, record)

        arguments = inputs.get("arguments")
        if isinstance(arguments, dict) and agents_db.is_agent_id(arguments.get("handoff_from")):
            agent = await run_file_operation(agents_db.read, arguments["handoff_from"]) or {}
            arguments = {"cwd": agent.get("cwd"), **arguments}
        elif (
            set(inputs) != {"request_id", "arguments"}
            or not isinstance(arguments, dict)
            or handoff is not None
            or {"handoff_from", "handoff_retry_failed"}.intersection(arguments)
        ):
            raise ActionableError(
                Check.MISTAKE.explain("start_submitにはrequest_idと新規startのargumentsが必要です"),
                next_action=(
                    "新規起動はstartのスキーマに従ってargumentsを指定する。"
                    "引き継ぎはrequest_idを`handoff-<前任ID>`、argumentsを`handoff_from`と任意の`prompt`だけにする"
                ),
            )
        cwd = arguments.get("cwd")
        validate_cwd(cwd if isinstance(cwd, str) else "")
        receipt: asyncio.Future[service_types.StartRecord] = asyncio.get_running_loop().create_future()
        request = params.model_copy(update={"name": "start", "arguments": arguments})
        # MCP側だけの取消を受理と起動へ伝えない。pyfltr: allow-comment
        task = asyncio.create_task(self._submit(owner, path, request, start, receipt, admit=admit))
        self.tasks.add(task)
        task.add_done_callback(self._finished)
        try:
            return _response(request_id, await asyncio.shield(receipt))
        except _Full as full:
            return full.response(request_id)
        except asyncio.CancelledError:
            receipt.cancel()
            raise

    async def _submit(
        self,
        owner: str,
        path: pathlib.Path,
        params: CallToolRequestParams,
        start: Callable[[CallToolRequestParams], Awaitable[Any]],
        receipt: asyncio.Future[service_types.StartRecord],
        *,
        admit: Callable[[], None] | None,
    ) -> None:
        arguments = params.arguments or {}
        digest = hashlib.sha256(json.dumps(arguments, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
        try:
            record, created = await run_file_operation(self._reserve, owner, path, digest, arguments["cwd"], admit=admit)
        except asyncio.CancelledError:
            receipt.cancel()
            raise
        except Exception as error:  # noqa: BLE001  # 失敗を受付のfutureへ伝える
            if not receipt.done():
                receipt.set_exception(error)
            return

        def accept(state: service_types.StartRecord = record) -> None:
            if not receipt.done():
                receipt.set_result(state)

        if not created:
            accept()
            return
        # 担当の行ができる前に答えると、答えた直後に受付のプロセスが終わった時に依頼が消える。  # pyfltr: allow-comment
        with runner_client.ON_ACCEPTED.set(accept):
            try:
                settled = await self._run(path, record, params, start)
            except _Full as full:
                if not receipt.done():
                    receipt.set_exception(full)
                return
        accept(settled)

    def _reserve(
        self,
        owner: str,
        path: pathlib.Path,
        digest: str,
        cwd: str,
        *,
        admit: Callable[[], None] | None = None,
    ) -> tuple[service_types.StartRecord, bool]:
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "reserve.lock").open("a+", encoding="utf-8") as lock:
            file_lock.acquire_lock(lock)
            try:
                existing = _read(path)
                if existing is not None:
                    if not self._same_owner(existing["owner"], owner):
                        raise ActionableError(
                            Check.OWNER.explain("この要求IDは利用できません"), next_action="自身で生成した要求IDを指定する"
                        )
                    if existing["digest"] != digest:
                        raise ActionableError(
                            Check.MISTAKE.explain("同じ要求IDが異なる入力で受付済みです"), next_action=_USE_SAME_ID
                        )
                    return existing, False
                if admit is not None:
                    admit()
                record: service_types.Pending = {
                    "owner": owner,
                    "digest": digest,
                    "process": self.process,
                    "state": "pending",
                    "cwd": cwd,
                }
                atomic_write(path, json.dumps(record))
                return record, True
            finally:
                file_lock.release_lock(lock)

    async def _run(
        self,
        path: pathlib.Path,
        record: service_types.StartRecord,
        params: CallToolRequestParams,
        start: Callable[[CallToolRequestParams], Awaitable[Any]],
    ) -> service_types.StartRecord:
        try:
            with runner_client.REQUEST_ID.set(path.name), runner_client.REPLY_AWAITED.set(False):
                result = await start(params)
            if isinstance(result, CallToolResult) and result.is_error and refused_full(result.structured_content):
                await run_file_operation(path.unlink, missing_ok=True)
                raise _Full(result)
            if (settled := settle_failure(record, result)) is not None:
                record = settled
            elif isinstance(result, CallToolResult) and (data := result.structured_content) and data.get("session_id"):
                record = service_types.started(record, cast("service_types.StartResult", data))
            else:
                record = service_types.unknown(record)
        except _Full:
            raise
        except Exception as error:  # noqa: BLE001  # 成否を記録へ残し、例外ログに残す
            record = settle_failure(record, error) or record
            if record["state"] == "failed":
                _LOG.warning("非同期起動が委譲先の作成前に失敗しました: %s", "; ".join(record["diagnostics"]))
            else:
                _LOG.exception("非同期起動の成否を確定できません")
        if record["state"] != "started":
            record = await run_file_operation(_from_runner, path.name, record)
        await run_file_operation(atomic_write, path, json.dumps(record))
        return record

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOG.error("非同期起動の結果を保存できません", exc_info=error)

    async def close(self) -> None:
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _settle_from_runner(path: pathlib.Path, record: service_types.StartRecord) -> service_types.StartRecord:
    """受付の記録で成否が決まっていない要求を、runnerの担当の返答から確定する。  pyfltr: allow-comment

    受付のプロセスが動いていれば記録はそのプロセスが書くため、答えるだけで書かない。
    """
    if record["state"] not in {"pending", "unknown"}:
        return record
    settled = _from_runner(path.name, record)
    receiving = record["state"] == "pending" and process_alive(record["process"])
    if settled["state"] in {"started", "failed"} and not receiving:
        atomic_write(path, json.dumps(settled))
    return settled


def _from_runner(request_id: str, record: service_types.StartRecord) -> service_types.StartRecord:
    """担当のDBに保存した起動か交代があれば、その今の結果で受付の記録を作り直す。  pyfltr: allow-comment"""
    if (outcome := runner_client.submitted_outcome(request_id)) is None:
        return record
    if outcome.result is not None:
        return service_types.started(record, cast("service_types.StartResult", outcome.result))
    if outcome.error is None:
        # 担当は受付のプロセスと別に進むため、返答が書かれるまで起動中と答える。  # pyfltr: allow-comment
        return cast("service_types.Pending", {**record, "state": "pending", "process": process_identity(os.getpid())})
    failed = service_types.failed(record, [redact_secrets(outcome.reason)])
    failed["next_action"] = redact_secrets(outcome.next_action)
    if isinstance(failure := outcome.error.get(START_FAILURE_KEY), dict):
        failed[START_FAILURE_KEY] = failure
    return failed


def _valid_request_id(value: str) -> bool:
    if len(value) != 36:
        return False
    try:
        identifier = uuid.UUID(value)
    except ValueError:
        return False
    return identifier.version == 4 and str(identifier) == value


def _handoff_status_id(value: object) -> tuple[str, int] | None:
    if not isinstance(value, str) or not value.startswith(_HANDOFF_PREFIX):
        return None
    key, dot, number = value.partition(".")
    if not valid_session_id(key.removeprefix(_HANDOFF_PREFIX)):
        return None
    if not dot:
        return key, 1
    if not (number.isascii() and number.isdecimal() and number[0] != "0" and len(number) <= 9):
        return None
    attempt = int(number)
    return (key, attempt) if attempt > 1 else None


def _abandoned(record: service_types.StartRecord) -> bool:
    # 処理が自ら書いた`unknown`は応答を失った成否不明で、後任の有無を候補から判定できないため確定しない。  pyfltr: allow-comment
    return record.get("digest") == "handoff" and record["state"] == "pending" and not process_alive(record["process"])


def _read(path: pathlib.Path) -> service_types.StartRecord | None:
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


class _PastFailure(TypedDict):
    cwd: str
    state: Literal["failed"]
    diagnostics: list[str]


def _response(request_id: str, record: service_types.StartRecord | _PastFailure | None) -> CallToolResult:
    value: dict[str, Any] = {"request_id": request_id}
    if record is None:
        value["request_status"] = "not_found"
    else:
        state = record["state"]
        if record["state"] == "pending" and not process_alive(record["process"]):
            state = "unknown"
        value.update(request_status=state, cwd=record["cwd"])
        value.update(record.get("result", {}))
        if record["state"] == "started":
            # 保存した`status`は起動した時の値で、照会した時の状態ではない。  pyfltr: allow-comment
            value.pop("status", None)
            saved = value.get("next_action")
            value["next_action"] = f"{_SHOW_STARTED}。{saved}" if saved else _SHOW_STARTED
        if record.get("candidate") is not None and state in {"pending", "unknown"}:
            value["handoff_candidate"] = record.get("candidate")
        if record["state"] == "failed":
            value["diagnostics"] = record["diagnostics"]
            if not request_id.startswith(_HANDOFF_PREFIX):
                value["next_action"] = record.get("next_action") or _NOT_CREATED
            if isinstance(record.get(START_FAILURE_KEY), dict):
                value[START_FAILURE_KEY] = record.get(START_FAILURE_KEY)
        elif state == "unknown":
            if record.get("diagnostics"):
                value["diagnostics"] = record.get("diagnostics")
            value["next_action"] = _USE_SAME_ID
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))], structured_content=value
    )


def register_start_request_tools(mcp: AgentsServerMCP) -> None:
    @mcp.tool(
        name="start_submit",
        title="委譲起動の非同期受付",
        description=(
            "バックエンドを待たずに受付する。同じID・同じ入力を再提示しても再起動しない。"
            "満員ならrequest_statusをfullとして断り、要求を残さないので、同じIDで出し直せる。"
        ),
        annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True),
        structured_output=True,
    )
    async def start_submit(
        request_id: Annotated[
            str,
            Field(
                description="呼出元が起動前に生成・保持するUUID v4（標準形式）。`a2-`以外の前任の引き継ぎは`handoff-<前任ID>`"
            ),
        ],
        arguments: Annotated[
            dict[str, Any],
            Field(
                description=(
                    "startと同じ新規起動の引数（絶対cwdが必須）。引き継ぎは`handoff_from`だけを渡し、"
                    "request_idを`handoff-<前任ID>`にする（前任ごとの記録を予約した時点で応答する）。"
                    "前任が`a2-`で始まる時のrequest_idは新規起動と同じUUID v4とする"
                )
            ),
        ],
    ) -> dict[str, Any]:
        raise RuntimeError("非同期受付は会話を見分ける入口が応える")

    @mcp.tool(
        name="start_status",
        title="非同期受付の起動結果",
        description=(
            "同じ会話の起動結果を照会する。request_statusはnot_found、pending、started、failed、unknownのいずれか。"
            "startedならstartと同じsession_idとroot_session_id（ある場合）を終了待機へ渡す。"
            "担当の今の状態は返さないため、showで確かめる。"
            "新規起動はfailedの診断を解消してから新しいIDで再試行できる。pendingやunknownの間は再発行しない。"
        ),
        annotations=ToolAnnotations(read_only_hint=True),
        structured_output=True,
    )
    async def start_status(
        request_id: Annotated[str, Field(description="start_submitで保持したUUID v4か、前任のshowが返したhandoff_request_id")],
    ) -> dict[str, Any]:
        raise RuntimeError("非同期受付の照会は会話を見分ける入口が応える")
