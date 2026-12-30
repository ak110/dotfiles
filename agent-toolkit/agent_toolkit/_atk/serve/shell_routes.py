import contextlib
import dataclasses
import functools
import hashlib
import html
import json
import re
import subprocess
import time
import typing

import filelock
import quart

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk.serve import assets, read_thread
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import runtime as _runtime
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.serve import updates as serve_updates
from agent_toolkit._atk.serve import wi_operations as _wi_operations
from agent_toolkit._atk.ssh.remote import read_failure_payload, read_failure_status
from agent_toolkit._atk.wi import attachments, uwi
from agent_toolkit._atk.wi import web_input as wi_web_input
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.session_record_paths import codex_record_roots

_BASE_PATH_ALLOWED_RE = re.compile(r"^/[A-Za-z0-9._~-][A-Za-z0-9._~/-]*$")


def safe_base_path(raw: str) -> str:
    if not raw:
        return ""
    candidate = raw.rstrip("/")
    if not candidate:
        return ""
    if "//" in candidate:
        return ""
    if not _BASE_PATH_ALLOWED_RE.fullmatch(candidate):
        return ""
    return candidate


def reason_without_cli_guidance(text: str) -> str:
    reason, separator, guidance = text.rpartition("\n")
    return reason if separator and guidance in Check else text


def saved_fields() -> dict[str, object]:
    saved: uwi.SavedAnswer | None = quart.g.get("saved_answer")
    post = {"saved_post_id": saved.post_id} if saved is not None and saved.post_id else {}
    changes: attachments.Changes | None = quart.g.get("attachment_changes")
    if changes is None:
        return {**post}
    return {
        **post,
        **({"masked_attachments": changes.masked} if changes.masked else {}),
        **({"added_hashes": changes.added_hashes} if changes.added_hashes else {}),
    }


