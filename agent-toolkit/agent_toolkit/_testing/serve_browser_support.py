import asyncio
import contextlib
import dataclasses
import datetime
import itertools
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import types
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from pathlib import Path
from typing import Any

import hypercorn.asyncio
import playwright.async_api
import pytest

from agent_toolkit._atk import antigravity_usage, config_settings, config_stage_models, status_resources
from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import cli as serve_cli
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import (
    remote_reads,
    session_cost_worker,
    session_costs,
    timings,
    usage_exchange,
    wi_operations,
)
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._atk.wi import attachments
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import payg_budget, state_paths
from agent_toolkit._plan import creation_times as plan_creation_times
from agent_toolkit._testing import (
    browser_evidence,
    fixed_responses,
    pytest_cpu_budget,
    screen_order,
    serve_browser_transport,
    serve_layout_guard,
)
from agent_toolkit._testing.serve_support import _bind_target, _held_port

_ASYNC_CONDITION_TIMEOUT_SEC = 15.0
SCREEN_WEEK_ELAPSED = datetime.timedelta(hours=30)


_SSH_GUARD_SCRIPT = """#!/bin/sh
printf '%s\\n' "$*" >> "$(dirname "$0")/calls.log"
echo "ブラウザー検証では実ホストへSSHで接続しない" >&2
exit 255
"""


