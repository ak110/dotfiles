from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import pathlib
from collections.abc import Callable, Generator

from agent_toolkit._atk.wi import process_loop_control, process_loop_env
from agent_toolkit._common import (
    delegated_session,
    process_loop_migration,
    process_loop_session,
    runtime_environment,
    service_distribution,
    session_registry,
)
from agent_toolkit._common.next_action import ActionableError

_LaneInspector = Callable[[runtime_environment.CallerContext, tuple[str, ...]], tuple[str, ...]]
_lane_inspector: contextvars.ContextVar[_LaneInspector | None] = contextvars.ContextVar("legacy_lane_inspector", default=None)


@contextlib.contextmanager
def bind_lane_inspector(inspect: _LaneInspector) -> Generator[None]:
    token = _lane_inspector.set(inspect)
    try:
        yield
    finally:
        _lane_inspector.reset(token)


def _verify_legacy_lanes(
    migration: process_loop_migration.Migration, caller: runtime_environment.CallerContext, orchestrator: str
) -> tuple[str, ...]:
    state_root = pathlib.Path(migration.old_home) / "agent-toolkit"
    children = session_registry.delegation_children(state_root=state_root)
    lineage = process_loop_session.rotation_predecessors(migration.session, state_root=state_root) | {migration.session}
    candidates = tuple(sorted({child for parent in lineage for child in children.get(parent, ())}))
    if not candidates:
        return ()
    inspect = _lane_inspector.get()
    if inspect is None:
        raise process_loop_migration.LegacyInspectionError("旧領域の通常MCPを調べる処理が用意されていない")
    old = migration.legacy_caller(caller)
    host_key = "CODEX_THREAD_ID" if orchestrator == "codex" else "CLAUDE_CODE_SESSION_ID"
    old = dataclasses.replace(old, environment={**old.environment, host_key: migration.session})
    return inspect(old, candidates)


def prepare_launch(
    request: process_loop_control.ResumeRequest | None,
    env: dict[str, str],
    cwd: pathlib.Path,
    orchestrator: str,
) -> tuple[dict[str, str], str | None]:
    requested = request.migration_home if request is not None else None
    active = env.get(process_loop_migration.ACTIVE_HOME_ENV)
    if active is not None and requested is not None and requested != active:
        raise ValueError("同じ起動元で状態ホームを続けて移行できない。旧レーンの引き継ぎを終えてから新しい環境で起動する")
    destination = requested or active
    if destination is None:
        return env, None
    result = env.copy()
    result.pop(process_loop_migration.ACTIVE_HOME_ENV, None)
    if (
        orchestrator not in {"claude", "codex"}
        or env.get(service_distribution.SCOPE_ENV)
        or env.get(service_distribution.UPDATE_ENV) == "1"
        or delegated_session.is_delegated(env)
    ):
        raise ValueError("状態ホームの移行は、Claude CodeかCodexの通常の統括だけで使える")
    control_root = process_loop_session.control_root().resolve()
    source = str(control_root.parent)
    if source == destination:
        raise ValueError("移行先は現在の状態ホームと異なる場所を指定する")
    identity = result.get(process_loop_env.PROCESS_LOOP_SESSION_ID_ENV)
    if requested is not None and (request is None or identity is None or request.session_id != identity):
        raise ValueError("統括の会話IDと状態ホームの移行予約が一致しない")
    result[process_loop_session.CONTROL_ROOT_ENV] = str(control_root)
    result[process_loop_migration.state_home_key()] = destination
    result.pop(process_loop_migration.MIGRATION_ENV, None)
    service_distribution.prepare_process_loop_mcp_environment(result, cwd, root=pathlib.Path(__file__).resolve().parents[3])
    if not result.get(service_distribution.PROCESS_LOOP_MCP_ROOT_ENV):
        raise ActionableError(
            "移行先に通常接続の公開済み配布物がない。再開予約は保持します",
            next_action="正式な配布物を移行先の状態ホームへ反映してから、同じ起動元で巡回を再開する",
        )
    if identity is not None:
        migration = process_loop_migration.Migration(identity, env[process_loop_session.CLAIM_ENV], source, destination, ())
        try:
            lanes = _verify_legacy_lanes(migration, runtime_environment.CallerContext(env, cwd), orchestrator)
        except process_loop_migration.LegacyInspectionError as error:
            raise ActionableError(
                "移行前の通常接続でレーンを確認できない。再開予約は保持します",
                next_action="移行前の状態ホームで通常のMCP受付とレーンを確認してから再開する",
            ) from error
        dataclasses.replace(migration, lanes=lanes).install(result)
    return result, destination
