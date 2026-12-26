import copy
import typing
from collections.abc import Callable

import quart

from agent_toolkit._atk.serve import read_thread, retained
from agent_toolkit._atk.serve.agent_records import AgentRecordIndex, TitleCache, agent_ids, record_id, single_record
from agent_toolkit._atk.serve.sessions_models import SessionsContext
from agent_toolkit._atk.serve.sessions_remote import _remote_call, is_safe_remote_record_path
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, read_error_response, render_index, safe_base_path
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt


def _attach_record(
    row: dict[str, typing.Any],
    records: dict[str, list[dict[str, str]]],
    host: str,
) -> None:
    engine = row.get("engine")
    candidates = [record for record in records.get(record_id(row), []) if not engine or engine == record["engine"]]
    if (record := single_record(row, records)) is not None:
        row["record"] = {**record, "host": host}
    elif engine and engine not in {"claude", "codex"}:
        row["record_error"] = "このエンジンの記録はセッション画面で扱いません。"
        row["record_unsupported"] = True
    elif candidates:
        row["record_error"] = "同じIDの記録が複数あり、特定できません。"


AgentListing = Callable[[], list[dict[str, typing.Any]]]


def _empty_listing() -> list[dict[str, typing.Any]]:
    return []


def register_agent_routes(app: quart.Quart, context: SessionsContext, listing: AgentListing | None) -> None:
    observations = retained.for_app(app)

    async def read_remote(host: str) -> dict[str, typing.Any]:
        result = await _remote_call(context, host, "agents-list", {})
        if not isinstance(result.get("roots"), list):
            raise ValueError("一覧の形式が不正です")
        return result

    observations.register("agents-list", read_remote, 10, lambda: context.remote_hosts, watched_only=True)
    failures: dict[str, str] = {}
    record_index = AgentRecordIndex()
    titles = TitleCache()

    async def read_local(_host: str) -> dict[str, typing.Any]:
        roots = await read_thread.run(listing or _empty_listing)
        try:
            watch = context.state.record_watch
            records = await read_thread.run(
                record_index.locate,
                context.claude_home,
                context.codex_home,
                agent_ids(roots),
                watch.tracker if watch is not None else None,
            )
        except OSError:
            records = {}
        return {"roots": roots, "records": records}

    observations.register("local-agents", read_local, 10, watched_only=True)

    @app.get("/agents")
    async def agents_index() -> quart.Response:
        return no_store(
            render_index(app.config["PLANS_CONTEXT"], safe_base_path(quart.request.root_path), "agents"),
            "text/html; charset=utf-8",
        )

    @app.get("/api/agents/hosts")
    async def agent_hosts() -> quart.Response:
        return json_no_store({"local": context.hostname, "remote": list(context.remote_hosts)})

    def requested_host() -> str | None:
        host = quart.request.args.get("host")
        if host is not None and host not in context.remote_hosts:
            raise WebInputError("ホストが不正です", next_action="設定済みのホストを選び直す")
        return host

    @app.post("/api/agents/refresh")
    async def agents_refresh() -> quart.Response:
        await observations.reread("agents-list", requested_host() or "")
        return json_no_store({"requested": True})

    @app.get("/api/agents/list")
    async def agents_list() -> quart.Response:
        host = requested_host()
        if host is None:
            payload = await observations.local("local-agents")
            roots = copy.deepcopy(payload["roots"])
            records = payload["records"]
        else:
            entry = observations.get("agents-list", host)
            if entry.value is None and entry.error is None:
                return json_no_store({"pending": True})
            try:
                if entry.shown_error is not None:
                    raise entry.shown_error
                assert entry.value is not None
                payload = entry.value
                roots = copy.deepcopy(payload["roots"])
            except Exception as error:  # noqa: BLE001  # リモート読取の失敗を分類して応答へ変換する
                response = read_error_response(error)
                kind = response.headers["X-Atk-Read-Failure"]
                if failures.get(host) != kind:
                    reason = (
                        type(error).__name__
                        if kind == "unknown" and (host, "agents-list") in context.state.read_diagnostics
                        else diagnostic_excerpt(str(error), collapse_whitespace=True, tail_chars=500)
                    )
                    failures[host] = kind
                    app.logger.warning("エージェント一覧を取得できません host=%s kind=%s: %s", host, kind, reason)
                return response
            if failures.pop(host, None) is not None:
                app.logger.info("エージェント一覧の取得が回復しました host=%s", host)
            raw_records = payload.get("records")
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
            _attach_record(row, records, host or context.hostname)
            for child in row["children"]:
                _attach_record(child, records, host or context.hostname)
        if host is None:
            await read_thread.run(titles.attach, roots)
        return json_no_store({"roots": roots})