def guard_ssh(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if os.name != "posix":
        raise RuntimeError("ブラウザー検証のSSHの遮断はPOSIXだけで用意する")
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "ssh"
    script.write_text(_SSH_GUARD_SCRIPT, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ.get('PATH', '')}")
    if shutil.which("ssh") != str(script):
        raise RuntimeError(f"ブラウザー検証のSSHの遮断がPATHで優先されない: {shutil.which('ssh')}")
    return directory / "calls.log"


type _RoutePattern = str | re.Pattern[str] | Callable[[str], bool]
type _RouteEvents = tuple[asyncio.Event, asyncio.Event]


@contextlib.asynccontextmanager
async def _hold_route(
    page: playwright.async_api.Page,
    pattern: _RoutePattern,
    *others: _RoutePattern,
    method: str | None = None,
    first_only: bool = False,
    fallback: bool = False,
) -> AsyncGenerator[_RouteEvents]:
    started, release = asyncio.Event(), asyncio.Event()

    active: set[playwright.async_api.Route] = set()
    drained = asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        active.add(route)
        try:
            if (method is None or route.request.method == method) and not (first_only and started.is_set()):
                started.set()
                await release.wait()
            if fallback:
                await route.fallback()
            else:
                await route.continue_()
        finally:
            active.remove(route)
            if not active:
                drained.set()

    async with contextlib.AsyncExitStack() as stack:
        try:
            for url in (pattern, *others):
                stack.push_async_callback(page.unroute, url, hold)
                await page.route(url, hold, times=1 if first_only and method is None else None)
            yield started, release
        finally:
            release.set()
            # 通過より先に最後のルートを外すと、Playwrightが要求を処理済みにする。 pyfltr: allow-comment(外部制約)
            while active:
                drained.clear()
                await drained.wait()


@contextlib.asynccontextmanager
async def _hold_event_subscription(page: playwright.async_api.Page) -> AsyncGenerator[None]:
    async with _hold_route(page, "**/api/updates"):
        yield


class _CountedRoute:
    def __init__(self, respond: Callable[[playwright.async_api.Route], Awaitable[None]]) -> None:
        self.count = 0
        self._respond = respond

    async def __call__(self, route: playwright.async_api.Route) -> None:
        self.count += 1
        await self._respond(route)


async def _wait_read_retry(*attempts: Callable[[], int], count: int = 2) -> None:
    while any(attempt() < count for attempt in attempts):
        await asyncio.sleep(0.02)


async def _pause_clock(page: playwright.async_api.Page, *, at: datetime.datetime | None = None) -> None:
    """`page.clock.install()`だけでは時計が実時間で進み、確認や操作が負荷で遅れると、先に次の再取得が始まる。
    過ぎた時刻には止められないため、設置の遅れより長い余裕を取る。 pyfltr: allow-comment(外部制約)
    """
    margin = datetime.timedelta(seconds=10)
    if at is None:
        at = datetime.datetime.now(datetime.UTC) + margin
    await page.clock.install(time=at - margin)
    await page.clock.pause_at(at)


async def _step_read_retry(page: playwright.async_api.Page, attempts: Callable[[], int], *, count: int = 2) -> None:
    """再取得の予約は前の応答の後に入るため、まとめて進めると、予約の前に時間だけが過ぎる。 pyfltr: allow-comment(判断の理由)"""
    while attempts() < count:
        await page.clock.run_for(100)
        await asyncio.sleep(0.02)


class _UnansweredReads:
    """画面を開く前に作る。後から作ると、開いた時の要求を数えられない。 pyfltr: allow-comment(判断の理由)"""

    def __init__(self, page: playwright.async_api.Page) -> None:
        self._page = page
        self._unanswered: set[playwright.async_api.Request] = set()
        page.on("request", self._sent)
        page.on("requestfinished", self._ended)
        page.on("requestfailed", self._ended)

    def _sent(self, request: playwright.async_api.Request) -> None:
        if request.method == "GET" and "/api/" in request.url and not request.url.endswith("/api/updates"):
            self._unanswered.add(request)

    def _ended(self, request: playwright.async_api.Request) -> None:
        self._unanswered.discard(request)

    async def wait(self) -> None:
        while self._unanswered:
            await asyncio.sleep(0.01)

    async def wait_followed(self) -> None:
        """画面は、応答を描いた後に、順番を待つ次の読み取りを送る。 pyfltr: allow-comment(判断の理由)"""
        while True:
            await self.wait()
            await self._page.evaluate(
                "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
            )
            if not self._unanswered:
                return


class _AnsweredClock:
    """止めた時計を、画面の読み取りの応答を実時間で待ちながら進める。画面を開く前に作る。

    時計だけを進めると、応答が実時間で遅れた時に、届く前に進める回数を使い切る。 pyfltr: allow-comment(判断の理由)
    """

    def __init__(self, page: playwright.async_api.Page) -> None:
        self._page = page
        self._reads = _UnansweredReads(page)

    async def run_for(self, milliseconds: int) -> None:
        await self._page.clock.run_for(milliseconds)
        await self._reads.wait()


async def _observe_screen_requests(page: playwright.async_api.Page, *paths: str) -> None:
    await page.add_init_script(
        f"window.__observedPaths = {json.dumps(paths)};\n"
        """(() => {
          // completedByUrlは、同じパスへ並行する別条件の取得と区別して特定の要求の本文消費を待つ試験が使う。
          const probe = window.__screenRequests = {
            pending: 0, completed: {}, completedByUrl: {}, opened: {}, subscribed: {}, heartbeats: {}
          };
          const observed = new Set([
            '/api/entries', '/api/repos', '/api/sessions/list', '/api/review-records/files', ...window.__observedPaths
          ]);
          const originalFetch = window.fetch.bind(window);
          window.fetch = async (...args) => {
            const requestUrl = new URL(args[0]?.url || args[0], location.href);
            const path = requestUrl.pathname;
            if (!observed.has(path)) return originalFetch(...args);
            probe.pending++;
            let finished = false;
            const finish = () => { if (!finished) { finished = true; probe.pending--; } };
            // 応答の後に画面が打ち切った要求は、本文を読まれない。
            args[1]?.signal?.addEventListener('abort', finish, {once: true});
            try {
              const response = await originalFetch(...args);
              for (const method of ['json', 'text']) {
                const consume = response[method].bind(response);
                response[method] = async (...params) => {
                  try {
                    const value = await consume(...params);
                    probe.completed[path] = (probe.completed[path] || 0) + 1;
                    probe.completedByUrl[requestUrl.href] = (probe.completedByUrl[requestUrl.href] || 0) + 1;
                    return value;
                  } finally { finish(); }
                };
              }
              return response;
            } catch (error) { finish(); throw error; }
          };
          const NativeEventSource = window.EventSource;
          window.EventSource = class extends NativeEventSource {
            constructor(url, options) {
              super(url, options);
              const path = new URL(url, location.href).pathname;
              this.addEventListener('open', () => { probe.opened[path] = (probe.opened[path] || 0) + 1; });
              for (const kind of ['wi', 'plans', 'sessions']) {
                this.addEventListener(`${kind}.subscribed`, () => {
                  probe.subscribed[kind] = (probe.subscribed[kind] || 0) + 1;
                });
              }
              this.addEventListener('heartbeat', () => {
                probe.heartbeats[path] = (probe.heartbeats[path] || 0) + 1;
              });
            }
          };
        })();"""
    )


async def _wait_async_condition(page: playwright.async_api.Page, predicate: str, arg: Any = None) -> None:
    """`wait_for_function`は返されたPromiseそのものを真とみなし、中の結果を確かめずに直ちに成功する。
    pyfltr: allow-comment(外部制約)
    """
    async with asyncio.timeout(_ASYNC_CONDITION_TIMEOUT_SEC):
        while True:
            try:
                if await page.evaluate(predicate, arg):
                    return
            except playwright.async_api.Error as error:
                if "Execution context was destroyed" not in str(error):
                    raise
            await asyncio.sleep(0.05)


@contextlib.asynccontextmanager
async def _shown_notifications(
    source: playwright.async_api.Page | playwright.async_api.Worker, count: int = 1
) -> AsyncGenerator[None]:
    """表示の途中に`getNotifications()`を繰り返し呼ぶと、Chromiumがその通知を失うことがある（2026-12-21に40件中25件）。
    そのため通知の一覧では待たず、`showNotification`の完了を待つ。 pyfltr: allow-comment(外部制約)
    """
    await source.evaluate(
        """count => {
          const prototype = ServiceWorkerRegistration.prototype;
          const show = prototype.showNotification;
          self.shownNotifications = new Promise((resolve, reject) => {
            prototype.showNotification = async function (...args) {
              try {
                await show.apply(this, args);
              } catch (error) {
                reject(error);
                throw error;
              }
              if (--count === 0) {
                prototype.showNotification = show;
                resolve();
              }
            };
          });
        }""",
        count,
    )
    yield
    async with asyncio.timeout(_ASYNC_CONDITION_TIMEOUT_SEC):
        await source.evaluate("() => self.shownNotifications")


async def _wait_connected(page: playwright.async_api.Page) -> None:
    try:
        await page.wait_for_function("() => document.querySelector('#connection-status')?.dataset.connected === 'true'")
    except playwright.async_api.TimeoutError:
        state = await page.evaluate(
            """() => ({connected: document.querySelector('#connection-status')?.dataset.connected,
              requests: window.__screenRequests})"""
        )
        raise AssertionError(f"変更通知の購読が完了しません。画面の状態: {json.dumps(state)}") from None


async def _wait_wi_initial_load(page: playwright.async_api.Page) -> None:
    await _wait_connected(page)
    await page.wait_for_function("() => window.__screenRequests.pending === 0")


async def _wait_screen_requests_consumed(page: playwright.async_api.Page, kinds: tuple[str, ...]) -> None:
    await page.wait_for_function(
        """kinds => {
          const probe = window.__screenRequests;
          return probe && kinds.every(kind => probe.subscribed[kind] > 0) && probe.pending === 0;
        }""",
        arg=list(kinds),
    )


class _BrowserMutation(wi_sync.Mutation):
    def commit(self, *_args: object, **_kwargs: object) -> int | None:
        return 0


@dataclasses.dataclass(frozen=True)
class _BrowserStorage(wi_sync.Storage):
    lock: Any = dataclasses.field(default_factory=threading.RLock)

    @contextlib.contextmanager
    def mutation(
        self, private_notes: Path, *, push_pending: bool = False, skip_push: bool = False
    ) -> Generator[wi_sync.Mutation]:
        del push_pending, skip_push
        with self.lock:
            yield _BrowserMutation(private_notes, skip_push=True)


class _BrowserOperations(wi_operations.Operations):
    def __init__(self, private_notes: Path) -> None:
        super().__init__(private_notes, index_cache_path=None)
        self._storage = _BrowserStorage(local_only=True)
        self.delay_edit = False
        self.edit_started = threading.Event()
        self.edit_release = threading.Event()
        self.edit_release.set()
        self.edit_calls = 0
        self.answer_calls = 0
        self.delay_remove = False
        self.remove_started = threading.Event()
        self.remove_release = threading.Event()
        self.remove_release.set()
        self.remove_calls = 0
        self.last_transition: tuple[str, list[str], str | None] | None = None
        self.add_calls: list[dict[str, Any]] = []
        self.batch_calls: list[str] = []
        self.delay_user_comment = False
        self.user_comment_started = threading.Event()
        self.user_comment_release = threading.Event()
        self.user_comment_release.set()
        self.user_comment_calls = 0

    def sync(self) -> bool:
        return True

    def background_sync(self, stop: threading.Event, *, archive: bool = False) -> bool | None:
        del archive
        return None if stop.is_set() else False

    def user_comment(self, state: str, filename: str, comment: str, expected_content: str) -> bool:
        self.user_comment_calls += 1
        if self.delay_user_comment:
            self.user_comment_started.set()
            if not self.user_comment_release.wait():
                raise TimeoutError("ユーザーコメント保存の解放を待機できませんでした")
            self.delay_user_comment = False
        return super().user_comment(state, filename, comment, expected_content)

    def edit(
        self,
        state: str,
        filename: str,
        content: str,
        expected_content: str | None = None,
        attachment_changes: attachments.Changes | None = None,
    ) -> bool:
        self.edit_calls += 1
        result = super().edit(state, filename, content, expected_content, attachment_changes)
        if self.delay_edit:
            self.edit_started.set()
            if not self.edit_release.wait():
                raise TimeoutError("編集処理の解放を待機できませんでした")
            self.delay_edit = False
        return result

    def transition(self, action: str, filenames: list[str], **kwargs: Any) -> list[str]:
        self.last_transition = (action, filenames, kwargs.get("note"))
        result = super().transition(action, filenames, **kwargs)
        if action == "remove":
            self.remove_calls += 1
            if self.delay_remove:
                self.remove_started.set()
                if not self.remove_release.wait():
                    raise TimeoutError("削除処理の解放を待機できませんでした")
                self.delay_remove = False
        return result

    def add(
        self,
        messages: list[str],
        *,
        entry_type: str,
        target_repo: str | None,
        scope: str | None = None,
        question_type: str | None = None,
        choices: list[str] | None = None,
        target_branch: str | None = None,
        confirm_plan: bool = False,
        attachment_changes: attachments.Changes | None = None,
    ) -> list[str]:
        self.add_calls.append({"messages": messages, "target_repo": target_repo})
        return super().add(
            messages,
            entry_type=entry_type,
            target_repo=target_repo,
            scope=scope,
            question_type=question_type,
            choices=choices,
            target_branch=target_branch,
            confirm_plan=confirm_plan,
            attachment_changes=attachment_changes,
        )

    def add_batch(self, text: str) -> wi_operations.BatchResult:
        self.batch_calls.append(text)
        return super().add_batch(text)

    def answer_uwi(self, *args: Any, **kwargs: Any) -> bool:
        self.answer_calls += 1
        return super().answer_uwi(*args, **kwargs)

    def arm_edit_delay(self) -> None:
        self.delay_edit = True
        self.edit_started.clear()
        self.edit_release.clear()

    def arm_remove_delay(self) -> None:
        self.delay_remove = True
        self.remove_started.clear()
        self.remove_release.clear()

    def arm_user_comment_delay(self) -> None:
        self.delay_user_comment = True
        self.user_comment_started.clear()
        self.user_comment_release.clear()


@dataclasses.dataclass
class _BrowserHarness:
    page: playwright.async_api.Page
    context: playwright.async_api.BrowserContext
    root: Path
    current_state: serve_state.ServeState
    operations: _BrowserOperations
    base_url: str
    restart: Callable[[], Awaitable[None]]


async def _wait_for_server(port: int) -> None:
    while True:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.01)
            continue
        writer.close()
        await writer.wait_closed()
        del reader
        return


