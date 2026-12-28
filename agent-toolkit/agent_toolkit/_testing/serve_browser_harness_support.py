import asyncio
import dataclasses
import functools
import json
import os
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import playwright.async_api
import pytest
import pytest_asyncio

from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import retained
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_support import (
    _browser_app,
    _BrowserHarness,
    _BrowserOperations,
    _hold_route,
    _isolate_screen_server,
    _observe_screen_requests,
    _pause_clock,
    _serve,
    _wait_screen_requests_consumed,
)
from agent_toolkit._testing.wi_bodies import AGENT_AWI_SECTIONS

_LONG_UNKNOWN_FRONTMATTER_KEY = "unknown_" + "x" * (500 - len("unknown_"))


def _write_entries(root: Path) -> None:
    inbox = wi_entry_files.entry_path(root, "question.md").parent
    adopted = rejected = inbox
    long_body = "\n\n".join(f"段落{i} `inline-{i}`" for i in range(80))
    (inbox / "question.md").write_text(
        "---\nstate: inbox\ntype: uwi\ntarget_repo: example/repo\nsource: session-review\npriority: high\n"
        f"z_key: z\na_key: a\n{_LONG_UNKNOWN_FRONTMATTER_KEY}: long\n"
        "metadata:\n  branch: main\n  flags:\n    - one\nquestion_type: choice\nchoices: A, B\n---\n\n"
        f"## 質問\n\n{long_body}\n\n```text\n折り返す長いコード {'x' * 240}\n```\n\n"
        "## 回答\n\n<!-- ユーザーはこの行以降に回答を追記する -->\n",
        encoding="utf-8",
    )
    (inbox / "awi.md").write_text(
        "---\nstate: inbox\ntype: awi\ntarget_repo: example/repo\nsource: alert-monitor\n"
        f"plan_file: /tmp/plan.md\n---\n\n# 編集対象の本文\n\n{AGENT_AWI_SECTIONS}\n",
        encoding="utf-8",
    )
    (inbox / "unknown.md").write_text("---\nstate: inbox\n---\n\n種別を判定できない本文\n", encoding="utf-8")
    (inbox / "empty.md").write_text(
        "---\nstate: inbox\ntype: awi\ntarget_repo: example/repo\nsource: browser\n---\n",
        encoding="utf-8",
    )
    (inbox / "invalid.md").write_bytes(b"\xff")
    (adopted / "adopted.md").write_text(
        f"---\nstate: adopted\ntype: awi\ntarget_repo: adopted/repo\nsource: browser\n---\n\n"
        f"# 採用済みの本文\n\n{AGENT_AWI_SECTIONS}\n",
        encoding="utf-8",
    )
    (rejected / "rejected.md").write_text(
        "---\nstate: rejected\ntype: awi\ntarget_repo: rejected/repo\nsource: browser\n---\n\n不採用の本文\n",
        encoding="utf-8",
    )
    for index in range(6):
        (rejected / f"many-terminal-{index}.md").write_text(
            "---\nstate: rejected\ntype: awi\ntarget_repo: rejected/repo\nsource: browser\n---\n\n多数終了検索\n",
            encoding="utf-8",
        )


@pytest_asyncio.fixture(loop_scope="session", name="browser_harness")
async def _browser_harness_fixture(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.async_api.Browser,
) -> AsyncGenerator[_BrowserHarness]:
    _write_entries(tmp_path)
    original_parse = wi_frontmatter.parse_frontmatter

    def parse_with_integer_key(text: str) -> tuple[dict[Any, Any], str] | None:
        parsed = original_parse(text)
        if parsed is None or "priority: high\n" not in text:
            return parsed
        metadata, body = parsed
        enriched: dict[Any, Any] = {}
        for key, value in metadata.items():
            enriched[key] = value
            if key == "z_key":
                enriched[1] = "numeric"
                enriched["1"] = "textual"
        return enriched, body

    monkeypatch.setattr(wi_frontmatter, "parse_frontmatter", parse_with_integer_key)
    current_state = serve_state.ServeState(tmp_path)
    operations = _BrowserOperations(tmp_path)
    app = _browser_app(tmp_path, tmp_path / "plans", current_state=current_state, operations=operations)
    base_path = getattr(request, "param", "")
    async with _serve(app, browser, base_path) as (context, page, port):

        async def restart() -> None:
            harness.current_state = serve_state.ServeState(tmp_path)
            await app.extensions["browser_server"].restart(
                _browser_app(tmp_path, tmp_path / "plans", current_state=harness.current_state, operations=operations)
            )

        harness = _BrowserHarness(
            page=page,
            context=context,
            root=tmp_path,
            current_state=current_state,
            operations=operations,
            base_url=f"http://127.0.0.1:{port}{base_path}",
            restart=restart,
        )
        yield harness


