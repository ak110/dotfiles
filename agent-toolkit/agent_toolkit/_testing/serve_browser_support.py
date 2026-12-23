import asyncio
import collections
import contextlib
import dataclasses
import datetime
import functools
import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from pathlib import Path
from typing import Any

import playwright.async_api
import pytest
import pytest_asyncio

from agent_toolkit._atk import antigravity_usage, status_resources, usage_refresh
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import config, process_loop_intervene, timings, usage_exchange, wi_operations
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.wi import attachments
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import payg_budget, state_paths, windows_job
from agent_toolkit._plan import creation_times as plan_creation_times
from agent_toolkit._testing.browser_evidence import _BROWSER_CONTEXTS, _BROWSER_EVIDENCE, _BROWSER_SAVE_ERRORS

_SERVER_START_TIMEOUT_SEC = 10.0
_READ_RETRY_TIMEOUT_SEC = 10.0
_ASYNC_CONDITION_TIMEOUT_SEC = 15.0
# pyfltr: allow-comment 画面試験で今週の始まりから経過した時間。
# pyfltr: allow-comment 使用率と週の経過率の比較（見込み・帯）が実行の曜日で変わらないよう固定する。
# pyfltr: allow-comment 30時間（経過率約17.9%）は使用率10%と20%の間で見込みの有無が分かれる位置で、
# pyfltr: allow-comment 実時計に頼った判定を毎回失敗させて気付かせる。
SCREEN_WEEK_ELAPSED = datetime.timedelta(hours=30)


_SSH_GUARD_SCRIPT = """#!/bin/sh
printf '%s\\n' "$*" >> "$(dirname "$0")/calls.log"
echo "ブラウザー検証では実ホストへSSHで接続しない" >&2
exit 255
"""


def guard_ssh(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """PATHの`ssh`を、引数を記録して失敗するだけの代わりへ置き換え、記録のパスを返す。  pyfltr: allow-comment

    serveは常駐接続・集約の親接続・設定の取得など複数の経路で`ssh`を起動するため、
    経路ごとの差し替えでは新しい経路が実ホストへ接続しうる。起動の層で一括して止める。
    """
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


def guard_process_launch(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """切り離して起動する外部プロセス（介入の`atk run-skill`など）を、記録して受け付ける代わりにする。  pyfltr: allow-comment

    `guard_ssh`と同じく起動の層で一括して止め、画面の操作から実プロセスを起動させない。
    受け付けた結果に決まるため、起動の成功の後の画面を確かめられる。記録のパスを返す。
    """
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "launches.log"

    class _Accepted:
        pid = 0

        def wait(self, timeout: float) -> int:
            del timeout
            return 0

    def start(args: list[str], **kwargs: Any) -> _Accepted:
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"args": [str(arg) for arg in args], "cwd": str(kwargs.get("cwd"))}) + "\n")
        return _Accepted()

    monkeypatch.setattr(windows_job, "start_independent_process", start)
    return log


async def _hold_route(
    route: playwright.async_api.Route,
    *,
    started: asyncio.Event,
    release: asyncio.Event,
) -> None:
    started.set()
    await release.wait()
    await route.continue_()


@contextlib.asynccontextmanager
async def _hold_event_subscription(page: playwright.async_api.Page, path: str) -> AsyncGenerator[None]:
    """画面を開く前から変更通知の購読を保留し、購読の確立による取り直しを要求の数え上げに混ぜない。  pyfltr: allow-comment

    購読の合図が初期取得の待ちの上限より遅れると、画面は取りこぼしを防ぐため本文や詳細をもう一度取得する。
    合図が間に合うかは負荷で変わるため、要求の回数を確かめる試験は数え終えるまで保留する。
    """
    started, release = asyncio.Event(), asyncio.Event()
    await page.route(f"**{path}*", functools.partial(_hold_route, started=started, release=release))
    try:
        yield
    finally:
        release.set()


class _CountedRoute:
    """経路の差し替えの応答を委ね、受けた要求の数を数える。  pyfltr: allow-comment"""

    def __init__(self, respond: Callable[[playwright.async_api.Route], Awaitable[None]]) -> None:
        self.count = 0
        self._respond = respond

    async def __call__(self, route: playwright.async_api.Route) -> None:
        self.count += 1
        await self._respond(route)