@contextlib.asynccontextmanager
async def open_browser(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    shared_serve_browser: playwright.async_api.Browser,
    browser_evidence_root: Path,
) -> AsyncGenerator[playwright.async_api.Browser]:
    _isolate_screen_server(tmp_path, monkeypatch)
    if request.node.get_closest_marker("real_payg_week") is None:
        _fix_payg_week(monkeypatch)
    if os.name != "posix":
        pytest.skip("ブラウザー試験はSSHを遮断できるPOSIXだけで実行する（CIのbrowser-e2eはubuntu）")
    guard_ssh(tmp_path_factory.mktemp("ssh-guard"), monkeypatch)
    monkeypatch.setattr(config_access, "run_posix", _offline_ssh)
    fixed_responses.empty_refresh(monkeypatch)
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: [])
    async with browser_evidence.recorded(request, shared_serve_browser, browser_evidence_root, monkeypatch) as browser:
        yield browser


def _offline_ssh(
    host: str, operation: str, payload: dict[str, Any] | None = None, *, timeout: int | None = None
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(["ssh", "--", host, operation], 255, b"", b"")


@contextlib.asynccontextmanager
async def _at_viewport(page: playwright.async_api.Page, width: int, height: int) -> AsyncGenerator[None]:
    pytest_cpu_budget.count_checked_size()
    try:
        await page.set_viewport_size({"width": width, "height": height})
        yield
    except BaseException as error:
        error.add_note(f"失敗した画面の大きさ: {width}×{height}")
        raise


def browser_timing_records(log: Path) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return [record for record in records if record["source"] == "browser"]


async def press_when_ready(button: playwright.async_api.Locator) -> None:
    """`click`は押せると確かめてから押すまでに間があり、自動の読み直しがその間に始まると、押しても何も起きない。
    pyfltr: allow-comment(外部制約)
    """
    while not await button.evaluate("node => node.getAttribute('aria-disabled') !== 'true' && (node.click(), true)"):
        await asyncio.sleep(0.02)


async def expect_saved(item: playwright.async_api.Locator) -> None:
    await playwright.async_api.expect(item.locator("[data-saving]")).to_have_count(0)
    name = await item.get_attribute("data-repository") or await item.locator(".settings-row-label").first.text_content()
    await playwright.async_api.expect(item.page.locator("#operation-notice")).to_contain_text(
        re.compile(rf"{re.escape(name or '')}[^。]*を保存しました。")
    )


async def press_usage_refresh(page: playwright.async_api.Page) -> None:
    await press_when_ready(page.locator("#usage-refresh"))


async def _fetch_json(page: playwright.async_api.Page, path: str, data: Any = None) -> tuple[int, Any]:
    """`page.request`は暗号化を通らず、暗号化を有効にした画面では拒否される。 pyfltr: allow-comment(外部制約)"""
    status, body = await page.evaluate(
        """async ([path, data]) => {
          const response = await fetch(path, data === null ? {} : {
            method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
          });
          return [response.status, await response.json()];
        }""",
        [path, data],
    )
    return status, body


async def _open_question(page: playwright.async_api.Page) -> playwright.async_api.Locator:
    row = page.locator('#entry-list .entry-select[data-kind="uwi"]')
    await row.click()
    await page.locator("#detail-dialog").wait_for(state="visible")
    return row


async def _open_filters(page: playwright.async_api.Page) -> None:
    await page.get_by_role("radio", name="条件検索", exact=True).check()


async def _shift_click_default_prevented(link: playwright.async_api.Locator) -> bool:
    default_prevented = await link.evaluate(
        """element => {
          let defaultPrevented = null;
          element.addEventListener("click", event => {
            defaultPrevented = event.defaultPrevented;
            event.preventDefault();
          }, {once: true});
          element.dispatchEvent(new MouseEvent("click", {
            bubbles: true,
            cancelable: true,
            button: 0,
            shiftKey: true,
          }));
          return defaultPrevented;
        }"""
    )
    assert default_prevented is not None, "Shiftクリックの観測ハンドラーへ到達しなかった"
    return bool(default_prevented)


def _fix_payg_week(monkeypatch: pytest.MonkeyPatch) -> None:
    real = payg_budget.week_start_jst
    now = datetime.datetime.now(tz=payg_budget.JST)
    shift = now - real(now) - SCREEN_WEEK_ELAPSED

    def week_start_jst(now: datetime.datetime | None = None) -> datetime.datetime:
        current = datetime.datetime.now(tz=payg_budget.JST) if now is None else now.astimezone(payg_budget.JST)
        return real(current - shift) + shift

    monkeypatch.setattr(payg_budget, "week_start_jst", week_start_jst)


def _isolate_process_loop_pressure(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(status_resources, "queue_pressure", lambda _now: (4, 0, 0.0))
    patch.setattr(status_resources, "load_pressure", lambda: (0.25, 8))


class _InlineCostWorker:
    """1試験ごとのプロセスの起動と停止は、短い試験のCPU時間の約1割を使う。
    別プロセスとしての起動・停止は`sessions_costs_test.py`が確かめる。 pyfltr: allow-comment(判断の理由)
    """

    returncode = None

    def __init__(self) -> None:
        self.stdin = types.SimpleNamespace(write=self._answer, flush=lambda: None)
        self.stdout = types.SimpleNamespace(readline=lambda: self._line)
        self._line = ""
        self._stores: session_cost_worker.Stores = {}

    def _answer(self, line: str) -> None:
        self._line = session_cost_worker.answer(line, self._stores)


def _isolate_screen_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plan_creation_times, "index_path", lambda: tmp_path / "cache" / "index.json")
    _isolate_process_loop_pressure(monkeypatch)
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)
    monkeypatch.setattr(config_stage_models, "refresh_model_catalogs", lambda: None)
    monkeypatch.setattr(session_costs, "_start_worker", lambda: contextlib.nullcontext(_InlineCostWorker()))


