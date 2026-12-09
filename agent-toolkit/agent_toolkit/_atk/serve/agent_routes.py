import asyncio
import pathlib
import threading
import typing
from collections.abc import Callable

import quart

from agent_toolkit._atk.serve.agent_records import AgentRecordIndex, agent_ids
from agent_toolkit._atk.serve.session_watch import first_user_message
from agent_toolkit._atk.serve.sessions_models import SessionsContext
from agent_toolkit._atk.serve.sessions_remote import _remote_call, is_safe_remote_record_path
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, read_error_response, render_index, safe_base_path
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt


def _attach_record(
    row: dict[str, typing.Any],
    records: dict[str, list[dict[str, str]]],
    host: str,
    *,
    unavailable: bool,
) -> None:
    engine = row.get("engine")
    candidates = [record for record in records.get(row["id"], []) if not engine or engine == record["engine"]]
    if len(candidates) == 1:
        row["record"] = {**candidates[0], "host": host}
    elif engine and engine not in {"claude", "codex"}:
        row["record_error"] = "このエンジンの記録はセッション画面で扱いません。"
        row["record_unsupported"] = True
    elif unavailable:
        row["record_error"] = "記録の所在を確認できません。次の一覧取得で再確認します。"
    elif candidates:
        row["record_error"] = "同じIDの記録が複数あり、特定できません。"


AgentListing = Callable[[bool], list[dict[str, typing.Any]]]


def _empty_listing(_include_terminated: bool) -> list[dict[str, typing.Any]]:
    return []


class TitleCache:
    """ローカルの根の行へ、会話の最初の発話を題名として付ける。  pyfltr: allow-comment

    根の行は委譲先と違いラベルを持たず、エンジン名だけではどの会話か区別できない。
    最初の発話は変わらないため、読めた題名を記録のパスごとに保ち、一覧から消えた根の分は捨てる。
    読めなかった題名は保たず、記録が書き足された後の取得で読み直す。
    一覧の取得は別々のスレッドで重なるため、保持する題名の読み書きはロックの中で行う。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._titles: dict[str, str] = {}

    def attach(self, roots: list[dict[str, typing.Any]]) -> None:
        current = {row["record"]["path"] for row in roots if row.get("record") is not None}
        with self._lock:
            for path in [path for path in self._titles if path not in current]:
                del self._titles[path]
            known = dict(self._titles)
        for row in roots:
            record = row.get("record")
            if record is None or row.get("title"):
                continue
            path = record["path"]
            title = known.get(path)
            if title is None:
                title = first_user_message(pathlib.Path(path), record["engine"])
                if title:
                    with self._lock:
                        self._titles[path] = title
            if title:
                row["title"] = title


def register_agent_routes(app: quart.Quart, context: SessionsContext, listing: AgentListing | None) -> None:
    failures: dict[str, str] = {}
    record_index = AgentRecordIndex()
    titles = TitleCache()

    @app.get("/agents")
    async def agents_index() -> quart.Response:
        return no_store(
            render_index(app.config["PLANS_CONTEXT"], safe_base_path(quart.request.root_path), "agents"),
            "text/html; charset=utf-8",
        )

    @app.get("/api/agents/hosts")
    async def agent_hosts() -> quart.Response:
        return json_no_store({"local": context.hostname, "remote": list(context.remote_hosts)})

    @app.get("/api/agents/list")
    async def agents_list() -> quart.Response:
        host = quart.request.args.get("host")
        include_terminated = quart.request.args.get("terminated", "0")
        if include_terminated not in {"0", "1"} or (host is not None and host not in context.remote_hosts):
            raise WebInputError("ホストまたは表示条件が不正です", next_action="設定済みのホストと表示条件を選び直す")
        unavailable = False
        if host is None:
            roots = await asyncio.to_thread(listing or _empty_listing, include_terminated == "1")
            try:
                watch = context.state.record_watch
                records = await asyncio.to_thread(
                    record_index.locate,
                    context.claude_home,
                    context.codex_home,
                    agent_ids(roots),
                    watch.tracker if watch is not None else None,
                )
            except OSError:
                records = {}
                unavailable = True
        else:
            op = "agents-list-all" if include_terminated == "1" else "agents-list"
            try:
                payload = await _remote_call(context, host, op, {})
                roots = payload["roots"]
                if not isinstance(roots, list):
                    raise ValueError("一覧の形式が不正です")
            except Exception as error:  # noqa: BLE001  # リモート読取の失敗を分類して応答へ変換する
                response = read_error_response(error)
                kind = response.headers["X-Atk-Read-Failure"]
                if failures.get(host) != kind:
                    reason = (
                        type(error).__name__
                        if kind == "unknown" and (host, op) in context.state.read_diagnostics
                        else diagnostic_excerpt(str(error), collapse_whitespace=True, tail_chars=500)
                    )
                    failures[host] = kind
                    app.logger.warning("エージェント一覧を取得できません host=%s kind=%s: %s", host, kind, reason)
                return response
            if failures.pop(host, None) is not None:
                app.logger.info("エージェント一覧の取得が回復しました host=%s", host)
            raw_records = payload.get("records")
            unavailable = not isinstance(raw_records, dict)
            records = (
                {
                    ident: [
                        item
                        for item in items
                        if isinstance(item, dict)
                        and item.get("engine") in ("claude", "codex")
                        and isinstance(item.get("path"), str)
                        and is_safe_remote_record_path(item["path"])
                    ]
                    for ident, items in raw_records.items()
                    if isinstance(items, list)
                }
                if isinstance(raw_records, dict)
                else {}
            )
        for row in roots:
            _attach_record(row, records, host or context.hostname, unavailable=unavailable)
            for child in row["children"]:
                _attach_record(child, records, host or context.hostname, unavailable=unavailable)
        if host is None:
            await asyncio.to_thread(titles.attach, roots)
        return json_no_store({"roots": roots})
