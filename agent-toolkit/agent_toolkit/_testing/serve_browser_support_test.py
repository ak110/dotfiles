import asyncio
from pathlib import Path
from typing import Any, cast

import playwright.async_api
import pytest

from agent_toolkit._atk import status_resources
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import process_loop_status, wi_operations
from agent_toolkit._testing import serve_browser_manual, serve_browser_support
from agent_toolkit._testing.serve_browser_support import _browser_app, _isolate_screen_server, _serve


@pytest.mark.parametrize("manual", [False, True])
def test_browser_isolation_supplies_both_pressure_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool) -> None:
    monkeypatch.setattr(status_resources, "load_pressure", lambda: pytest.fail("ホストの負荷を読んだ"))
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: pytest.fail("ホストの検証枠を読んだ"))
    monkeypatch.setattr(process_loop_status, "_history", lambda *_args, **_kwargs: ({}, {}))
    monkeypatch.setattr(process_loop_status, "_usage", lambda _now: {"Claude": None, "Codex": None})
    if manual:
        serve_browser_manual._seed_manual_fixture_states(tmp_path, monkeypatch)
    else:
        _isolate_screen_server(tmp_path, monkeypatch)

    def collect() -> dict[str, Any]:
        return process_loop_status.collect(wi_operations.Operations(tmp_path), tmp_path / "supervisor", 1_796_640_000, None)

    data = collect()
    assert data["load"] == (0.25, 8) and data["pressure"] == (4, 0, 0.0)
    assert data["actions"]["検証枠の飽和"] is False
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: (4, 1, 900.0))
    assert collect()["actions"]["検証枠の飽和"] is True


@pytest.mark.parametrize("blocked", ["home", "state", "plan", "index", "remote"])
def test_browser_app_rejects_nonisolated_inputs_before_context_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    outside = tmp_path.parent / "outside-browser"
    _isolate_screen_server(tmp_path, monkeypatch)
    options: dict[str, Any] = {}
    plans = tmp_path / "plans"
    if blocked == "home":
        monkeypatch.setenv("HOME", str(outside))
        monkeypatch.setenv("USERPROFILE", str(outside))
    elif blocked == "state":
        options["state_dir"] = outside
    elif blocked == "plan":
        plans = outside
    elif blocked == "index":
        _isolate_screen_server(outside, monkeypatch)
    else:
        options["remote_hosts"] = ("unreachable.invalid",)
    monkeypatch.setattr(serve_plans, "create_context", lambda **_kwargs: pytest.fail("計画の初期化より先に拒否する"))
    with pytest.raises(ValueError, match="ブラウザー検証"):
        _browser_app(tmp_path, plans, **options)


@pytest.mark.asyncio
async def test_serve_stops_server_when_browser_context_close_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """ブラウザーの終了失敗でも、サーバーの終了待機まで完遂する。"""
    stopped = asyncio.Event()

    class Context:
        """終了だけを失敗させるブラウザーコンテキスト。"""

        async def grant_permissions(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def new_page(self) -> Any:
            return object()

        async def close(self) -> None:
            raise RuntimeError("context close failed")

    class Browser:
        async def new_context(self, **_kwargs: Any) -> Any:
            return Context()

    class App:
        async def run_task(self, *_args: Any, shutdown_trigger: Any, **_kwargs: Any) -> None:
            try:
                await shutdown_trigger()
            finally:
                stopped.set()

    async def ready(_port: int) -> None:
        pass

    monkeypatch.setattr(serve_browser_support, "_wait_for_server", ready)
    with pytest.raises(RuntimeError, match="context close failed"):
        async with _serve(App(), cast(playwright.async_api.Browser, Browser())):
            pass
    assert stopped.is_set()