class _Server:
    def __init__(self, app: Any, held: Any, port: int) -> None:
        self._held = held
        self._port = port
        self._start(app)

    def _start(self, app: Any) -> None:
        self.app = app
        app.extensions["browser_server"] = self
        self._shutdown = asyncio.Event()

        async def shutdown_trigger() -> None:
            await self._shutdown.wait()

        self._task = asyncio.create_task(
            hypercorn.asyncio.serve(app, serve_cli.server_config(_bind_target(self._held)), shutdown_trigger=shutdown_trigger)
        )

    async def stop(self) -> None:
        try:
            await _finish_reads(self.app)
        finally:
            self._shutdown.set()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def restart(self, app: Any) -> None:
        self.app.config["SERVE_STATE"].request_shutdown()
        await self.stop()
        self._start(app)
        await _wait_for_server(self._port)


async def assert_screen_layout(page: playwright.async_api.Page, *, extra_misused: tuple[str, ...] = ()) -> None:
    misused, scattered, uneven = await page.evaluate(serve_layout_guard.END_OF_TEST_CHECKS_SCRIPT)
    all_misused = [*extra_misused, *misused]
    assert not all_misused, (
        f"取り消せない操作に、危険の部品（app.cssのbutton-dangerの説明）を使っていない: {sorted(set(all_misused))}"
    )
    assert not scattered, f"一組の中の間隔が、隣の組までの間隔より狭くない: {sorted(set(scattered))}"
    assert not uneven, f"アイコンだけのボタンに、部品（app.cssのbutton-iconの説明）を使っていない: {sorted(set(uneven))}"


