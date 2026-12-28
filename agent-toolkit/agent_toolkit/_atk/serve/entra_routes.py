from __future__ import annotations

import asyncio
import threading
import time
import typing

import quart

from agent_toolkit._atk import mail_graph
from agent_toolkit._atk.serve import mail_sync, read_thread, wi_operations
from agent_toolkit._atk.serve.glatasks_routes import callback_html, prune_pending
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, safe_base_path

CALLBACK_PATH = "/api/entra/oauth/callback"


def _redirect_uri() -> str:
    return f"{quart.request.host_url.rstrip('/')}{safe_base_path(quart.request.root_path)}{CALLBACK_PATH}"


def _status(sync: mail_sync.MailSync) -> dict[str, typing.Any]:
    settings = mail_graph.configured_settings()
    auth = mail_graph.load_auth()
    usable = mail_graph.usable_auth(settings)
    return {
        "configured": settings.complete,
        "connected": usable is not None,
        "saved": auth is not None,
        "address": usable["address"] if usable is not None else None,
        "last": sync.last(usable["since"]) if usable is not None else None,
    }


def register(app: quart.Quart, operations: wi_operations.Operations, stopping: threading.Event) -> None:
    pending_logins: dict[str, dict[str, typing.Any]] = {}
    sync = mail_sync.MailSync(operations, mail_sync.default_path(), stopping)
    mail_sync.register(app, sync)

    @app.get("/api/entra/status")
    async def entra_status() -> quart.Response:
        return json_no_store({**await read_thread.run(lambda: _status(sync)), "redirect_uri": _redirect_uri()})

    @app.post("/api/entra/oauth/start")
    async def entra_login() -> tuple[dict[str, typing.Any], int]:
        settings = await read_thread.run(mail_graph.configured_settings)
        try:
            authorize_url, pending = await asyncio.to_thread(mail_graph.start_login, settings, _redirect_uri())
        except mail_graph.MailError as error:
            return {"error": str(error)}, 400
        prune_pending(pending_logins, time.time())
        pending_logins[str(pending["state"])] = pending
        return {"authorize_url": authorize_url}, 200

    @app.get(CALLBACK_PATH)
    async def entra_callback() -> quart.Response:
        settings_url = f"{safe_base_path(quart.request.root_path)}/settings?group=integrations"

        def page(title: str, message: str, *, ok: bool = False) -> quart.Response:
            return no_store(callback_html(title, message, settings_url, ok=ok), "text/html; charset=utf-8")

        prune_pending(pending_logins, time.time())
        pending = pending_logins.pop(quart.request.args.get("state", ""), None)
        if reason := quart.request.args.get("error_description") or quart.request.args.get("error"):
            return page("Entra IDのログインに失敗しました", f"Microsoftがログインを断りました。{reason}")
        code = quart.request.args.get("code", "")
        if pending is None or not code:
            return page("Entra IDのログインに失敗しました", "ログインの期限が切れました。設定画面からやり直してください。")
        settings = await read_thread.run(mail_graph.configured_settings)
        try:
            await asyncio.to_thread(mail_graph.finish_login, settings, pending, code)
        except mail_graph.MailError as error:
            return page("Entra IDのログインに失敗しました", str(error))
        sync.wake()
        return page(
            "Entra IDのログインが終わりました", "確認事項を自分宛てのメールで受け取れます。設定画面へ戻ります。", ok=True
        )

    @app.post("/api/entra/oauth/disconnect")
    async def entra_disconnect() -> tuple[dict[str, typing.Any], int]:
        return {"removed": await asyncio.to_thread(mail_graph.clear_auth)}, 200
