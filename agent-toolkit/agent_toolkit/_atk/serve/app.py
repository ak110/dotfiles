import asyncio
import dataclasses
import pathlib
import typing

import pytilpack.quart
import pytilpack.secrets
import quart
import quart.json.provider

from agent_toolkit._atk import serve_config
from agent_toolkit._atk import service_versions as versions
from agent_toolkit._atk.serve import (
    agent_routes,
    auth,
    entra_routes,
    glatasks_routes,
    process_loop_drain,
    process_loop_glatasks,
    process_loop_status,
    process_loop_transcript,
    remote_reads,
    request_parts,
    settings_routes,
    usage_routes,
    web_push,
    write_replay,
)
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import runtime as _runtime
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import shell_routes as _shell_routes
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.serve import timings as _timings
from agent_toolkit._atk.serve import wi_operations as _wi_operations
from agent_toolkit._atk.serve import wi_routes as _wi_routes
from agent_toolkit._atk.wi import entry_index as _entry_index
from agent_toolkit._common import state_paths as _state_paths


def _well_formed(value: typing.Any) -> typing.Any:
    if isinstance(value, str):
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, list):
        return [_well_formed(item) for item in value]
    if isinstance(value, dict):
        return {key: _well_formed(item) for key, item in value.items()}
    return value


class JsonProvider(quart.json.provider.DefaultJSONProvider):
    """片割れはUTF-8で保存できず、書き込みの途中で失敗する。 pyfltr: allow-comment(外部制約)"""

    def loads(self, s: str | bytes, **kwargs: typing.Any) -> typing.Any:
        return _well_formed(super().loads(s, **kwargs))


def secret_key_path() -> pathlib.Path:
    return _state_paths.state_dir() / "serve" / "secret_key"


def _plans_context(config: serve_config.ServeConfig) -> serve_plans.PlansContext:
    return serve_plans.create_context(
        root=pathlib.Path(config.plans.root).expanduser() if config.plans.root else None,
        remote_hosts=config.plans.remote_hosts,
    )


def _sessions_context(config: serve_config.ServeConfig) -> serve_sessions.SessionsContext:
    return serve_sessions.create_context(
        remote_hosts=config.sessions.remote_hosts,
    )


async def create_app_async(
    private_notes: pathlib.Path,
    config: serve_config.ServeConfig,
    state: serve_state.ServeState,
    *,
    agent_listing: agent_routes.AgentListing | None = None,
) -> quart.Quart:
    plans = await serve_plans.create_context_async(
        root=pathlib.Path(config.plans.root).expanduser() if config.plans.root else None,
        remote_hosts=config.plans.remote_hosts,
    )
    sessions = await serve_sessions.create_context_async(
        remote_hosts=config.sessions.remote_hosts,
    )
    return create_app(private_notes, config, state, plans_context=plans, sessions_context=sessions, agent_listing=agent_listing)


