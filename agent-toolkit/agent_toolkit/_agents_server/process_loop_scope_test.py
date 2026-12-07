"""スーパーバイザーがコードの位置を移っても、会話の状態を持つagents_serverの管理領域を使い続けること。  pyfltr: allow-comment

2026-12-07 19:29のeuryaleでは、作業ツリー（公開前の配布物で隔離領域）から公開中の配布物（通常領域）へ起動し直した後、
子のatkが通常領域の管理サービスへつながり、隔離領域の管理サービスが持つ同じ会話の状態に触れられず止まった。
"""

# pylint: disable=protected-access

from __future__ import annotations

import pathlib
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult

from agent_toolkit._agents_server import service, service_transport, service_wire
from agent_toolkit._atk.loop import children, runner
from agent_toolkit._common import delegated_session, runtime_environment, service_distribution

_REAL_ROOT = children.PLUGIN_ROOT


@pytest.fixture(name="home")
def _home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    home = tmp_path / "home"
    for name in ("HOME", "USERPROFILE", "XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(home))
    for name in (service_distribution.SCOPE_ENV, service_distribution.UPDATE_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(children, "_service_scope", None)
    server = children.AgentsServer(
        ensure=lambda caller: None,
        journal=lambda root: [],
        scope=lambda caller: service_transport.current_scope(caller, children.PLUGIN_ROOT),
    )
    monkeypatch.setattr(children, "_server", server)
    return home


def _distribution(tmp_path: pathlib.Path, name: str) -> pathlib.Path:
    root = tmp_path / name
    (root / "agent_toolkit").mkdir(parents=True)
    (root / "agent_toolkit" / "atk.py").write_text(f"# {name}\n", encoding="utf-8")
    # pyfltr: allow-comment 子の環境（`plugin_environment.direct_environment`）は依存の固定内容から依存環境を選ぶ。
    (root / "scripts").mkdir()
    lock = _REAL_ROOT / "scripts" / "launch.py.lock"
    (root / "scripts" / "launch.py.lock").write_bytes(lock.read_bytes())
    return root


def _child_caller(session_id: str) -> runtime_environment.CallerContext:
    """子のatk（`tool_commands._caller`）が管理サービスへ渡す呼出元。配布物は子のコードのroot。  pyfltr: allow-comment"""
    caller = runtime_environment.CallerContext(children.environment(session_id), pathlib.Path.cwd())
    return service_transport.plugin_caller(caller, children.PLUGIN_ROOT)


def _normal(home: pathlib.Path) -> pathlib.Path:
    environment = {"HOME": str(home), "XDG_STATE_HOME": str(home), service_distribution.UPDATE_ENV: "1"}
    return service_transport.namespace(runtime_environment.CallerContext(environment, home))


def _start_loop(directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, root: pathlib.Path) -> runner._Loop:
    """起動し直しを表す。コードのrootを`root`にし、プロセスの中の固定を消して`_Loop`を作る。  pyfltr: allow-comment"""
    monkeypatch.setattr(children, "PLUGIN_ROOT", root)
    monkeypatch.setattr(children, "_service_scope", None)
    return runner._Loop(directory, launched_code=False)


async def _start_orchestrator(caller: runtime_environment.CallerContext, directory: pathlib.Path) -> dict[str, Any]:
    """`directory`の管理サービスへオーケストレーターの起動（`start`）を転送し、応答を返す。  pyfltr: allow-comment"""
    peer = SimpleNamespace(call=AsyncMock())
    start = AsyncMock(return_value=CallToolResult(content=[]))
    cleanup = SimpleNamespace(call=None, transfer=None, events=None, acknowledge=None, release=None, discard=None)
    await service._rpc(
        cast(Any, peer),
        service_wire.rpc_request(
            "public_call",
            {
                "parent": "supervisor",
                "caller": {"environment": dict(caller.environment), "cwd": str(caller.cwd), "connection_id": "child"},
                "params": {"name": "start", "arguments": {"cwd": str(caller.cwd)}},
            },
        ),
        cast(Any, cleanup),
        cast(Any, None),
        cast(Any, None),
        cast(Any, SimpleNamespace(directory=directory, call_tool=start, recover_owner=AsyncMock())),
    )
    return cast(dict[str, Any], peer.call.await_args.args[1])


@pytest.mark.asyncio
async def test_moving_from_the_worktree_to_the_published_distribution_keeps_the_isolated_scope(
    tmp_path: pathlib.Path, home: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _distribution(tmp_path, "worktree")
    published = _distribution(tmp_path, "published")
    normal = _normal(home)
    normal.mkdir(parents=True)
    service_distribution.publish(normal, service_distribution.identity(published))
    directory = tmp_path / "supervisor"

    first = _start_loop(directory, monkeypatch, worktree)
    isolated = service_transport.namespace(_child_caller(first.supervisor.supervisor_id))
    assert isolated != normal, "公開前の作業ツリーで動く間は隔離領域を使う"
    assert first.supervisor.state.service_scope == service_distribution.isolated_scope(normal, worktree)

    # pyfltr: allow-comment 修正前の決まり方: 公開中の配布物へ移ると子は通常領域へつながり、隔離領域の状態に触れられない。
    monkeypatch.setattr(children, "PLUGIN_ROOT", published)
    monkeypatch.setattr(children, "_service_scope", None)
    assert service_transport.namespace(_child_caller(first.supervisor.supervisor_id)) == normal

    restarted = _start_loop(directory, monkeypatch, published)
    assert restarted.supervisor.supervisor_id == first.supervisor.supervisor_id
    caller = _child_caller(restarted.supervisor.supervisor_id)
    assert service_transport.namespace(caller) == isolated
    assert caller.environment[delegated_session.CALLER_PLUGIN_ROOT_ENV] == str(published)
    response = await _start_orchestrator(caller, isolated)
    assert "error" not in response, "会話の状態を持つ隔離領域の管理サービスがオーケストレーターの起動を受け付ける"


def test_a_supervisor_recorded_in_the_normal_scope_stays_there_on_unpublished_code(
    tmp_path: pathlib.Path, home: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    published = _distribution(tmp_path, "published")
    unpublished = _distribution(tmp_path, "unpublished")
    normal = _normal(home)
    normal.mkdir(parents=True)
    service_distribution.publish(normal, service_distribution.identity(published))
    directory = tmp_path / "supervisor"

    first = _start_loop(directory, monkeypatch, published)
    assert first.supervisor.state.service_scope == service_distribution.NORMAL_SCOPE
    restarted = _start_loop(directory, monkeypatch, unpublished)
    assert service_transport.namespace(_child_caller(restarted.supervisor.supervisor_id)) == normal


def test_an_inherited_scope_is_recorded_and_kept_after_it_is_removed(
    tmp_path: pathlib.Path, home: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """euryaleの一時回避（unitの`Environment=`で領域を固定）が有効な間に起動したら、その領域を記録する。  pyfltr: allow-comment

    回避を外した後もその領域を使う。
    """
    published = _distribution(tmp_path, "published")
    normal = _normal(home)
    normal.mkdir(parents=True)
    service_distribution.publish(normal, service_distribution.identity(published))
    pinned = f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{tmp_path / 'worktree'}"
    directory = tmp_path / "supervisor"

    monkeypatch.setenv(service_distribution.SCOPE_ENV, pinned)
    first = _start_loop(directory, monkeypatch, published)
    assert first.supervisor.state.service_scope == pinned
    monkeypatch.delenv(service_distribution.SCOPE_ENV)
    restarted = _start_loop(directory, monkeypatch, published)
    assert children.environment(restarted.supervisor.supervisor_id)[service_distribution.SCOPE_ENV] == pinned
    assert service_transport.namespace(_child_caller(restarted.supervisor.supervisor_id)) == (
        service_distribution.scoped_namespace(normal, pinned)
    )