@contextlib.asynccontextmanager
async def looped_case(
    page: playwright.async_api.Page, label: str, *, clear_storage: bool = False, leave_page: bool = False
) -> AsyncGenerator[None]:
    try:
        yield
        await assert_screen_layout(page)
    except BaseException as error:
        error.add_note(f"失敗した条件: {label}")
        raise
    finally:
        await page.unroute_all(behavior="ignoreErrors")
        if clear_storage:
            await page.evaluate("localStorage.clear()")
        if leave_page:
            await page.goto("about:blank")


@contextlib.asynccontextmanager
async def _serve(
    app: Any,
    instance: playwright.async_api.Browser,
    base_path: str = "",
) -> AsyncGenerator[tuple[playwright.async_api.BrowserContext, playwright.async_api.Page, int]]:
    if base_path:
        app.asgi_app = _behind_proxy(app.asgi_app, base_path)
    with _held_port() as (held, port):
        server = _Server(app, held, port)
        context = None
        try:
            await _wait_for_server(port)
            context = await instance.new_context(timezone_id="Asia/Tokyo")
            await context.grant_permissions(["clipboard-read", "clipboard-write"], origin=f"http://127.0.0.1:{port}")
            misused: list[str] = []

            def record_misused(found: list[str]) -> None:
                misused.extend(found)

            await context.expose_function("reportMisusedDangerRoles", record_misused)
            await context.add_init_script(serve_layout_guard.DANGER_ROLES_ON_DIALOG_SCRIPT)
            if app.config["SERVE_CONFIG"].encrypted_transport:
                await _start_transport(context, port, base_path)
            page = await context.new_page()
            with screen_order.applied(app):
                yield context, page, port
            for shown in context.pages:
                await assert_screen_layout(shown, extra_misused=tuple(misused))
            assert not misused, (
                f"取り消せない操作に、危険の部品（app.cssのbutton-dangerの説明）を使っていない: {sorted(set(misused))}"
            )
        finally:
            try:
                if context is not None:
                    await context.close()
            finally:
                await server.stop()