def register_error_handlers(app: quart.Quart) -> None:

    @app.errorhandler(wi_web_input.MissingTargetRepoError)
    async def missing_target_repo(error: wi_web_input.MissingTargetRepoError) -> tuple[quart.Response, int]:
        return quart.jsonify(
            error=reason_without_cli_guidance(error.reason),
            next_action="対象リポジトリを選ぶか、本文先頭のfrontmatterにtarget_repoを指定する",
            code="missing_target_repo",
        ), 400

    @app.errorhandler(wi_web_input.WebInputError)
    async def input_error(error: wi_web_input.WebInputError) -> tuple[quart.Response, int]:

        code = {} if error.code is None else {"code": error.code}
        return quart.jsonify(error=reason_without_cli_guidance(error.reason), next_action=error.next_action, **code), 400

    @app.errorhandler(_wi_operations.WebApiInputError)
    async def web_api_input_error(error: _wi_operations.WebApiInputError) -> tuple[quart.Response, int]:
        return quart.jsonify(error=str(error)), 400

    @app.errorhandler(ActionableError)
    async def actionable_error(error: ActionableError) -> tuple[quart.Response, int]:
        return quart.jsonify(error=error.reason, next_action=error.next_action), 500

    @app.errorhandler(FileNotFoundError)
    async def not_found(error: FileNotFoundError) -> tuple[quart.Response, int]:
        return quart.jsonify(error=f"見つかりません: {error}"), 404

    @app.errorhandler(PermissionError)
    @app.errorhandler(TimeoutError)
    async def read_failed(error: Exception) -> tuple[quart.Response, int]:
        status = read_failure_status(error)
        return quart.jsonify(error="読み取り権限がありません。" if status == 403 else "一時的に取得できません。"), status

    @app.errorhandler(filelock.Timeout)
    async def lock_conflict(error: filelock.Timeout) -> tuple[quart.Response, int]:
        del error
        return quart.jsonify(
            error="別の操作が進行中です",
            code="lock_conflict",
            next_action="別の操作の終了を待って再試行する",
        ), 409

    @app.errorhandler(_atk_git_sync.RebaseInProgressError)
    async def rebase_in_progress(error: _atk_git_sync.RebaseInProgressError) -> tuple[quart.Response, int]:

        message = f"WIの保存リポジトリが{error}。次の操作: {error.next_action}"
        return quart.jsonify(error=message, code="rebase_in_progress"), 409

    @app.errorhandler(attachments.AttachmentConflict)
    async def attachment_conflict(error: attachments.AttachmentConflict) -> tuple[quart.Response, int]:
        return quart.jsonify(error=str(error), code="attachment_conflict"), 409

    @app.errorhandler(RuntimeError)
    async def edit_conflict(error: RuntimeError) -> tuple[quart.Response, int]:
        if str(error) != _wi_operations.EDIT_CONFLICT_MESSAGE:
            raise error
        return quart.jsonify(error=str(error), code="edit_conflict"), 409

    @app.errorhandler(_wi_operations.SyncIncompleteError)
    async def sync_incomplete(error: _wi_operations.SyncIncompleteError) -> tuple[quart.Response, int]:

        return quart.jsonify(error=str(error), code="sync_incomplete", **saved_fields()), 500

    @app.errorhandler(subprocess.CalledProcessError)
    async def git_error(error: subprocess.CalledProcessError) -> tuple[quart.Response, int]:
        mutation = quart.request.path.rsplit("/", 1)[-1]
        if quart.request.method in {"POST", "PUT"} and quart.request.path.startswith("/api/entries"):
            if _atk_git_sync.index_update_refused(error):
                state: serve_state.ServeState = app.config["SERVE_STATE"]
                message = _wi_operations.saved_commit_failure_message(state.root, mutation)
                return await sync_incomplete(_wi_operations.SyncIncompleteError(message))
            retry = "操作をやり直してください"
            if quart.request.method == "PUT":
                retry = "元のタブで再保存"
            elif mutation == "answer":
                retry = "元のタブで再送"
            return quart.jsonify(
                code="git_interrupted",
                error="保存結果は未確認です。",
                next_action=f"別タブで「今すぐ同期」。未反映なら{retry}。",
            ), 500
        status = 503 if quart.request.method == "GET" else 500
        current_state: serve_state.ServeState = app.config["SERVE_STATE"]
        next_action = _wi_operations.git_failure_next_action(current_state.root, app.config["PLANS_CONTEXT"].hostname)
        return quart.jsonify(error="Git同期に失敗しました", next_action=next_action, code="git_sync_failed"), status


SCREENS = ("wi", "plans", "process-loop", "agents", "sessions", "usage", "settings")
PAGES = {"": "wi", "wi-processing-lists": "plans"} | {screen: screen for screen in SCREENS if screen != "wi"}
"""URLのパスと、最初に出す画面。`static/shell_worker.js`の`pages`と合わせる。 pyfltr: allow-comment(連動先)"""


def render_index(
    plans_context: serve_plans.PlansContext,
    base_path: str,
    initial_screen: str,
) -> str:
    body, _bootstrap = _page_template(plans_context, base_path)
    for screen in SCREENS:
        placeholder = f"__{screen.upper().replace('-', '_')}_HIDDEN__"
        body = body.replace(placeholder, "" if initial_screen == screen else "hidden")
    return body.replace("__INITIAL_SCREEN__", initial_screen)