async def _wait_read_retry(*attempts: Callable[[], int], count: int = 2) -> None:
    """一時失敗した読み取りの読み直しが、差し替えの経路に届くまで待つ。  pyfltr: allow-comment

    画面は一時失敗の後に1.5秒の間隔を空けて1回だけ読み直し、その失敗の後に表示を変える。
    この間隔と2回の応答を`expect`の既定5秒に含めると、負荷で読み直しの送出が遅れた時に表示の前に打ち切られる。
    読み直しの到達を条件に待ち、表示の確認には到達の後の描画だけを残す。
    """
    try:
        async with asyncio.timeout(_READ_RETRY_TIMEOUT_SEC):
            while any(attempt() < count for attempt in attempts):
                await asyncio.sleep(0.02)
    except TimeoutError:
        reached = [attempt() for attempt in attempts]
        raise AssertionError(
            f"{_READ_RETRY_TIMEOUT_SEC}秒待っても読み直しの要求が届きません（各経路の要求の数: {reached}、期待: {count}）。"
            "画面がこの経路を一時失敗として読み直すかを確かめてください。"
        ) from None


async def _observe_screen_requests(page: playwright.async_api.Page) -> None:
    await page.add_init_script(
        """(() => {
          // completedByUrlは、同じパスへ並行する別条件の取得と区別して特定の要求の本文消費を待つ試験が使う。
          const probe = window.__screenRequests = {
            pending: 0, completed: {}, completedByUrl: {}, opened: {}, subscribed: {}, heartbeats: {}
          };
          const observed = new Set(['/api/entries', '/api/repos', '/api/sessions/list', '/api/plans/files']);
          const originalFetch = window.fetch.bind(window);
          window.fetch = async (...args) => {
            const requestUrl = new URL(args[0]?.url || args[0], location.href);
            const path = requestUrl.pathname;
            if (!observed.has(path)) return originalFetch(...args);
            probe.pending++;
            let finished = false;
            const finish = () => { if (!finished) { finished = true; probe.pending--; } };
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
              this.addEventListener('subscribed', () => { probe.subscribed[path] = (probe.subscribed[path] || 0) + 1; });
              this.addEventListener('heartbeat', () => {
                probe.heartbeats[path] = (probe.heartbeats[path] || 0) + 1;
              });
            }
          };
        })();"""
    )


async def _wait_async_condition(page: playwright.async_api.Page, predicate: str, arg: Any = None) -> None:
    """Promiseを返す判定関数が真になるまで待つ。画面の読み直しをまたいで待てる。  pyfltr: allow-comment

    `wait_for_function`は返されたPromiseそのものを真とみなし、中の結果を確かめずに直ちに成功する。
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
    """区間の終わりに、`source`（画面かService Worker）が通知を`count`件出し終えるまで待つ。  pyfltr: allow-comment

    表示の途中に`getNotifications()`を繰り返し呼ぶと、Chromiumがその通知を失うことがある（2026-12-21に40件中25件）。
    そのため通知の一覧では待たず、`showNotification`の完了を待つ。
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
    """WIの画面が変更通知を受け取れる状態（`data-connected`）になるまで待つ。  pyfltr: allow-comment

    購読の合図が遅れると、画面は一覧などを取り直した後に状態を変え、その時間は負荷で延びる。
    上限は`wait_for_function`の既定（30秒）に任せ、止まった時は購読と要求の状態を示して原因を分けられるようにする。
    """
    try:
        await page.wait_for_function("() => document.querySelector('#connection-status')?.dataset.connected === 'true'")
    except playwright.async_api.TimeoutError:
        state = await page.evaluate(
            """() => ({connected: document.querySelector('#connection-status')?.dataset.connected,
              requests: window.__screenRequests})"""
        )
        raise AssertionError(f"変更通知の購読が完了しません。画面の状態: {json.dumps(state)}") from None


async def _wait_wi_initial_load(page: playwright.async_api.Page) -> None:
    """WIの画面の初期読み込みを、購読の合図が遅れたときの取り直しと新規UWIの通知の基準の取得まで待つ。  pyfltr: allow-comment

    画面は一覧を表示した後もこれらの取得を続け、一覧を描き直す。
    接続の表示（`data-connected`）は取り直しの後に真になるが、取り直しが始める基準の取得は待たないため、
    画面を開く前に`_observe_screen_requests`で要求を観測し、処理中の取得がなくなるまで待つ。
    """
    await _wait_connected(page)
    await page.wait_for_function("() => window.__screenRequests.pending === 0")


