import functools
import pathlib
import subprocess
import typing

import pytest
import quart
import requests

from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._atk.serve import retained, settings_routes, usage_routes
from agent_toolkit._atk.serve_config import ServeConfig
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import network_retry, payg_budget, state_paths, usage_observation, usage_settings
from agent_toolkit._testing import isolation


def _broken_number(*_args: object, **_kwargs: object) -> typing.NoReturn:
    raise TypeError("数でない値")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "host", "expected"),
    [
        ("local-usage", "", ["Codex: ValueError: 応答の形が違う"]),
        (
            "budget",
            "",
            [f"ValueError: 上限を読めない。{engine}" for engine in payg_budget.ENGINES],
        ),
        ("rate", "", ["OSError: 為替レートを取得できません ← ConnectionError: 名前を解決できない"]),
        ("usage", "peer", ["TypeError: 数でない値（発生箇所: "]),
        ("settings", "peer", ["終了コード255: ssh: connect to host peer port 22: Connection timed out"]),
    ],
)
async def test_every_failure_shown_on_the_screen_leaves_its_cause_in_the_log_once(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
    host: str,
    expected: list[str],
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    isolation.allow_usage_refresh(monkeypatch)
    app = quart.Quart(__name__)
    usage_routes.register_usage_routes(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 28766))
    store = retained.for_app(app)
    sample = store.samples[kind, host] = retained.Sample()

    def unreadable_budget(*_args: object, **_kwargs: object) -> typing.NoReturn:
        raise ValueError("上限を読めない")

    def unresolved(*_args: object, **_kwargs: object) -> typing.NoReturn:
        raise requests.exceptions.ConnectionError("名前を解決できない")

    def unreachable(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, 255, b"", b"ssh: connect to host peer port 22: Connection timed out")

    state = {"refresh_failures": ["Codex: ValueError: 応答の形が違う"], "refresh_context": usage_settings.context_id()}
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_kwargs: state)
    monkeypatch.setattr(usage_routes.asyncio, "sleep", _no_wait)
    monkeypatch.setattr(config, "payg_budget_status", unreadable_budget)
    monkeypatch.setattr(requests.Session, "get", unresolved)
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ("peer",))
    retry = network_retry.retry_call
    monkeypatch.setattr(network_retry, "retry_call", functools.partial(retry, initial_delay=0.001))
    monkeypatch.setattr(config_access, "run_with_timeout", unreachable)
    if kind == "usage":
        monkeypatch.setattr(config_access, "remote_snapshot", _broken_number)
    caplog.set_level("INFO")
    for _ in range(3):
        await store.refresh(kind, host, sample)
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == len(expected), messages
    for message, cause in zip(messages, expected, strict=True):
        assert f"kind={kind} host={host or 'このホスト'}: " in message and cause in message
    if kind == "usage":
        assert "_broken_number" in messages[0]
        shown = (await (await app.test_client().get("/api/usage")).get_json())["remote_usage"]["peer"]
        assert shown == {"error": "数でない値"}


async def _no_wait(_seconds: float) -> None:
    return None
