from __future__ import annotations

import functools
import json
import os
import pathlib
import sqlite3
import time
from collections.abc import Generator, Mapping
from typing import Any, override

import pytest

from agent_toolkit._agents_server import logging_config, shared_layout, state
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._common import process_identity, session_activity, state_paths
from agent_toolkit._testing import agents_wait_support, service_lifetime
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules


@pytest.fixture
def session_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    identity = process_identity.ProcessIdentity.of(os.getpid())
    assert identity is not None
    session_activity.record_activity(
        {"session_id": "root-session", "hook_event_name": "SessionStart"},
        process=session_activity.HostProcess("claude", identity),
        state_root=tmp_path,
    )
    directory = shared_layout.status_directory("root-session", tmp_path)
    directory.mkdir(parents=True)
    (directory / "root.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": [
                    {
                        "session_id": "session-1",
                        "status": "running",
                        "cwd": "/worktree",
                        "prompt": "調査せよ",
                        "label": "調査レーン",
                        "model_type": "execute",
                        "launch_kind": "delegate",
                        "engine": "codex",
                        "model": "model",
                        "effort": "medium",
                        "progress": "進捗",
                        "last_action": "Bash: git status",
                        "created_at": "2026-09-12T00:00:00+00:00",
                        "future_internal": "内部診断",
                        "started_at": "2026-09-13T00:00:00+00:00",
                        "updated_at": "2026-09-13T00:01:00+00:00",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return directory


@pytest.fixture(name="diagnostic_log")
def _diagnostic_log(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    return logging_config.configure_logging()


@pytest.fixture(name="codex_stable_plugin_roots")
def _isolate_stable_plugin_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(plugin_roots, "_stable_plugin_roots", {})
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "managed-temp-state")
    monkeypatch.setenv("TMPDIR", str(tmp_path / "managed-temp"))
    (tmp_path / "managed-temp").mkdir()


@pytest.fixture(name="provider_environment")
def _configure_provider_environment(monkeypatch):
    # codex_provider_supportはmcp_toolsを経てMCPライブラリの`logging.basicConfig`を呼ぶため、pytestのログ機能がルートロ
    # ガーを準備する前に読むと、全試験の出力へDEBUGログが混ざる。
    # 使う時点で読む。 pyfltr: allow-comment(外部制約)
    from agent_toolkit._testing.codex_provider_support import set_connections

    set_connections(monkeypatch, "subscription,payg")
    monkeypatch.setenv("TEST_PROVIDER_KEY", "isolated-fake-api-key")
    monkeypatch.delenv("UNSET_PROVIDER_KEY", raising=False)


_wait_environment = agents_wait_support._wait_environment


@pytest.fixture
def _restore_session_listeners() -> Generator[None]:
    touch_listeners = set(state._TOUCH_LISTENERS)
    touch_owners = dict(state._TOUCH_OWNERS)
    terminal_listeners = set(state._TERMINAL_LISTENERS)
    yield
    state._TOUCH_LISTENERS.clear()
    state._TOUCH_LISTENERS.update(touch_listeners)
    state._TOUCH_OWNERS.clear()
    state._TOUCH_OWNERS.update(touch_owners)
    state._TERMINAL_LISTENERS.clear()
    state._TERMINAL_LISTENERS.update(terminal_listeners)


synced_connect = sqlite3.connect


class _UnsyncedConnection(sqlite3.Connection):
    """製品が選ぶ同期の設定を無視して、ディスクへの同期を待たない接続。

    同期はOSの停止から守るもので、プロセスの停止や別の接続からの読み取りは、同期しなくても同じ結果になる。
    ディスクの混んだホストでは、同期だけで試験が時間切れになる。 pyfltr: allow-comment(判断の理由)
    """

    _sync_disabled = False

    @override
    def execute(self, sql: str, *parameters: Any) -> sqlite3.Cursor:
        if not self._sync_disabled and not self.in_transaction:
            super().execute("PRAGMA synchronous=OFF")
            self._sync_disabled = True
        if sql.startswith("PRAGMA synchronous="):
            sql = "PRAGMA synchronous=OFF"
        return super().execute(sql, *parameters)


def skip_database_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqlite3, "connect", functools.partial(synced_connect, factory=_UnsyncedConnection))


def supply_backend_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._atk import billing_connection
    from agent_toolkit._testing.config_support import zero_credit_cap

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-subscription")
    read_profile = billing_connection.profile_for_launch

    def profile(engine: str) -> Mapping[str, object]:
        observed = read_profile(engine)
        if engine != "codex" or observed:
            return observed
        return {
            "account": "fixture",
            "billing_account": "fixture",
            "billing_observed_at": time.time(),
            "individual_limit": zero_credit_cap(),
        }

    monkeypatch.setattr(billing_connection, "profile_for_launch", profile)


@pytest.fixture
def recovered_previous_generations(
    tmp_path: pathlib.Path, agents_server_isolation: None, _owner_session_environment: None
) -> Generator[None]:
    del agents_server_isolation, _owner_session_environment
    with service_lifetime.guard(tmp_path / "state"):
        yield