def _valid_diagram_markdown(label: str) -> str:
    return (
        f"# {label}\n\n"
        f"本文-{label}\n\n"
        "```mermaid\n"
        f'graph TD\n  A["{label}"] --> B["完了"]\n'
        "```\n\n"
        "```svg\n"
        '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40">'
        '<rect width="120" height="40" fill="#4f46e5"/>'
        f'<text x="8" y="25" fill="white">{label}</text>'
        "</svg>\n"
        "```\n"
    )


@dataclasses.dataclass
class _ScreenHarness:
    page: playwright.async_api.Page
    context: playwright.async_api.BrowserContext
    root: Path
    plan_path: Path
    plans_state: serve_plans.BroadcastState
    base_url: str
    requests: list[str]
    responses: list[tuple[str, int]]
    sessions_context: serve_sessions.SessionsContext

    observations: retained.Observations

    async def prepare_values(self) -> None:
        await self.observations.stop()
        await self.observations.start()
        while any(
            sample.value is None and sample.error is None
            for (source, _), sample in self.observations.samples.items()
            if source in {"usage", "local-usage", "settings", "budget", "rate", "antigravity"}
        ):
            await asyncio.sleep(0.01)

    async def open_with_subscription(self, path: str, *, late: bool) -> None:
        page = self.page
        screen = path.split("?")[0]
        await _pause_clock(page)
        await _observe_screen_requests(page)
        started, release = asyncio.Event(), asyncio.Event()
        if not late:
            release.set()
        delayed = functools.partial(_hold_route, started=started, release=release)
        await page.route("**/api/updates", delayed)
        try:
            await page.goto(self.base_url + path)
            await started.wait()
            if late:
                # 購読待ちの300msを過ぎると購読時の再同期が失敗時の再試行と重なる。pyfltr: allow-comment(判断の理由)
                await page.clock.run_for(250)
                detail = "/api/review-records/file?" if screen == "/plans" else "/api/sessions/detail?"
                assert not any(detail in url for url in self.requests)
            release.set()
            await _wait_screen_requests_consumed(page, (screen.removeprefix("/"),))
        finally:
            release.set()
            await page.unroute("**/api/updates", delayed)

    async def notify_file_update(self, markdown: str) -> None:
        while not self.plans_state.subscribers:
            await asyncio.sleep(0.01)
        if self.plans_state.debounce_task is not None:
            await self.plans_state.debounce_task
        previous_mtime_ns = self.plan_path.stat().st_mtime_ns
        # 直前の読み直しが書きかけの空の本文を読むと、画面の段落が作り直される。 pyfltr: allow-comment(判断の理由)
        atomic_write(self.plan_path, markdown)
        updated = self.plan_path.stat()
        os.utime(self.plan_path, ns=(updated.st_atime_ns, max(updated.st_mtime_ns, previous_mtime_ns + 1_000_000_000)))
        await serve_plans.schedule_broadcast(self.plans_state)
        if self.plans_state.debounce_task is not None:
            await self.plans_state.debounce_task


