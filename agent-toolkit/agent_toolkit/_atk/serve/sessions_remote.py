import asyncio
import json
import logging
import pathlib
import time
import typing

from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.serve import process_loop_remote, resident_client
from agent_toolkit._atk.serve import remote as _atk_serve_remote
from agent_toolkit._atk.serve.sessions_events import _relay_remote_notification, deliver_refresh
from agent_toolkit._atk.serve.sessions_models import (
    _NO_FALLBACK_ON_RPC_TIMEOUT,
    BACKOFF_INITIAL_SEC,
    BACKOFF_MAX_SEC,
    OPERATION_TIMEOUT_SEC,
    REMOTE_BOOTSTRAP,
    REMOTE_STREAM_LIMIT_BYTES,
    SessionsContext,
    SessionsState,
    SessionSummary,
    _isoformat,
    failure_level,
)
from agent_toolkit._common import display_time, stream_lines

logger = logging.getLogger("agent_toolkit._atk.serve.sessions")


# 単発SSHの失敗の表現と標準エラー出力の整形は計画ファイル画面と共通の契約とする。
RemoteHelperError = _atk_serve_remote.RemoteHelperError


async def default_ssh_runner(host: str, op: str, args: list[str]) -> str:
    """SSH経由でこの画面のリモートヘルパーを単発実行し、stdoutをUTF-8文字列で返す。

    `list`には常駐接続と同じ接続確立の打ち切りと生存確認を付け、上限が長くても
    到達できないホストの失敗を接続確立の段階で数秒のうちに返す。
    """
    return await _atk_serve_remote.run_remote_read(REMOTE_BOOTSTRAP, host, op, args, timeout=OPERATION_TIMEOUT_SEC[op])


class RemoteSessionClient(resident_client.ResidentHelperClient):
    def __init__(self, host: str, state: SessionsState) -> None:
        super().__init__(
            host,
            bootstrap=REMOTE_BOOTSTRAP,
            stream_limit=REMOTE_STREAM_LIMIT_BYTES,
            backoff=(BACKOFF_INITIAL_SEC, BACKOFF_MAX_SEC),
            logger=logger,
            exception_subject="session helper",
            stderr_label="セッション記録の常駐接続",
            connect_failure="セッション記録の常駐接続に失敗",
        )
        self.state = state

    async def request(self, op: str, args: dict[str, typing.Any] | None = None) -> dict[str, typing.Any]:
        """常駐SSH接続経由でRPCリクエストを送信し、応答辞書を返す。

        応答が操作ごとの上限（`OPERATION_TIMEOUT_SEC`）までに届かない場合は、操作名と上限秒数を含む`TimeoutError`を送出する。
        """
        return await self._request(op, args or {}, timeout=OPERATION_TIMEOUT_SEC[op])

    async def _read_events(self, stream: asyncio.StreamReader) -> None:
        async for chunk in stream_lines.iter_lines(stream):
            line = chunk.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as error:
                logger.warning("セッション記録の応答を解析できません host=%s: %s", self.host, error)
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "ready":
                self._mark_connected()
                await self._set_status("connected")
                if self.state.record_changed is not None:
                    self.state.record_changed(self.host)
                # 切断中の変更は通知されないため、一覧を取り直させる。  pyfltr: allow-comment
                await deliver_refresh(self.state)
                continue
            if event.get("type") == "response":
                self._resolve_response(event)
                continue
            await _relay_remote_notification(self.state, self.host, event)

    async def _set_status(self, status: str) -> None:
        async with self.state.lock:
            self.state.host_status[self.host] = status


def is_safe_remote_record_path(raw: str) -> bool:
    if not raw or not raw.endswith(session_record_format.RECORD_SUFFIX):
        return False
    path = pathlib.PureWindowsPath(raw) if "\\" in raw else pathlib.PurePosixPath(raw)
    return path.is_absolute() and ".." not in path.parts


def _check_remote_read_payload(payload: dict[str, typing.Any]) -> None:
    status = payload.get("read_failure")
    if status in (403, 404, 500, 503):
        _atk_serve_remote.raise_read_failure(status, payload.get("read_failure_kind"), diagnostic=payload.get("error"))