async def _wait_screen_requests_consumed(page: playwright.async_api.Page, streams: tuple[str, ...]) -> None:
    await page.wait_for_function(
        """paths => {
          const probe = window.__screenRequests;
          // 計画・セッションはヘッダーのopen後に購読を登録する。WIの独立したSSE経路はopenで同期する。
          return probe && paths.every(path => (path === '/api/events' ? probe.opened : probe.subscribed)[path] > 0)
            && probe.pending === 0;
        }""",
        arg=list(streams),
    )


class _BrowserMutation(wi_sync.Mutation):
    def commit(self, *_args: object, **_kwargs: object) -> int | None:
        return 0


@dataclasses.dataclass(frozen=True)
class _BrowserStorage(wi_sync.Storage):
    """外部Gitとプロセス間ロックを使わず、試験内の更新を直列化する。"""

    lock: Any = dataclasses.field(default_factory=threading.RLock)

    @contextlib.contextmanager
    def mutation(
        self, private_notes: Path, *, push_pending: bool = False, skip_push: bool = False
    ) -> Generator[wi_sync.Mutation]:
        del push_pending, skip_push
        with self.lock:
            yield _BrowserMutation(private_notes, skip_push=True)


class _BrowserOperations(wi_operations.Operations):
    """製品の更新処理を通し、画面の待機制御と呼び出し記録を付加する。"""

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

    def background_sync(self, begin: Callable[[], bool]) -> bool | None:
        return False if begin() else None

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

    def answer_uwi(
        self,
        filename: str,
        answer: str,
        expected_content: str | None = None,
        state: str | None = None,
        *,
        edit_latest: bool = True,
        attachment_changes: attachments.Changes | None = None,
    ) -> bool:
        self.answer_calls += 1
        return super().answer_uwi(
            filename, answer, expected_content, state, edit_latest=edit_latest, attachment_changes=attachment_changes
        )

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


