"""スーパーバイザーが使う、古い管理サービスの領域と、起こしの配送の記録。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib

import pytest

from agent_toolkit._agents_server import delivery_records, legacy_service
from agent_toolkit._atk.loop import children, runner, supervisor_records
from agent_toolkit._common import (
    runtime_environment,
    service_distribution,
)


@pytest.fixture(name="home")
def _home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    home = tmp_path / "home"
    for name in ("HOME", "USERPROFILE", "XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv(service_distribution.SCOPE_ENV, raising=False)
    monkeypatch.setattr(children, "_service_scope", None)
    server = children.AgentsServer(
        journal=lambda root: [],
        delivery=lambda root, session, ident: None,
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


def test_wake_checks_the_existing_receipt_without_sending_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "agents-server" / "root" / "deliveries" / "orch.json"
    path.parent.mkdir(parents=True)
    marks = {
        "reserved": "reserved",
        "unconfirmed": "unconfirmed",
        "mine": "accepted",
        "before-send": {"mark": "not_delivered", "stage": "before_send", "reason": "渡していない"},
    }
    path.write_text(json.dumps(marks), encoding="utf-8")

    def delivery(root: str, session: str, ident: str) -> dict[str, str] | None:
        return delivery_records.receipt(root, session, ident, tmp_path)

    server = children.AgentsServer(
        journal=lambda _: [],
        delivery=delivery,
        backlog=lambda _root, _writer: (),
    )
    monkeypatch.setattr(runner.children, "atk", lambda *_args, **_kwargs: pytest.fail("照会から送信しない"))
    ops = runner.AgentsOperations(tmp_path)
    ops.supervisor_id = "root"
    with children.bind_agents_server(server):
        assert ops.wake_status("orch", "mine") == supervisor_records.WakeResult.ACCEPTED
        assert ops.wake_status("orch", "before-send") == supervisor_records.WakeResult.RETRY
        for session, ident in (("other", "mine"), ("orch", "unknown"), ("orch", "reserved"), ("orch", "unconfirmed")):
            assert ops.wake_status(session, ident) == supervisor_records.WakeResult.UNCONFIRMED
        path.write_text("壊れたJSON", encoding="utf-8")
        assert ops.wake_status("orch", "mine") == supervisor_records.WakeResult.UNCONFIRMED