async def _remote_call(context: SessionsContext, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
    key = (host, op)
    try:
        payload = await read_remote(context, host, op, args)
    except Exception as error:
        if _atk_serve_remote.read_failure_status(error) == 500:
            reason = _atk_serve_remote.read_failure_diagnostic(error)
            if context.state.read_diagnostics.get(key) != reason:
                context.state.read_diagnostics[key] = reason
                logger.warning("リモートヘルパーで読み取りに失敗 host=%s op=%s: %s", host, op, reason)
        else:
            context.state.read_diagnostics.pop(key, None)
        raise
    context.state.read_diagnostics.pop(key, None)
    return payload


async def read_remote(context: SessionsContext, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """常駐RPCを優先し、未接続・失敗と、`_NO_FALLBACK_ON_RPC_TIMEOUT`以外の期限超過では単発SSHへ切り替える。"""
    client = context.state.clients.get(host)
    key = (host, op)
    if client is not None and client.is_connected():
        try:
            response = await client.request(op, args)
        except Exception as error:  # noqa: BLE001  # 失敗を分類し、記録してfallbackへ進む
            if isinstance(error, TimeoutError):
                first, previous = context.state.rpc_timeouts.get(key, (time.time(), 0))
                count = previous + 1
                context.state.rpc_timeouts[key] = (first, count)
                if count in {1, 2, 5} or count % 20 == 0:
                    logger.log(
                        failure_level(count),
                        "セッション記録のRPCが時間切れ host=%s op=%s: %d回（初回: %s）",
                        host,
                        op,
                        count,
                        display_time.format_display_time(first),
                    )
                if op in _NO_FALLBACK_ON_RPC_TIMEOUT:
                    raise
            else:
                logger.info("セッション記録のRPCに失敗 host=%s op=%s: %s（単発SSHへ）", host, op, error)
        else:
            if response.get("ok"):
                if previous_timeout := context.state.rpc_timeouts.pop(key, None):
                    first, count = previous_timeout
                    logger.info(
                        "セッション記録のRPCが回復 host=%s op=%s: 時間切れ%d回（初回: %s）",
                        host,
                        op,
                        count,
                        display_time.format_display_time(first),
                    )
                return response
            _check_remote_read_payload(response)
            logger.warning(
                "セッション記録のRPCがエラーを返した host=%s op=%s: %s（単発SSHへ）",
                host,
                op,
                _atk_serve_remote.stderr_excerpt(str(response.get("error", "")).encode()),
            )
    argument = {"read": "path", "search": "query"}.get(op)
    argv = [str(args[argument])] if argument is not None else []
    if op == "search" and "paths" in args:
        argv.append(str(args["paths"]))
    if op == "read" and isinstance(args.get("compress"), str):
        argv.append(args["compress"])
        if isinstance(args.get("prices"), str):
            argv.append(args["prices"])
    if op in process_loop_remote.OPS:
        argv = process_loop_remote.cli_argv(op, args)
    raw = await context.runner(host, op, argv)
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError(f"リモート応答の形式が不正です: host={host}")
    _check_remote_read_payload(payload)
    return payload


async def _remote_sessions(context: SessionsContext, host: str) -> tuple[list[SessionSummary], dict[str, str] | None]:
    """1台のリモートホストの一覧を取得する。取得できない場合は失敗の内容を警告として返す。"""
    try:
        payload = await _remote_call(context, host, "list", {})
    except Exception as error:  # noqa: BLE001  # 失敗を分類して警告として返す
        status = _atk_serve_remote.read_failure_status(error)
        reason = {
            403: "読み取り権限を確認してください。",
            404: "記録が見つかりません。",
            503: "一時的に取得できません。",
            500: "読む処理に不具合があります。「atk serve」のログに原因が残っています。",
        }[status]
        return [], {"host": host, "reason": f"記録を取得できません: {reason}", "retryable": str(status == 503).lower()}
    entries: list[SessionSummary] = []
    for item in payload.get("entries", []):
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        entries.append(
            SessionSummary(
                engine=str(item.get("engine", "")),
                host=host,
                cwd=item.get("cwd") if isinstance(item.get("cwd"), str) else None,
                first_user_message=(
                    item.get("first_user_message") if isinstance(item.get("first_user_message"), str) else None
                ),
                session_id=str(item.get("session_id", "")),
                path=str(item["path"]),
                started_at=item.get("started_at") if isinstance(item.get("started_at"), str) else None,
                updated_at=_isoformat(item["updated_at"]) if isinstance(item.get("updated_at"), (int, float)) else None,
                size=item.get("size") if isinstance(item.get("size"), int) else None,
                warning=item.get("warning") if isinstance(item.get("warning"), str) else None,
                parent_path=item.get("parent_path") if isinstance(item.get("parent_path"), str) else None,
                label=item.get("label") if isinstance(item.get("label"), str) else None,
            )
        )
    return entries, None


def _remote_subagents(engine: str, payload: dict[str, typing.Any]) -> tuple[list[dict[str, typing.Any]] | None, bool]:
    """リモートの読み取り応答から、サブエージェント一覧と判定不能かどうかを返す。

    リモートホストのdotfilesが古く、サブエージェント一覧を返さないリモートヘルパーが動いている場合は、
    読み取り自体が成功したままその欄だけが欠ける。サブエージェントがない場合と区別するため、
    欄がない応答は判定不能として扱う。Codexの記録はサブエージェントを持たないため判定不能としない。
    """
    if engine != "claude":
        return None, False
    found = payload.get("subagents")
    if not isinstance(found, list):
        return None, True

    return found or None, False