def _page_template(plans_context: serve_plans.PlansContext, base_path: str) -> tuple[str, dict[str, typing.Any]]:
    local_root_info = plans_context.state.root_info[plans_context.hostname]
    if len(local_root_info) == 1 and "" in local_root_info:
        root_dirs: dict[str, typing.Any] = {plans_context.hostname: plans_context.state.host_info[plans_context.hostname]}
    else:
        root_dirs = {plans_context.hostname: local_root_info}
    serve_bootstrap = {
        "base_path": base_path,
        "stall_ms": int(_runtime.SSE_STALL_SEC * 1000),
        "notice_delay_ms": int(_runtime.READ_NOTICE_SEC * 1000),
        "host_name": plans_context.hostname,
        "remote_hosts": plans_context.remote_hosts,
        "wi_root": str(quart.current_app.config["SERVE_STATE"].root),
        "assets": assets.ASSET_VERSION,
        "encrypted_transport": quart.current_app.config["SERVE_CONFIG"].encrypted_transport,
        "attachment_limits": attachments.SCREEN_LIMITS,
        "signed_in": (quart.request.scope.get("atk_session") or {}).get("passkey"),
    }
    plans_bootstrap = {
        "local_host_name": plans_context.hostname,
        "root_dirs": root_dirs,
    }
    body = (
        assets.HTML.replace("__BASE_PATH_HTML__", html.escape(base_path, quote=True))
        .replace("__SERVE_BOOTSTRAP_JSON__", json.dumps(serve_bootstrap, ensure_ascii=False).replace("</", "<\\/"))
        .replace("__PLANS_BOOTSTRAP_JSON__", json.dumps(plans_bootstrap, ensure_ascii=False).replace("</", "<\\/"))
    )
    return body, serve_bootstrap


def served_css() -> str:
    return f"{assets.CSS}\n@layer vendor {{\n{serve_plans.read_pygments_css()}\n}}"


def register_awi_asset_routes(app: quart.Quart, plans_context: serve_plans.PlansContext) -> None:

    @app.get("/")
    async def index() -> quart.Response:
        base_path = safe_base_path(quart.request.root_path)
        body = render_index(plans_context, base_path, "wi")
        return quart.Response(body, content_type="text/html; charset=utf-8")

    @app.get("/static/app.css")
    async def css() -> quart.Response:
        return quart.Response(served_css(), content_type="text/css; charset=utf-8")

    @app.get("/api/shell")
    async def shell() -> quart.Response:
        """別々に取ると、間に`atk serve`が更新された時に新旧のファイルが混ざり、画面が動かないため、1つの応答にまとめる。
        pyfltr: allow-comment(判断の理由)
        """
        body, bootstrap = _page_template(plans_context, safe_base_path(quart.request.root_path))
        scripts = {
            f"static/{name}": {"type": "text/javascript; charset=utf-8", "body": text} for name, text in assets.SCRIPTS.items()
        }
        files = {**scripts, "static/app.css": {"type": "text/css; charset=utf-8", "body": served_css()}}
        content = {"bootstrap": bootstrap, "html": body, "pages": PAGES, "files": files}
        version = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:16]
        if quart.request.args.get("have") == version:
            return json_no_store({"version": version})
        return json_no_store({"version": version, **content})


def register_shell_routes(app: quart.Quart) -> None:

    @app.after_request
    async def mark_assets(response: quart.Response) -> quart.Response:
        response.headers["X-Atk-Assets"] = assets.ASSET_VERSION
        return response

    @app.get("/static/<name>.js")
    async def javascript(name: str) -> quart.Response:
        body = assets.SCRIPTS.get(f"{name}.js")
        if body is None:
            raise FileNotFoundError(f"{name}.js")
        return no_store(body, "text/javascript; charset=utf-8")

    @app.get("/manifest.webmanifest")
    async def manifest() -> quart.Response:
        base_path = safe_base_path(quart.request.root_path)
        root_url = f"{base_path}/"
        body = {
            "name": "atk serve",
            "short_name": "atk serve",
            "start_url": root_url,
            "scope": root_url,
            "display": "standalone",
            "theme_color": assets.THEME_COLOR,
            "background_color": assets.THEME_COLOR,
            "icons": [
                {
                    "src": f"{base_path}/favicon.svg",
                    "sizes": "192x192 512x512 any",
                    "type": "image/svg+xml",
                    "purpose": "any",
                }
            ],
        }
        response = quart.Response(json.dumps(body, ensure_ascii=False), content_type="application/manifest+json")
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/favicon.svg")
    async def favicon_svg() -> quart.Response:
        return quart.Response(
            assets.FAVICON_SVG,
            content_type="image/svg+xml; charset=utf-8",
            headers={"Cache-Control": "public, max-age=3600"},
        )


