import json
import os
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.serve.browser_support_test import (  # noqa: F401  # pylint: disable=unused-import
    _browser_app,
    _browser_fixture,
    _serve,
)
from agent_toolkit._common import state_paths
from agent_toolkit._common.process_identity import ProcessIdentity

pytestmark = [pytest.mark.browser]

_SESSIONS = (
    "33333333-0000-4000-8000-000000000001",
    "33333333-0000-4000-8000-000000000002",
    "33333333-0000-4000-8000-000000000003",
)
_PER_GENERATION = 130


def _write_orchestrators(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, running: bool) -> list[str]:
    """3世代の統括の記録（各世代130往復）を作り、全発話を古い順に返す。  pyfltr: allow-comment"""
    state_root = tmp_path / "state" / "agent-toolkit"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    supervisor = state_root / "process-loop" / "supervisor"
    supervisor.mkdir(parents=True)
    texts: list[str] = []
    history = []
    for generation, session_id in enumerate(_SESSIONS, 1):
        history.append({"generation": generation, "session_id": session_id, "started_at": 0, "reason": "起動"})
        lines = []
        for index in range(_PER_GENERATION):
            wake, answer = f"世代{generation}の伝言{index}", f"世代{generation}の応答{index}"
            texts += [wake, answer]
            lines.append({"type": "user", "timestamp": "2026-12-06T00:00:00Z", "message": {"content": wake}})
            lines.append(
                {
                    "type": "assistant",
                    "timestamp": "2026-12-06T00:00:01Z",
                    "message": {"content": [{"type": "tool_use", "id": f"t{index}", "name": "Bash", "input": {}}]},
                }
            )
            lines.append(
                {
                    "type": "assistant",
                    "timestamp": "2026-12-06T00:00:02Z",
                    "message": {"content": [{"type": "text", "text": answer}]},
                }
            )
        record = tmp_path / "claude" / "projects" / "-orchestrator" / f"{session_id}.jsonl"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    (supervisor / "state.json").write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrators": history}, ensure_ascii=False), encoding="utf-8"
    )
    if running:
        identity = ProcessIdentity.of(os.getpid())
        assert identity is not None
        (supervisor / "runner.json").write_text(json.dumps({"pid": os.getpid(), "process": identity.payload()}))
    return texts


def _app(tmp_path: pathlib.Path) -> object:
    plans = tmp_path / "plans"
    plans.mkdir()
    return _browser_app(tmp_path, plans)


@pytest.mark.cpu_limit(1.0, reason="数百件の発話を実ブラウザーで描画し、上へのスクロールで3世代を読み足す")
@pytest.mark.asyncio(loop_scope="session")
async def test_transcript_opens_at_newest_and_loads_older_pages_upward(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=True)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        events = page.locator("#process-loop-transcript > .event")
        newest = events.filter(has_text=texts[-1])
        await expect(newest).to_be_in_viewport()
        assert await events.count() < len(texts)
        await expect(page.locator("#process-loop-stopped")).to_be_hidden()
        await expect(page.locator(".screen:not([hidden]) nav.app-nav a[aria-current='page']")).to_have_text("統括")

        anchor = events.first
        anchor_text = await anchor.locator(".markdown-body, pre").first.inner_text()
        top_before = await anchor.evaluate("element => element.getBoundingClientRect().top")
        loaded = await events.count()
        await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
        await expect(events).not_to_have_count(loaded)
        same = events.filter(has_text=anchor_text).first
        top_after = await same.evaluate("element => element.getBoundingClientRect().top")
        assert abs(top_after - top_before) > 0
        assert await page.locator("#process-loop-app").evaluate("element => element.scrollTop") > 0

        for _ in range(10):
            if await events.count() == len(texts):
                break
            await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
            await page.wait_for_timeout(100)
        assert await events.locator(".markdown-body, pre").all_inner_texts() == texts


@pytest.mark.asyncio(loop_scope="session")
async def test_new_utterances_appear_while_screen_is_open(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    record = tmp_path / "claude" / "projects" / "-orchestrator" / f"{_SESSIONS[-1]}.jsonl"
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        events = page.locator("#process-loop-transcript > .event")
        await expect(events.last).to_contain_text(f"世代3の応答{_PER_GENERATION - 1}")
        with record.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "後から足した応答"}]}},
                    ensure_ascii=False,
                )
                + "\n"
            )
        await page.clock.fast_forward(11_000)
        await expect(events.last).to_contain_text("後から足した応答")
        await expect(events.last).to_be_in_viewport()


@pytest.mark.cpu_limit(1.0, reason="空の表示から数百件の発話を読み、上へのスクロールで先頭まで読み足す")
@pytest.mark.asyncio(loop_scope="session")
async def test_utterances_arriving_after_an_empty_screen_can_be_read_to_the_first(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=True)
    state = tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor" / "state.json"
    saved = state.read_text(encoding="utf-8")
    state.unlink()
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await expect(page.locator("#process-loop-transcript")).to_contain_text("統括の発話はまだありません。")
        state.write_text(saved, encoding="utf-8")
        await page.clock.fast_forward(11_000)
        events = page.locator("#process-loop-transcript > .event")
        await expect(events.last).to_contain_text(texts[-1])
        for _ in range(20):
            if await events.count() == len(texts):
                break
            await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
            await page.wait_for_timeout(100)
        assert await events.locator(".markdown-body, pre").all_inner_texts() == texts


@pytest.mark.asyncio(loop_scope="session")
async def test_stopped_supervisor_shows_start_command(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/")
        await page.locator("nav.app-nav").get_by_role("link", name="統括").click()
        assert page.url == f"http://127.0.0.1:{port}/process-loop"
        await expect(page.locator("#process-loop-transcript > .event").filter(has_text=texts[-1])).to_be_in_viewport()
        stopped = page.locator("#process-loop-stopped")
        await expect(stopped).to_be_visible()
        await expect(stopped.locator("code")).to_have_text("atk wi process-loop run")
        assert await page.title() == "統括 - atk serve"


@pytest.mark.asyncio(loop_scope="session")
async def test_automated_rows_are_closed_on_load_and_refresh(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    record = tmp_path / "claude" / "projects" / "-orchestrator" / f"{_SESSIONS[-1]}.jsonl"

    def append(text: str) -> None:
        with record.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "user", "message": {"content": text}}, ensure_ascii=False) + "\n")

    append("<system-reminder>フックの本文</system-reminder>")
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        transcript = page.locator("#process-loop-transcript")
        hook = transcript.locator(".kind-injected").filter(has_text="フックの本文")
        await expect(hook.locator("pre")).to_be_hidden()
        await expect(transcript.locator(".kind-assistant").last.locator(".event-markdown")).to_be_visible()
        await hook.locator("summary").click()
        await expect(hook.locator("pre")).to_be_visible()
        append("[監督から 00:05]\n伝言の本文")
        await page.clock.fast_forward(11_000)
        wake = transcript.locator(".kind-injected").filter(has_text="伝言の本文")
        await expect(wake).to_be_attached()
        await expect(wake.locator("pre")).to_be_hidden()
        await wake.locator("summary").click()
        await expect(wake.locator("pre")).to_be_visible()
