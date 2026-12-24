"""スーパーバイザーが使う、古い管理サービスの領域と、担当のDBの伝言の行。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
from collections.abc import Callable

import pytest

from agent_toolkit._agents_server import legacy_service, runner_client, steward
from agent_toolkit._atk.loop import children, runner, supervisor, supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, Crash, FakeOps, _ids
from agent_toolkit._common import agents_db, runtime_environment, service_distribution


@pytest.fixture(name="home")
def _home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    home = tmp_path / "home"
    for name in ("HOME", "USERPROFILE", "XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv(service_distribution.SCOPE_ENV, raising=False)
    monkeypatch.setattr(children, "_service_scope", None)
    server = children.AgentsServer(
        journal=lambda root: [],
        deliver=lambda root, session, ident, text: "gone",
        backlog=lambda _root, _writer: (),
    )
    monkeypatch.setattr(children, "_server", server)
    return home


def _child_directory(loop: runner._Loop) -> pathlib.Path:
    """子のatkが、古い管理サービスと起動の受付の記録を探す領域。  pyfltr: allow-comment"""
    environment = children.environment(loop.supervisor.supervisor_id)
    return legacy_service.directory(runtime_environment.CallerContext(environment, pathlib.Path.cwd()))


def test_a_recorded_scope_is_kept_and_a_new_supervisor_uses_the_normal_scope(
    tmp_path: pathlib.Path, home: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """前の版のスーパーバイザーが隔離した領域で始めた担当を、更新の後も同じ領域で見つける。  pyfltr: allow-comment"""
    del home
    normal = service_distribution.normal_namespace(runtime_environment.CallerContext(os.environ, tmp_path))
    loop = runner._Loop(tmp_path / "new", launched_code=False)
    assert loop.supervisor.state.service_scope is None
    assert _child_directory(loop) == normal

    scope = f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{tmp_path / 'worktree'}"
    state = supervisor_records.State(supervisor_id="supervisor", service_scope=scope)
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "state.json").write_text(json.dumps(dataclasses.asdict(state)), encoding="utf-8")
    monkeypatch.setattr(children, "_service_scope", None)
    loop = runner._Loop(tmp_path / "old", launched_code=False)
    assert _child_directory(loop) == service_distribution.scoped_namespace(normal, scope)


_ORCHESTRATOR = "a2-orchestrator"


@pytest.mark.usefixtures("home", "agents_server_isolation")
@pytest.mark.parametrize("killed", ["before_saving", "after_saving", "after_the_turn_started"])
def test_a_message_is_handed_over_once_when_the_supervisor_is_killed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, killed: str
) -> None:
    """伝言を実際のDBへ足す前後と、担当が受け取った後にスーパーバイザーが落ちても、担当へ1回だけ渡る。  pyfltr: allow-comment"""
    monkeypatch.setattr(runner_client, "_spawn_runner", lambda *_args: None)
    monkeypatch.setattr(steward, "ensure", lambda: None)
    fake = FakeOps(tmp_path)
    directory = tmp_path / "supervisor"
    first = supervisor.Supervisor(directory, fake)
    first.state.orchestrator = _ORCHESTRATOR
    fake.status[_ORCHESTRATOR] = "completed"
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=_ORCHESTRATOR,
            owner_root=first.supervisor_id,
            owner_writer="root.json",
            launcher=first.supervisor_id,
            parent_id=None,
            cwd=str(tmp_path),
            caller={},
            plugin_root=str(tmp_path),
            launch={},
            row={"turn_seq": 1, "status": "completed", "label": "l", "finalized_at": "t", "prompt": "", "engine": "claude"},
        )
        agents_db.answer(connection, agents_db.opening_request(connection, _ORCHESTRATOR) or 0, {"session_id": _ORCHESTRATOR})
        agents_db.update(connection, _ORCHESTRATOR, state="done", conv_id="conversation-1")

    def requests() -> list[tuple[int, str]]:
        with agents_db.connect() as connection:
            rows = connection.execute("SELECT id, body FROM messages WHERE kind='send'").fetchall()
        return [(row["id"], json.loads(row["body"])["prompt"]) for row in rows]

    def hand_over() -> None:
        with agents_db.connect() as connection:
            agents_db.take(connection, requests()[0][0], "run")
            agents_db.answer(connection, requests()[0][0], {"delivery": "reply_started"})

    def deliver(root: str, session: str, ident: str, text: str | None) -> str:
        if killed == "before_saving" and not requests():
            raise Crash
        caller = runtime_environment.CallerContext(children.environment(root), tmp_path)
        runner_client.deliver(session, ident, text, caller)
        if killed == "after_the_turn_started":
            hand_over()
        raise Crash

    operations = runner.AgentsOperations(directory)
    operations.supervisor_id = first.supervisor_id
    monkeypatch.setattr(fake, "deliver", operations.deliver)
    fake.end("worker")

    def server(call: Callable[[str, str, str, str | None], str]) -> children.AgentsServer:
        return children.AgentsServer(journal=lambda _: [], deliver=call, backlog=lambda _root, _writer: ())

    with children.bind_agents_server(server(deliver)), pytest.raises(Crash):
        first.step(NOW + 10, "gen-1")

    again = supervisor.Supervisor(directory, fake)
    ordinary = server(
        lambda root, session, ident, text: runner_client.deliver(
            session, ident, text, runtime_environment.CallerContext(children.environment(root), tmp_path)
        )
    )
    with children.bind_agents_server(ordinary):
        again.step(NOW + 20, "gen-1")
        assert bool(again.state.wake_attempts) == (killed != "after_the_turn_started")
        if killed != "after_the_turn_started":
            hand_over()
        again.step(NOW + 30, "gen-1")
        again.step(NOW + 40, "gen-1")
    ((_, prompt),) = requests()
    assert _ids(prompt) == ["end-1"]
    assert not again.state.pending and not again.state.wake_attempts and not fake.stopped