@contextlib.contextmanager
def _held_port() -> Generator[tuple[socket.socket, int]]:
    """ポート0でbindしたソケットを試験の間保持し、ソケットと割り当てられたポートを返す。

    空きポートを調べて手放してからbindすると、その間に並列の他の試験が同じポートを取り、bindが失敗する。
    サーバーへは`_bind_target`で複製を渡し、保持している間は他に同じポートを取らせない。
    待ち受けはサーバーが始めるため、`_wait_for_server`の接続はサーバーの起動を示す。

    pyfltr: allow-comment
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        yield held, int(held.getsockname()[1])


def _bind_target(held: socket.socket) -> str:
    """`app.run_task`へ渡すbindを返す。hypercornは渡した記述子を閉じるため、起動ごとに複製を渡す。  pyfltr: allow-comment"""
    return f"fd://{held.dup().detach()}"


async def _wait_for_server(port: int) -> None:
    deadline = asyncio.get_running_loop().time() + _SERVER_START_TIMEOUT_SEC
    while True:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError as error:
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("テスト用サーバーが起動しませんでした") from error
            await asyncio.sleep(0.01)
            continue
        writer.close()
        await writer.wait_closed()
        del reader
        return


def _no_registered_repositories(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    assert command[-4:] == ["config", "repos", "list", "--json"], command
    return subprocess.CompletedProcess(command, 0, "{}", "")


@pytest_asyncio.fixture(loop_scope="session", name="browser")
async def _browser_fixture(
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
        pytest.skip("browser試験はSSHを遮断できるPOSIXだけで実行する（CIのbrowser-e2eはubuntu）")
    guard_ssh(tmp_path_factory.mktemp("ssh-guard"), monkeypatch)
    guard_process_launch(tmp_path_factory.mktemp("launch-guard"), monkeypatch)
    evidence = Path(tempfile.mkdtemp(prefix="browser-failure-", dir=browser_evidence_root))
    request.node.stash[_BROWSER_EVIDENCE] = evidence
    _SERVED_REQUESTS.clear()
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_options: [])
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: [])
    # pyfltr: allow-comment process-loop画面は表示時に介入の対象リポジトリを読む。実ホストのatkを起動せず、登録なしとして返す。
    # pyfltr: allow-comment 対象を使う試験は、process_loop_intervene_testの_Launchesで登録を差し替える。
    monkeypatch.setattr(process_loop_intervene, "run_with_timeout", _no_registered_repositories)
    browser = shared_serve_browser
    create_context = browser.new_context
    contexts: list[playwright.async_api.BrowserContext] = []

    async def traced_context(**kwargs: Any) -> playwright.async_api.BrowserContext:
        context = await create_context(**kwargs)
        contexts.append(context)
        request.node.stash[_BROWSER_CONTEXTS] = len(contexts)
        # 連続した画像の記録は試験のCPU時間の約3分の1を使う。  pyfltr: allow-comment
        # 操作ごとのDOMの写しと終了時の画面が残るため、画像は記録しない。  pyfltr: allow-comment
        await context.tracing.start(snapshots=True, sources=True)
        close = context.close
        index = len(contexts)

        async def close_with_evidence(**options: Any) -> None:
            errors = request.node.stash.setdefault(_BROWSER_SAVE_ERRORS, {})
            try:
                images = []
                for number, page in enumerate(context.pages):
                    # pyfltr: allow-comment evaluateには期限がなく、画面が確認の窓などで止まっていると戻らない。
                    with contextlib.suppress(playwright.async_api.Error, TimeoutError):
                        images.append(await asyncio.wait_for(page.evaluate(_IMAGE_STATE_SCRIPT), 30))
                    png = f"{index}-{number}.png"
                    try:
                        await page.screenshot(path=evidence / png)
                    except Exception as error:  # noqa: BLE001  # 証拠の保存失敗は記録し、残りの証拠の保存と終了を続ける
                        errors[png] = str(error)
                (evidence / f"{index}-requests.json").write_text(
                    json.dumps({"served": list(_SERVED_REQUESTS), "pages": images}, ensure_ascii=False, indent=1),
                    encoding="utf-8",
                )
                trace = f"{index}-trace.zip"
                try:
                    await context.tracing.stop(path=evidence / trace)
                except Exception as error:  # noqa: BLE001  # 証拠の保存失敗は記録し、残りの証拠の保存と終了を続ける
                    errors[trace] = str(error)
                    request.node.add_report_section("teardown", "ブラウザー証拠保存", str(error))
            except Exception as error:  # noqa: BLE001  # 証拠の保存失敗は記録し、終了を続ける
                errors["PNG"] = str(error)
                request.node.add_report_section("teardown", "ブラウザー証拠保存", str(error))
            finally:
                try:
                    # 残った差し替えの失敗は、ブラウザーを共有する次の試験の操作で例外になる。  pyfltr: allow-comment
                    for target in (*context.pages, context):
                        await target.unroute_all(behavior="ignoreErrors")
                except Exception as error:  # noqa: BLE001  # 差し替えを外せなくても記録し、終了と残りのcontextの後始末を続ける
                    request.node.add_report_section("teardown", "通信の差し替えの解除", str(error))
                finally:
                    await close(**options)
            if context in browser.contexts:
                raise RuntimeError("終了したはずのブラウザーコンテキストが残っています。")

        monkeypatch.setattr(context, "close", close_with_evidence)
        return context

    monkeypatch.setattr(browser, "new_context", traced_context)
    try:
        yield browser
    finally:
        for context in list(browser.contexts):
            await context.close()


_SERVED_REQUESTS: collections.deque[dict[str, Any]] = collections.deque(maxlen=2000)
"""試験用サーバーが受けた要求の送信の記録。画面の遅れが、サーバー・接続・ブラウザーのどこで起きたかを分ける。
pyfltr: allow-comment"""

# pyfltr: allow-comment 画像の状態と、画像の要求の時刻。時刻はサーバーの記録と同じepochミリ秒にそろえる。
_IMAGE_STATE_SCRIPT = """() => ({
  images: [...document.images].map(image => ({
    src: image.currentSrc || image.src, loading: image.loading, complete: image.complete,
    naturalWidth: image.naturalWidth, visible: image.checkVisibility(), box: image.getBoundingClientRect().toJSON(),
  })),
  requests: performance.getEntriesByType("resource").filter(entry => entry.initiatorType === "img").map(entry => ({
    url: entry.name, ...Object.fromEntries(["startTime", "requestStart", "responseStart", "responseEnd"].map(
      key => [key, entry[key] && performance.timeOrigin + entry[key]])),
  })),
})"""


def _record_served_requests(app: Any) -> None:
    """要求ごとに、開始・応答の先頭・本文の送信の終わりの時刻と、開始時に応答中だった要求を記録する。  pyfltr: allow-comment"""
    respond = app.asgi_app
    active: dict[int, str] = {}

    async def recorded(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await respond(scope, receive, send)
            return
        row: dict[str, Any] = {
            "path": scope["path"],
            "client": scope.get("client"),
            "active": list(active.values()),
            "started": time.time() * 1000,
        }
        _SERVED_REQUESTS.append(row)
        active[id(row)] = scope["path"]

        async def send_recorded(message: Any) -> None:
            await send(message)
            if message["type"] == "http.response.start":
                row["head_sent"] = time.time() * 1000
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                row["body_sent"] = time.time() * 1000

        try:
            await respond(scope, receive, send_recorded)
        finally:
            del active[id(row)]

    app.asgi_app = recorded


async def press_usage_refresh(page: playwright.async_api.Page) -> None:
    """利用枠の「再取得」を、受け付けられる時に1回だけ押す。

    画面は、最初の読み込みと、前の「再取得」が終わるまでの押下を受け付けない。
    `click()`は、押せるかの確認と押下の間にその状態へ変わると、押下が失われたまま成功する。

    pyfltr: allow-comment
    """
    button = page.locator("#usage-refresh")
    while not await button.evaluate("node => node.getAttribute('aria-disabled') !== 'true' && (node.click(), true)"):
        await asyncio.sleep(0.02)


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
    """従量課金の週の境界を、現在時刻が週の始まりから`SCREEN_WEEK_ELAPSED`の位置になるようずらす。  pyfltr: allow-comment

    週の長さは変えず境界だけを動かすため、引数の時刻から週を求める呼び出しも同じ境界を使う。
    実際の日曜0時（日本時間）の境界が要る試験は`real_payg_week`のmarkerで選ぶ。
    """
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


def _isolate_screen_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plan_creation_times, "index_path", lambda: tmp_path / "cache" / "index.json")
    _isolate_process_loop_pressure(monkeypatch)
    # どの画面を開いても従量課金を裏で取得するため、換算レートの外部照会をすべての画面試験で止める。  # pyfltr: allow-comment
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)


@contextlib.asynccontextmanager
async def _serve(
    app: Any,
    browser: playwright.async_api.Browser,
) -> AsyncGenerator[tuple[playwright.async_api.BrowserContext, playwright.async_api.Page, int]]:
    with _held_port() as (held, port):
        shutdown = asyncio.Event()

        async def shutdown_trigger() -> None:
            await shutdown.wait()

        server_task = asyncio.create_task(app.run_task(_bind_target(held), shutdown_trigger=shutdown_trigger))
        context = None
        try:
            await _wait_for_server(port)
            # 画面の時刻はブラウザーのローカル時刻で出すため、期待値が定まるよう固定する。 pyfltr: allow-comment
            context = await browser.new_context(timezone_id="Asia/Tokyo")
            await context.grant_permissions(["clipboard-read", "clipboard-write"], origin=f"http://127.0.0.1:{port}")
            page = await context.new_page()
            yield context, page, port
        finally:
            try:
                if context is not None:
                    await context.close()
            finally:
                shutdown.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await server_task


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
    encrypted_transport: bool = False,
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
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766, encrypted_transport=encrypted_transport),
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
    _record_served_requests(app)
    return app


async def watch_retry_presses(page: playwright.async_api.Page) -> None:
    """`再取得`のボタンを押した記録を空にし、以後の押下を記録する。

    画面は失敗を自動でも読み直す。押す前に応答を回復させると、ボタンが先に消えて試験が落ちる。
    応答は`retry_pressed`が真になってから回復させる。  pyfltr: allow-comment
    """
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
    """`watch_retry_presses`の後に、hostの`再取得`が押されたかを返す。空文字列はホスト別でないボタン。  pyfltr: allow-comment"""
    return host in await page.evaluate("() => window.pressedRetries ?? []")
