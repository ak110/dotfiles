import asyncio
import threading
from pathlib import Path
from typing import Any, cast

import hypercorn.asyncio
import playwright.async_api
import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk import status_resources
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._testing import browser_evidence, serve_browser_manual, serve_browser_support
from agent_toolkit._testing.serve_browser_support import _browser_app, _isolate_screen_server, _serve


@pytest.mark.parametrize("manual", [False, True])
def test_browser_isolation_supplies_both_pressure_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool) -> None:
    monkeypatch.setattr(status_resources, "load_pressure", lambda: pytest.fail("ホストの負荷を読んだ"))
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: pytest.fail("ホストの検証枠を読んだ"))
    if manual:
        serve_browser_manual._seed_manual_fixture_states(tmp_path, monkeypatch)
    else:
        _isolate_screen_server(tmp_path, monkeypatch)
    assert status_resources.load_pressure() == (0.25, 8)
    assert status_resources.queue_pressure(1_796_640_000) == (4, 0, 0.0)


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
    stopped = asyncio.Event()

    class Context:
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
        config = {"SERVE_CONFIG": config.ServeConfig("127.0.0.1", 28766)}  # noqa: RUF012
        extensions: dict[str, Any] = {}  # noqa: RUF012

    async def serve(*_args: Any, shutdown_trigger: Any) -> None:
        try:
            await shutdown_trigger()
        finally:
            stopped.set()

    async def ready(_port: int) -> None:
        pass

    monkeypatch.setattr(serve_browser_support, "_wait_for_server", ready)
    monkeypatch.setattr(hypercorn.asyncio, "serve", serve)
    with pytest.raises(RuntimeError, match="context close failed"):
        async with _serve(App(), cast(playwright.async_api.Browser, Browser())):
            pass
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_a_failure_names_the_viewport_it_happened_at() -> None:
    applied = []

    class Page:
        async def set_viewport_size(self, size: dict[str, int]) -> None:
            applied.append((size["width"], size["height"]))

    page = cast(playwright.async_api.Page, Page())
    with pytest.raises(AssertionError) as failure:
        for width in (1280, 390, 320):
            async with serve_browser_support._at_viewport(page, width, 800):
                assert width != 390
    assert applied == [(1280, 800), (390, 800)]
    assert failure.value.__notes__ == ["失敗した画面の大きさ: 390×800"]


@pytest.mark.asyncio
async def test_served_requests_record_when_the_body_left_and_what_was_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    monkeypatch.setattr(browser_evidence, "_SLOW_ANSWER_SECONDS", 0.0)
    browser_evidence._SERVED_REQUESTS.clear()
    release = threading.Event()

    def wait_for_release() -> None:
        release.wait()

    # ブラウザーを通さず、試験用のクライアントから要求を直接送る。 pyfltr: allow-comment(判断の理由)
    app = _browser_app(tmp_path, tmp_path / "plans", encrypted_transport=False)

    @app.get("/held")
    async def held() -> str:
        await asyncio.to_thread(wait_for_release)
        return "x"

    client = app.test_client()
    waiting = asyncio.create_task(client.get("/held"))
    try:
        while not browser_evidence._SERVED_REQUESTS:
            await asyncio.sleep(0)
        assert (await client.get("/static/login.js")).status_code == 200
        slow, fast = browser_evidence._SERVED_REQUESTS
        assert (slow["path"], slow["active"], "body_sent" in slow) == ("/held", [], False)
        assert (fast["path"], fast["active"]) == ("/static/login.js", ["/held"])
        assert fast["started"] <= fast["head_sent"] <= fast["body_sent"]
        while "in wait_for_release" not in (state := browser_evidence._server_state()):
            await asyncio.sleep(0)
        assert "held()" in state
        assert "record_served_requests.<locals>.recorded()" in slow["server_while_waiting"]
    finally:
        release.set()
    await waiting
    assert slow["body_sent"] >= fast["body_sent"]