async def _finish_reads(app: Any) -> None:
    """見えていない画面の読み取りは、試験の確認が終わった後も続く。

    サーバーの停止は、動いている`git`を止めてプロセスの一覧を調べるため、試験の隔離が失敗にする。
    わざと応答を止めたままの読み取りは、上限の後に停止へ任せる。 pyfltr: allow-comment(判断の理由)
    """
    reads = remote_reads._reads(app).tasks
    if reads:
        await asyncio.wait(set(reads), timeout=30)


def _behind_proxy(inner: Any, base_path: str) -> Any:
    async def add_prefix(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope = {**scope, "headers": [*scope["headers"], (b"x-forwarded-prefix", base_path.encode())]}
        await inner(scope, receive, send)

    return add_prefix


async def _start_transport(context: playwright.async_api.BrowserContext, port: int, base_path: str) -> None:
    """初回だけ出る読み込み用のページで、試験の操作が始まらないようにする。 pyfltr: allow-comment(判断の理由)"""
    page = await context.new_page()
    # 準備のページは、登録が済んだかを0.1秒おきに確かめてから読み直す。ほぼ全部の画面の試験が通るため、間隔を詰める。
    # 読み直しの前から制御を待つと、Playwrightが確かめ直す間隔（約0.1秒）も加わる。
    # pyfltr: allow-comment(判断の理由)
    await page.add_init_script("const wait = setTimeout; window.setTimeout = run => wait(run, 1);")
    loads = itertools.count(1)
    async with page.expect_event("load", lambda _page: next(loads) == 2):
        await page.goto(f"http://127.0.0.1:{port}{base_path}/favicon.svg")
    await page.wait_for_function(
        "() => document.contentType === 'image/svg+xml' && navigator.serviceWorker.controller !== null"
    )
    await page.close()


def _require_browser_paths(root: Path, paths: dict[str, Path]) -> None:
    for label, path in paths.items():
        if not path.is_absolute() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"ブラウザー検証の一時領域外: {label} ({path})")