def create_app(
    private_notes: pathlib.Path,
    config: serve_config.ServeConfig,
    state: serve_state.ServeState,
    *,
    operations: _wi_operations.Operations | None = None,
    worker_limit: int = 4,
    read_worker_limit: int = 4,
    plans_context: serve_plans.PlansContext | None = None,
    sessions_context: serve_sessions.SessionsContext | None = None,
    timing_log_path: pathlib.Path | None = None,
    agent_listing: agent_routes.AgentListing | None = None,
) -> quart.Quart:
    app = quart.Quart(__name__)
    app.json = JsonProvider(app)
    app.request_class = _wi_routes.UploadRequest  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    app.secret_key = pytilpack.secrets.generate_secret_key(secret_key_path())
    app.config["SERVE_CONFIG"] = config
    app.config["SERVE_STATE"] = state
    timing_log = _timings.TimingLog(timing_log_path if timing_log_path is not None else _timings.default_log_path())
    runtime = _runtime.ServeRuntime(
        operations or _wi_operations.Operations(private_notes, index_cache_path=_entry_index.default_cache_path()),
        _runtime.BoundedWorkers(worker_limit),
        state,
        read_workers=_runtime.BoundedWorkers(read_worker_limit, read_only=True),
        timing_log=timing_log,
    )
    state.publish_listener = lambda event: _timings.record_event(timing_log, "sse-publish", event=event)

    if state.is_watching():
        state.change_listener = runtime.operations.track_index_changes()
    _timings.register(app, timing_log)
    plans = plans_context if plans_context is not None else _plans_context(config)
    sessions = sessions_context if sessions_context is not None else _sessions_context(config)
    app.config["PLANS_CONTEXT"] = plans
    app.config["SESSIONS_CONTEXT"] = sessions
    _shell_routes.register_error_handlers(app)
    _shell_routes.register_shell_routes(app)
    _wi_routes.register_wi_routes(app, runtime, plans)
    _shell_routes.register_plan_routes(app, plans)
    _shell_routes.register_session_routes(app, sessions, plans)
    _shell_routes.register_update_routes(app, plans, sessions)
    agent_routes.register_agent_routes(app, sessions, agent_listing)
    process_loop_transcript.register(app, sessions, runtime.operations.private_notes)
    process_loop_status.register(app, runtime.operations, sessions)
    process_loop_drain.register(app, sessions)
    process_loop_glatasks.register(app, sessions)
    settings_routes.register_settings_routes(app, config, runtime.synchronize_after_save)
    glatasks_routes.register(app)
    entra_routes.register(app, runtime.operations, state.stop_requested)
    usage_routes.register_usage_routes(app)
    web_push.register(
        app,
        runtime.operations.notification_entries,
        lambda: state.publish("web-push"),
    )
    writes = write_replay.WriteReplay(app.asgi_app)
    parts = request_parts.RequestParts(writes, lambda: _wi_routes.upload_body_limit(app.config["MAX_CONTENT_LENGTH"]))
    gate = auth.Gate(parts, plans.hostname)
    auth.register(app, gate)
    app.asgi_app = auth.SiteGuard(gate)  # type: ignore[method-assign,assignment]  # ty: ignore[invalid-assignment]
    _runtime.register_lifecycle(app, runtime, plans, sessions)

    plans.state.stop_requested = state.stop_requested
    sessions.state.stop_requested = state.stop_requested
    if config.encrypted_transport:
        app.asgi_app = _runtime.respond_before_encryption(app.asgi_app, state.shutdown_requested)  # type: ignore[method-assign]
    transport = pytilpack.quart.EncryptedTransport(
        app,
        exclude_paths=[versions.IDENTITY_PATH, glatasks_routes.CALLBACK_PATH, entra_routes.CALLBACK_PATH],
        service_worker_script_file=web_push.WORKER_SCRIPT if config.encrypted_transport else None,
        uninstall=not config.encrypted_transport,
    )
    body_limit = transport.get_max_body_size
    transport.get_max_body_size = lambda: _wi_routes.upload_body_limit(body_limit() if body_limit is not None else None)
    app.asgi_app = transport  # type: ignore[method-assign,assignment]
    if config.encrypted_transport:
        app.asgi_app = _runtime.prepend_script(  # type: ignore[method-assign]
            transport, "/__transport/sw.js", web_push.SHELL_WORKER_SCRIPT
        )
    app.asgi_app = _runtime.ShutdownAwareAsgi(  # type: ignore[method-assign,assignment]  # ty: ignore[invalid-assignment]
        auth.SiteGuard(pytilpack.quart.ProxyFix(app, x_host=1)), state.shutdown_requested
    )
    return app


def register_version_routes(
    app: quart.Quart, repo: pathlib.Path, running: versions.RunningCode, *, agents_version: versions.AgentsVersion | None = None
) -> None:

    @app.get(versions.IDENTITY_PATH)
    async def identity() -> quart.Response:
        return _shell_routes.json_no_store(dataclasses.asdict(await asyncio.to_thread(running.identity)))

    def checks_for_runtime() -> list[versions.VersionCheck]:
        published, branch = versions.latest_publication(repo)
        identity = running.identity()
        checks = versions.check_versions(
            repo,
            published,
            published_branch=branch,
            serve_revision=identity.revision,
            serve_version=identity.version,
            include_serve=True,
            agents=agents_version() if agents_version else (False, None),
        )
        return [check for check in checks if check.status != "match"]

    @app.get("/api/runtime-versions")
    async def runtime_versions() -> quart.Response:
        checks = await remote_reads.run(app, checks_for_runtime)
        if quart.request.args.get("view") == "browser":
            return _shell_routes.json_no_store(
                [{"service": check.service, "status": check.status, "detail": check.message()} for check in checks]
            )
        return _shell_routes.json_no_store([check.message() for check in checks])
