from __future__ import annotations

import asyncio
import html
import time
import typing

import quart

from agent_toolkit._atk import glatasks, oauth
from agent_toolkit._atk.serve import read_thread
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, safe_base_path

CALLBACK_PATH = "/api/glatasks/oauth/callback"


def prune_pending(pending: dict[str, dict[str, typing.Any]], now: float) -> None:
    expired = [key for key, item in pending.items() if now - float(item.get("created_at", 0)) > oauth.STATE_TTL_SECONDS]
    for key in expired:
        pending.pop(key, None)


def callback_html(title: str, message: str, settings_url: str, *, ok: bool) -> str:
    escaped_title = html.escape(title)
    escaped_message = html.escape(message)
    escaped_url = html.escape(settings_url, quote=True)
    base_path = html.escape(safe_base_path(quart.request.root_path), quote=True)
    refresh = f'<meta http-equiv="refresh" content="2;url={escaped_url}">' if ok else ""
    return (
        f'<!doctype html><html lang="ja"><head><meta charset="utf-8">{refresh}'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{escaped_title} - atk serve</title><link rel="icon" type="image/svg+xml" href="{base_path}/favicon.svg">'
        f'<link rel="stylesheet" href="{base_path}/static/app.css"></head><body><main class="login-page">'
        '<section class="login-panel ui-panel ui-stack" data-plain aria-labelledby="result-heading">'
        f'<h1 id="result-heading" class="page-heading">{escaped_title}</h1>'
        f'<p class="ui-notice" data-tone="{"success" if ok else "error"}">{escaped_message}</p>'
        f'<p><a href="{escaped_url}">設定画面へ戻る</a></p></section></main></body></html>'
    )


def register(app: quart.Quart) -> None:
    pending_states: dict[str, dict[str, typing.Any]] = {}

    @app.get("/api/glatasks/status")
    async def glatasks_status() -> quart.Response:
        url, list_name = await read_thread.run(glatasks.configured_settings)
        status = await read_thread.run(glatasks.auth_status, url)
        return json_no_store({"url": url, "list_name": list_name, **status})

    @app.post("/api/glatasks/oauth/start")
    async def glatasks_oauth_start() -> tuple[dict[str, typing.Any], int]:
        data = await quart.request.get_json(silent=True)
        requested_url = data.get("url") if isinstance(data, dict) and isinstance(data.get("url"), str) else None
        raw_url = requested_url if requested_url else (await read_thread.run(glatasks.configured_settings))[0]
        try:
            url = glatasks.validate_http_url(raw_url, label="GLATasksのURL")
        except glatasks.GlatasksConfigError as error:
            return {"error": str(error)}, 400
        base_path = safe_base_path(quart.request.root_path)
        origin = quart.request.host_url.rstrip("/")
        redirect_uri = f"{origin}{base_path}{CALLBACK_PATH}"
        try:
            authorize_url, pending = await asyncio.to_thread(glatasks.start_oauth, url, redirect_uri)
        except glatasks.GlatasksConfigError as error:
            return {"error": str(error)}, 400
        except glatasks.GlatasksError as error:
            return {"error": str(error)}, 502
        prune_pending(pending_states, time.time())
        pending_states[str(pending["state"])] = pending
        return {"authorize_url": authorize_url}, 200

    @app.get(CALLBACK_PATH)
    async def glatasks_oauth_callback() -> quart.Response:
        base_path = safe_base_path(quart.request.root_path)
        settings_url = f"{base_path}/settings?group=integrations"
        error = quart.request.args.get("error")
        if error:
            return no_store(
                callback_html("GLATasks連携の中止", f"認可が拒否または中断されました: {error}", settings_url, ok=False),
                "text/html; charset=utf-8",
            )
        state = quart.request.args.get("state", "")
        code = quart.request.args.get("code", "")
        prune_pending(pending_states, time.time())
        pending = pending_states.pop(state, None)
        if pending is None or not code:
            return no_store(
                callback_html(
                    "GLATasks連携エラー",
                    "認可の検証情報が見つからないか期限切れです。設定画面からやり直してください。",
                    settings_url,
                    ok=False,
                ),
                "text/html; charset=utf-8",
            )
        try:
            await asyncio.to_thread(glatasks.finish_oauth, pending, code)
        except glatasks.GlatasksError as exc:
            return no_store(
                callback_html("GLATasks連携エラー", str(exc), settings_url, ok=False),
                "text/html; charset=utf-8",
            )
        return no_store(
            callback_html("GLATasks連携完了", "GLATasksとの連携が完了しました。設定画面へ戻ります。", settings_url, ok=True),
            "text/html; charset=utf-8",
        )

    @app.post("/api/glatasks/oauth/disconnect")
    async def glatasks_oauth_disconnect() -> tuple[dict[str, typing.Any], int]:
        removed = await asyncio.to_thread(glatasks.clear_auth)
        return {"disconnected": True, "removed": removed}, 200