def no_store(body: str | bytes, content_type: str, *, status: int = 200) -> quart.Response:
    return quart.Response(body, status=status, content_type=content_type, headers={"Cache-Control": "no-store"})


@functools.lru_cache(maxsize=4096)
def _assistant_html(text: str) -> str:
    return _wi_operations.MARKDOWN.render(text)


def with_assistant_html(detail: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """`sessions.py`の表示モデルは`agents_server`のログ出力も使うため、HTMLはこの応答にだけ加える。
    対象をアシスタントの発言に限るのは、他の種別がツールの入出力や挿入本文など記号をそのまま読む本文だからである。
    pyfltr: allow-comment(判断の理由)
    """
    events = []
    for event in detail.get("events", []):
        text = event.get("text") if isinstance(event, dict) else None
        if isinstance(event, dict) and event.get("kind") in {"assistant", "user_report"} and isinstance(text, str) and text:
            event = {**event, "html": _assistant_html(text)}
        events.append(event)
    return {**detail, "events": events}


def _plan_read_error_response(error: serve_plans.PlanFileError) -> quart.Response:
    response = no_store(error.message, "text/plain; charset=utf-8", status=error.status)
    if error.kind is not None:
        response.headers["X-Atk-Read-Failure"] = error.kind
    return response


def read_error_response(error: Exception) -> quart.Response:
    failure = read_failure_payload(error)
    kind = str(failure["read_failure_kind"])
    message = {
        "permission": "アクセスが拒否されました。接続先の認証または読み取り権限を確認してください。",
        "missing": "記録が見つかりません。対象を選び直してください。",
        "timeout": "応答が時間内に戻りませんでした。",
        "transport": "接続が中断しました。",
        "temporary": "一時的に取得できませんでした。",
        "unknown": "読む処理に不具合があり、取得できません。「atk serve」のログに原因が残っています。",
    }[kind]
    response = json_no_store({"error": message})
    response.status_code = int(failure["read_failure"])
    response.headers["X-Atk-Read-Failure"] = kind
    return response


def json_no_store(payload: typing.Any) -> quart.Response:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8", "replace")
    return no_store(body, "application/json; charset=utf-8")


def register_plan_routes(app: quart.Quart, context: serve_plans.PlansContext) -> None:

    @app.get("/plans")
    @app.get("/wi-processing-lists")
    async def plans_index() -> quart.Response:
        base_path = safe_base_path(quart.request.root_path)
        body = render_index(context, base_path, "plans")
        return no_store(body, "text/html; charset=utf-8")

    @app.get("/api/review-records/host-status")
    async def plans_host_status() -> quart.Response:
        async with context.state.lock:
            snapshot = dict(context.state.host_status)
        return json_no_store(snapshot)

    @app.post("/api/review-records/retry-host")
    async def plans_retry_host() -> quart.Response:
        host = quart.request.args.get("host", "")
        watcher = context.state.remote_watchers.get(host)
        if watcher is None or host not in context.remote_hosts:
            return no_store("", "text/plain", status=404)
        watcher.retry()
        return no_store("", "text/plain", status=204)

    @app.get("/api/review-records/host-info")
    async def plans_host_info() -> quart.Response:
        async with context.state.lock:
            snapshot = dict(context.state.host_info)
        return json_no_store(snapshot)

    @app.get("/api/review-records/root-info")
    async def plans_root_info() -> quart.Response:
        async with context.state.lock:
            snapshot = json.loads(json.dumps(context.state.root_info, ensure_ascii=False))
        return json_no_store(snapshot)

    @app.get("/api/review-records/root-status")
    async def plans_root_status() -> quart.Response:
        async with context.state.lock:
            snapshot = json.loads(json.dumps(context.state.root_status, ensure_ascii=False))
        return json_no_store(snapshot)

    @app.get("/api/review-records/files")
    async def plans_files() -> quart.Response:
        entries = await serve_plans.all_entries(context)
        return json_no_store([dataclasses.asdict(entry) for entry in entries])

    @app.get("/api/review-records/search")
    async def plans_search() -> quart.Response:
        targets = tuple(dict.fromkeys(quart.request.args.getlist("host")))
        if any(host not in context.remote_hosts for host in targets):
            return no_store("invalid host", "text/plain; charset=utf-8", status=400)
        failures: dict[str, int] = {}
        matched = await serve_plans.search_entries(context, quart.request.args.get("q", ""), failures=failures, targets=targets)
        if matched is None:
            return no_store("search superseded", "text/plain; charset=utf-8", status=409)
        entries = [dataclasses.asdict(entry) for entry in matched]
        if failures or targets:
            return json_no_store({"entries": entries, "failures": failures})
        return json_no_store(entries)

    @app.get("/api/review-records/file")
    async def plans_file() -> quart.Response:
        host, source_id, rel = await _plan_request_target(context)
        try:
            body = await serve_plans.render_file_html(context, host, source_id, rel)
        except serve_plans.PlanFileError as error:
            return _plan_read_error_response(error)
        return no_store(body, "text/html; charset=utf-8")

    @app.get("/api/review-records/raw")
    async def plans_raw() -> quart.Response:

        host, source_id, rel = await _plan_request_target(context)
        try:
            text = await serve_plans.resolve_text(context, host, source_id, rel)
        except serve_plans.PlanFileError as error:
            return _plan_read_error_response(error)
        content_type = "text/plain; charset=utf-8" if serve_plans.is_review_table_path(rel) else "text/markdown; charset=utf-8"
        return no_store(text, content_type)


_STREAM_LIMIT = 128


def event_stream(events: typing.AsyncGenerator[str]) -> quart.Response:
    state: serve_state.ServeState = quart.current_app.config["SERVE_STATE"]
    if state.open_streams >= _STREAM_LIMIT:
        response = json_no_store(
            {"error": "開いている画面が多すぎるため、更新を受け取れません。使わない画面を閉じて読み込み直してください。"}
        )
        response.status_code = 503
        return response

    async def counted() -> typing.AsyncGenerator[str]:
        state.open_streams += 1
        try:
            async with contextlib.aclosing(events) as opened:
                async for item in opened:
                    yield item
        finally:
            state.open_streams -= 1

    response = quart.Response(
        counted(), content_type="text/event-stream", headers={"Cache-Control": "no-store", "Connection": "keep-alive"}
    )
    # Quartの既定（60秒）では送信だけが打ち切られ、接続は開いたまま更新が届かなくなる。 pyfltr: allow-comment(外部制約)
    response.timeout = None
    return response


async def _plan_request_target(context: serve_plans.PlansContext) -> tuple[str, str, str]:
    rel = quart.request.args.get("path")
    if not rel:
        raise _wi_operations.WebApiInputError("pathを指定してください")
    host = quart.request.args.get("host")
    if host is None:
        host = context.hostname
    if host != context.hostname and host not in context.remote_hosts:
        raise _wi_operations.WebApiInputError("未知のhostです")
    requested_source = quart.request.args.get("source") or quart.request.args.get("source_id") or ""
    source_id = await serve_plans.resolve_source_id(context, host, requested_source, rel)
    if source_id is None:
        raise _wi_operations.WebApiInputError("sourceを解決できません")
    return host, source_id, rel


def register_session_routes(
    app: quart.Quart,
    context: serve_sessions.SessionsContext,
    plans_context: serve_plans.PlansContext,
) -> None:

    @app.get("/sessions")
    async def sessions_index() -> quart.Response:
        base_path = safe_base_path(quart.request.root_path)
        body = render_index(plans_context, base_path, "sessions")
        return no_store(body, "text/html; charset=utf-8")

    @app.get("/api/sessions/list")
    async def sessions_list() -> quart.Response:
        entries, warnings = await serve_sessions.list_sessions(context)
        roots = [str(root) for root in (context.claude_home / "projects", *codex_record_roots(context.codex_home))]
        return json_no_store({"sessions": [entry.to_json() for entry in entries], "warnings": warnings, "roots": roots})

    @app.post("/api/sessions/search")
    async def sessions_search() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        raw = payload.get("query") if isinstance(payload, dict) and set(payload) <= {"query", "retry"} else None
        query = raw.strip().casefold() if isinstance(raw, str) else ""
        if not 0 < len(query) <= 1024:
            raise _wi_operations.WebApiInputError("検索語はqueryに1〜1024文字で指定してください")
        targets = payload.get("retry")
        if targets is not None and (
            not isinstance(targets, dict)
            or any(
                host not in (context.hostname, *context.remote_hosts)
                or (
                    paths is not None
                    and (
                        not isinstance(paths, list)
                        or len(paths) > 2000
                        or any(not isinstance(path, str) or len(path) > 1024 for path in paths)
                    )
                )
                for host, paths in targets.items()
            )
        ):
            raise _wi_operations.WebApiInputError("検索の再取得対象が不正です")
        matches, unavailable, retry = await serve_sessions.search_sessions(context, query, targets)
        return json_no_store(
            {
                "matches": [[entry.host, entry.engine, entry.path] for entry in matches],
                "incomplete": bool(unavailable or retry),
                "unavailable": unavailable,
                "retry": retry,
            }
        )

    def session_target() -> tuple[str, str, str]:
        unknown = set(quart.request.args) - {"host", "engine", "path"}
        if unknown:
            raise _wi_operations.WebApiInputError(f"未知のqueryです: {', '.join(sorted(unknown))}")
        engine = quart.request.args.get("engine", "")
        path = quart.request.args.get("path", "")
        if not engine or not path:
            raise _wi_operations.WebApiInputError("engineとpathを指定してください")
        return quart.request.args.get("host") or context.hostname, engine, path

    @app.get("/api/sessions/detail")
    async def sessions_detail() -> quart.Response | tuple[quart.Response, int]:
        host, engine, path = session_target()
        try:
            detail = await serve_sessions.session_detail(context, engine, host, path)
            detail = await read_thread.run(with_assistant_html, detail)
        except serve_sessions.SessionNotFoundError as error:
            raise FileNotFoundError(str(error)) from error
        except Exception as error:  # noqa: BLE001  # 失敗を読取エラーの応答へ変換する
            return read_error_response(error)
        return json_no_store(detail)

    @app.get("/api/sessions/cost")
    async def sessions_cost() -> quart.Response:
        host, engine, path = session_target()
        try:
            cost = await serve_sessions.session_cost(context, engine, host, path)
        except serve_sessions.SessionNotFoundError as error:
            raise FileNotFoundError(str(error)) from error
        return json_no_store({"cost": cost})

    @app.get("/api/sessions/host-status")
    async def sessions_host_status() -> quart.Response:
        return json_no_store({"hosts": await serve_sessions.host_status(context)})


def _render_wi_notice(event: str) -> tuple[str, str]:
    return event, json.dumps({"published_at_ms": round(time.time() * 1000)})


def register_update_routes(
    app: quart.Quart,
    plans_context: serve_plans.PlansContext,
    sessions_context: serve_sessions.SessionsContext,
) -> None:

    @app.get("/api/updates")
    async def updates() -> quart.Response:
        state: serve_state.ServeState = quart.current_app.config["SERVE_STATE"]
        kinds = (
            serve_updates.Kind("wi", state.subscribe, state.unsubscribe, _render_wi_notice),
            serve_updates.Kind(
                "plans",
                functools.partial(serve_plans.subscribe, plans_context.state),
                functools.partial(serve_plans.unsubscribe, plans_context.state),
            ),
            serve_updates.Kind(
                "sessions",
                functools.partial(serve_sessions.subscribe, sessions_context.state),
                functools.partial(serve_sessions.unsubscribe, sessions_context.state),
            ),
        )
        return event_stream(serve_updates.stream(kinds, state.shutdown_requested))