@pytest_asyncio.fixture(loop_scope="session", name="screen_harness")
async def _screen_harness_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.async_api.Browser,
    request: pytest.FixtureRequest,
) -> AsyncGenerator[_ScreenHarness]:
    _isolate_screen_server(tmp_path, monkeypatch)
    _write_entries(tmp_path)
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    plan_path = plans_root / "plan.md"
    plan_path.write_text(getattr(request, "param", "# 初回\n\n本文-初回\n"), encoding="utf-8")
    _write_session_records(tmp_path)
    app = _browser_app(tmp_path, plans_root)
    plans_state: serve_plans.BroadcastState = app.config["PLANS_CONTEXT"].state
    async with _serve(app, browser) as (context, page, port):
        requests: list[str] = []
        responses: list[tuple[str, int]] = []
        page.on("request", lambda request: requests.append(request.url))
        page.on("response", lambda response: responses.append((response.url, response.status)))
        yield _ScreenHarness(
            page=page,
            context=context,
            root=plans_root,
            plan_path=plan_path,
            plans_state=plans_state,
            base_url=f"http://127.0.0.1:{port}",
            requests=requests,
            responses=responses,
            sessions_context=app.config["SESSIONS_CONTEXT"],
            observations=retained.for_app(app),
        )


def _write_session_records(root: Path) -> None:
    claude_path = root / "claude" / "projects" / "-home-aki-proj" / "11111111-2222-3333-4444-555555555555.jsonl"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    claude_path.write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-09-01T00:00:00Z",
                "cwd": "/home/aki/proj",
                "message": {"content": "Claudeの発話"},
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-09-01T00:00:01Z",
                "message": {
                    "usage": {"input_tokens": 12, "output_tokens": 3},
                    "content": [
                        {"type": "thinking", "thinking": "Claudeの思考"},
                        {"type": "tool_use", "name": "Bash", "input": {"command": f"ls {'x' * 160}\npwd"}},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "/tmp/input.md"}},
                        {"type": "tool_use", "name": "Search", "input": {"pattern": "needle", "count": 1}},
                    ],
                },
            },
            ensure_ascii=False,
        )
        + "\n"
        + '{"type":"user","message":{"content":"途中で途絶\n',
        encoding="utf-8",
    )

    subagents = claude_path.with_suffix("") / "subagents"
    subagents.mkdir(parents=True, exist_ok=True)
    (subagents / "agent-first.meta.json").write_text(
        json.dumps({"agentType": "Explore", "description": "所在の調査", "spawnDepth": 1}, ensure_ascii=False),
        encoding="utf-8",
    )
    (subagents / "agent-first.jsonl").write_text(
        json.dumps(
            {"type": "user", "timestamp": "2026-09-01T00:10:00Z", "message": {"content": "サブエージェントの発話"}},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (subagents / "agent-second.meta.json").write_text(
        json.dumps({"agentType": "Plan", "description": "設計の検討", "spawnDepth": 2}, ensure_ascii=False),
        encoding="utf-8",
    )
    codex_path = (
        root
        / "codex"
        / "sessions"
        / "2026"
        / "09"
        / "01"
        / "rollout-2026-09-01T00-00-00-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl"
    )
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "timestamp": "2026-09-01T01:00:00Z",
                "payload": {"cwd": "/home/aki/other", "timestamp": "2026-09-01T01:00:00Z"},
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-09-01T01:00:01Z",
                "payload": {"type": "message", "role": "user", "content": [{"text": "Codexの発話"}]},
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-09-01T01:00:02Z",
                "payload": {"type": "message", "role": "developer", "content": [{"text": "Codexの開発者指示"}]},
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-09-01T01:00:03Z",
                "payload": {"type": "message", "role": "assistant", "content": [{"text": "Codexの応答"}]},
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-09-01T01:00:04Z",
                "payload": {"type": "reasoning", "summary": [{"text": "Codexの思考"}]},
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-09-01T01:00:05Z",
                "payload": {"type": "function_call_output", "output": "Codexのツール結果"},
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "type": "compacted",
                "timestamp": "2026-09-01T01:00:06Z",
                "payload": {"message": "コンテキストを圧縮しました", "window_number": 2},
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-09-01T01:00:07Z",
                "payload": {"type": "function_call", "name": "shell", "arguments": '{"cmd":"pwd"}'},
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-09-01T01:00:08Z",
                "payload": {"type": "function_call", "name": "broken", "arguments": "{invalid-json"},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