def _browser_app(
    tmp_path: Path,
    plans_root: Path | None = None,
    *,
    plan_roots: tuple[serve_plans.RootSpec, ...] = (),
    hostname: str = "browser-test",
    agent_listing: Any = None,
    current_state: serve_state.ServeState | None = None,
    operations: _BrowserOperations | None = None,
    encrypted_transport: bool | None = None,
    **sessions_options: Any,
) -> Any:
    if (plans_root is None) == (not plan_roots):
        raise ValueError("ブラウザー検証の計画ルートを単一または複数で指定する")
    session_state = sessions_options.setdefault("state_dir", tmp_path / "state")
    claude = tmp_path / "claude"
    codex = tmp_path / "codex"
    timing = tmp_path / "state" / "serve" / "timings.jsonl"
    if sessions_options.get("remote_hosts") and sessions_options.get("ssh_runner") in (None, serve_sessions.default_ssh_runner):
        raise ValueError("ブラウザー検証のリモートホストには代替SSH応答が必要")
    _require_browser_paths(
        tmp_path,
        {
            "home": Path.home(),
            "状態": state_paths.state_dir(),
            "既定の計測": timings.default_log_path(),
            "WI": tmp_path,
            "Claude Code": claude / "projects",
            "Codex": codex / "sessions",
            "古いCodex記録": codex / "archived_sessions",
            "セッション状態": session_state,
            "要約キャッシュ": session_state / "serve" / "session-summaries.json",
            "一覧キャッシュ": session_state / "serve" / "session-list.json",
            "費用キャッシュ": session_state / "serve" / "session-costs.json",
            "費用記録": session_state / "serve" / "cost-records",
            "計測": timing,
            "計画作成時刻の索引": plan_creation_times.index_path(),
            **({"計画": plans_root} if plans_root is not None else {}),
            **{f"計画{index}": spec.path for index, spec in enumerate(plan_roots)},
        },
    )
    if remote_hosts := sessions_options.get("remote_hosts"):
        # `Observations.follow_hosts`が、動いている間も接続先を設定に合わせる。 pyfltr: allow-comment(連動先)
        config_settings.save_config({**config_settings.load_config(), "remote_hosts": json.dumps(list(remote_hosts))})
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig(
            "127.0.0.1",
            28766,
            encrypted_transport=not serve_browser_transport.plain if encrypted_transport is None else encrypted_transport,
        ),
        current_state if current_state is not None else serve_state.ServeState(tmp_path),
        operations=operations if operations is not None else _BrowserOperations(tmp_path),
        agent_listing=agent_listing,
        timing_log_path=timing,
        plans_context=serve_plans.create_context(root=plans_root, roots=plan_roots or None, hostname=hostname),
        sessions_context=serve_sessions.create_context(
            hostname=hostname,
            claude_home=claude,
            codex_home=codex,
            **sessions_options,
        ),
    )
    browser_evidence.record_served_requests(app)
    return app


async def watch_retry_presses(page: playwright.async_api.Page) -> None:
    await page.evaluate(
        """() => {
          if (!window.pressedRetries) {
            document.addEventListener("click", event => {
              if (event.target.closest("button")?.textContent.includes("再取得")) {
                window.pressedRetries.push(event.target.closest("[data-failed-host]")?.dataset.failedHost ?? "");
              }
            }, true);
          }
          window.pressedRetries = [];
        }"""
    )


async def retry_pressed(page: playwright.async_api.Page, host: str = "") -> bool:
    return host in await page.evaluate("() => window.pressedRetries ?? []")
