from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from _pytest.pathlib import LOCK_TIMEOUT, make_numbered_dir_with_cleanup
from _pytest.terminal import TerminalReporter
lazy import playwright.async_api

from agent_toolkit._atk.managed_temp.paths import is_link
from agent_toolkit._common import private_directory, storage_locations
from agent_toolkit._testing import browser_fonts, isolation, network_isolation
lazy from agent_toolkit._testing import serve_browser_transport

_BROWSER_REPORTS = pytest.StashKey[dict[str, pytest.TestReport]]()
_BROWSER_EVIDENCE = pytest.StashKey[pathlib.Path]()
_BROWSER_CONTEXTS = pytest.StashKey[int]()
_BROWSER_SAVE_ERRORS = pytest.StashKey[dict[str, str]]()
_BROWSER_FAILURES = pytest.StashKey[dict[str, str]]()
_BROWSER_PHASES = {"setup": "準備", "call": "試験中", "teardown": "後始末"}


_SERVED_REQUESTS: collections.deque[dict[str, Any]] = collections.deque(maxlen=2000)
_SLOW_ANSWER_SECONDS = 1.0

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


def record_served_requests(app: Any) -> None:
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
        # 失敗した後に調べても、遅れた要求は終わっていて、待った箇所が残らない。 pyfltr: allow-comment(判断の理由)
        slow = asyncio.get_running_loop().call_later(
            _SLOW_ANSWER_SECONDS, lambda: row.update(server_while_waiting=_server_state())
        )

        async def send_recorded(message: Any) -> None:
            await send(message)
            if message["type"] == "http.response.start":
                slow.cancel()
                row["head_sent"] = time.time() * 1000
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                row["body_sent"] = time.time() * 1000

        try:
            await respond(scope, receive, send_recorded)
        finally:
            slow.cancel()
            del active[id(row)]

    app.asgi_app = recorded


def _server_state() -> str:
    """試験用のサーバーは試験と同じプロセスで動くため、応答しない要求が待つ箇所は、ここのタスクとスレッドに出る。
    pyfltr: allow-comment(判断の理由)
    """
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    # 途中の関数を止めずに全スレッドの位置を読む手段は、ほかにない。 pyfltr: allow-comment(外部制約)
    frames = sys._current_frames()  # noqa: SLF001
    threads = [f"## スレッド {names.get(ident, ident)}\n{''.join(traceback.format_stack(at))}" for ident, at in frames.items()]
    return "\n".join([*(f"## {asyncio.format_call_graph(task)}\n" for task in asyncio.all_tasks()), *threads])


def root_for_session(pytestconfig: pytest.Config) -> pathlib.Path:
    if os.environ.get("CI") and (runner_temp := os.environ.get("RUNNER_TEMP")):
        root = pathlib.Path(runner_temp)
        root.mkdir(parents=True, exist_ok=True)
        return root
    uid = os.geteuid() if os.name == "posix" else None
    prefix = f"atk-browser-evidence-{network_isolation.host_uid()}" if uid is not None else "atk-browser-evidence"
    root = pathlib.Path(tempfile.gettempdir()).resolve() / prefix
    root.mkdir(mode=private_directory.MODE, exist_ok=True)
    metadata = root.lstat()
    if (
        is_link(metadata)
        or not stat.S_ISDIR(metadata.st_mode)
        or (uid is not None and (metadata.st_uid != uid or metadata.st_mode & 0o077))
    ):
        raise pytest.UsageError(f"ブラウザー証拠の保存先には、自分だけが使う通常のディレクトリを指定してください: {root}")
    cleanup = contextlib.ExitStack()
    pytestconfig.add_cleanup(cleanup.close)
    return make_numbered_dir_with_cleanup(
        root=root, prefix="run-", keep=3, lock_timeout=LOCK_TIMEOUT, mode=private_directory.MODE, register=cleanup.callback
    )


def clear(item: pytest.Item) -> None:
    if _BROWSER_EVIDENCE in item.stash:
        del item.stash[_BROWSER_EVIDENCE]
    if _BROWSER_CONTEXTS in item.stash:
        del item.stash[_BROWSER_CONTEXTS]
    if _BROWSER_SAVE_ERRORS in item.stash:
        del item.stash[_BROWSER_SAVE_ERRORS]


def _uses_browser(item: pytest.Item) -> bool:
    return "browser" in getattr(item, "keywords", ()) or "browser_evidence_root" in getattr(item, "fixturenames", ())


def _body_succeeded(item: pytest.Item) -> bool:
    report = item.stash.get(_BROWSER_REPORTS, {}).get("call")
    return report is not None and not report.failed


def _body_running(item: pytest.Item) -> bool:
    reports = item.stash.get(_BROWSER_REPORTS, {})
    return "call" not in reports and "setup" in reports and reports["setup"].passed


def finish(item: pytest.Item, tracker_failure: pytest.TestReport | None) -> None:
    if _uses_browser(item):
        reports = item.stash.get(_BROWSER_REPORTS, {})
        if tracker_failure is not None:
            _collect_browser_failure(item, tracker_failure)
        elif not any(report.failed for report in reports.values()):
            item.config.stash.setdefault(_BROWSER_FAILURES, {}).pop(item.nodeid, None)
            if (evidence := item.stash.get(_BROWSER_EVIDENCE, None)) is not None:
                shutil.rmtree(evidence, ignore_errors=True)


@pytest.fixture(scope="session", name="browser_evidence_root")
def _browser_evidence_root_fixture(request: pytest.FixtureRequest) -> pathlib.Path:
    return root_for_session(request.config)


def fonts_root() -> pathlib.Path:
    return browser_fonts.cache_root(
        storage_locations.user_directory("XDG_CACHE_HOME", ".cache", isolation.build_host_environ())
    )


def _launch_options() -> dict[str, Any]:
    launch: dict[str, Any] = {"ignore_default_args": ["--hide-scrollbars"]}
    if sys.platform.startswith("linux"):
        fonts = fonts_root()
        browser_fonts.ensure(fonts)
        launch["env"] = browser_fonts.chromium_environment(fonts)
    return launch


@pytest_asyncio.fixture(scope="session", loop_scope="session", name="shared_serve_browser")
async def _shared_serve_browser_fixture() -> Any:
    async with playwright.async_api.async_playwright() as instance:
        browser = await instance.chromium.launch(**_launch_options())
        try:
            yield browser
        finally:
            await browser.close()


@pytest_asyncio.fixture(scope="session", loop_scope="session", name="shared_notification_browser")
async def _shared_notification_browser_fixture() -> AsyncGenerator[playwright.async_api.Browser]:
    # 通知の権限はChromium Headless Shellでは常にdeniedになる。 pyfltr: allow-comment(外部制約)
    async with playwright.async_api.async_playwright() as instance:
        browser = await instance.chromium.launch(channel="chromium", **_launch_options())
        try:
            yield browser
        finally:
            await browser.close()


@pytest_asyncio.fixture(loop_scope="session", name="notification_browser")
async def _notification_browser_fixture(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    shared_notification_browser: playwright.async_api.Browser,
    browser_evidence_root: pathlib.Path,
) -> AsyncGenerator[playwright.async_api.Browser]:
    async with recorded(request, shared_notification_browser, browser_evidence_root, monkeypatch) as browser:
        yield browser


@contextlib.asynccontextmanager
async def recorded(
    request: pytest.FixtureRequest, browser: playwright.async_api.Browser, root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[playwright.async_api.Browser]:
    evidence = pathlib.Path(tempfile.mkdtemp(prefix="browser-failure-", dir=root))
    request.node.stash[_BROWSER_EVIDENCE] = evidence
    _SERVED_REQUESTS.clear()
    create_context = browser.new_context
    contexts: list[playwright.async_api.BrowserContext] = []

    serve_browser_transport.apply(request.node, monkeypatch)
    with pytest.MonkeyPatch.context() as patch:

        async def traced_context(**kwargs: Any) -> playwright.async_api.BrowserContext:
            context = await create_context(**kwargs)
            contexts.append(context)
            request.node.stash[_BROWSER_CONTEXTS] = len(contexts)
            # 連続した画像の記録は試験のCPU時間の約3分の1を使う。
            # 操作ごとのDOMの写しと終了時の画面が残るため、画像は記録しない。 pyfltr: allow-comment(判断の理由)
            await context.tracing.start(snapshots=True, sources=True)
            close = context.close
            index = len(contexts)

            async def save_evidence(errors: dict[str, str], *, screens: bool) -> None:
                (evidence / f"{index}-server.txt").write_text(_server_state(), encoding="utf-8")
                images = []
                for number, page in enumerate(context.pages if screens else ()):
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

            async def close_with_evidence(**options: Any) -> None:
                errors = request.node.stash.setdefault(_BROWSER_SAVE_ERRORS, {})
                try:
                    if _body_succeeded(request.node):
                        await context.tracing.stop()
                    else:
                        # 本体が画面を閉じた後に失敗しても、操作ごとのDOMの写しは残る。
                        # 画面の撮影は、閉じる時間の大半を占める。 pyfltr: allow-comment(判断の理由)
                        failing = sys.exception() is not None or not _body_running(request.node)
                        await save_evidence(errors, screens=failing)
                except Exception as error:  # noqa: BLE001  # 証拠の保存失敗は記録し、終了を続ける
                    errors["PNG"] = str(error)
                    request.node.add_report_section("teardown", "ブラウザー証拠保存", str(error))
                finally:
                    try:
                        for target in (*context.pages, context):
                            await target.unroute_all(behavior="ignoreErrors")
                    except Exception as error:  # noqa: BLE001  # 差し替えを外せなくても記録し、終了と残りのコンテキストの後始末を続ける
                        request.node.add_report_section("teardown", "通信の差し替えの解除", str(error))
                    finally:
                        await close(**options)
                if context in browser.contexts:
                    raise RuntimeError("終了したはずのブラウザーコンテキストが残っています。")

            patch.setattr(context, "close", close_with_evidence)
            return context

        patch.setattr(browser, "new_context", traced_context)
        try:
            yield browser
        finally:
            for context in list(browser.contexts):
                await context.close()


def record(item: pytest.Item, report: pytest.TestReport) -> None:
    assert isinstance(report.when, str)
    reports = item.stash.setdefault(_BROWSER_REPORTS, {})
    reports[report.when] = report
    if report.when == "teardown" and _uses_browser(item) and any(phase_report.failed for phase_report in reports.values()):
        _collect_browser_failure(item)


def _collect_browser_failure(item: pytest.Item, tracker_failure: pytest.TestReport | None = None) -> None:
    rows = item.config.stash.setdefault(_BROWSER_FAILURES, {})
    reports = item.stash.get(_BROWSER_REPORTS, {})
    failures = {
        label: [reports[phase]] for phase, label in _BROWSER_PHASES.items() if phase in reports and reports[phase].failed
    }
    if tracker_failure is not None:
        failures.setdefault(_BROWSER_PHASES["teardown"], []).append(tracker_failure)
    evidence = item.stash.get(_BROWSER_EVIDENCE, None)
    labels = "・".join(failures)
    first = next(iter(failures))
    prefix = f"{item.nodeid}: {labels}（最初: {first}）"
    if evidence is None:
        rows[item.nodeid] = f"{prefix} / 証拠なし（保存先の作成前に失敗したか、証拠を取らずにブラウザーを使った）"
        return

    errors = item.stash.get(_BROWSER_SAVE_ERRORS, {}).copy()
    body = "\n".join(
        f"## {phase}\n" + "\n".join(str(r.longrepr) for r in phase_reports) + "\n" for phase, phase_reports in failures.items()
    )
    failure = evidence / "failure.txt"
    try:
        failure.write_text(f"{item.nodeid}\n\n{body}", encoding="utf-8")
    except OSError as error:
        errors[failure.name] = str(error)
        if (last_report := reports.get("teardown") or tracker_failure) is not None:
            last_report.sections.append(("ブラウザー証拠保存", str(error)))
    contexts = item.stash.get(_BROWSER_CONTEXTS, 0)
    traces = sum(
        filename not in errors and (evidence / filename).is_file()
        for filename in (f"{i}-trace.zip" for i in range(1, contexts + 1))
    )
    pngs = sum(path.name not in errors and path.is_file() for path in evidence.glob("*.png"))
    failure_status = "あり" if failure.name not in errors else "なし"
    reasons = "；".join(f"{name}: {' '.join(error.splitlines())}" for name, error in errors.items())
    missing = f" / 証拠の欠落: {reasons}" if reasons else ""
    rows[item.nodeid] = (
        f"{prefix} / failure.txt: {failure_status}, trace: {traces}/{contexts}, PNG: {pngs} / {evidence}{missing}"
    )


def summarize(terminalreporter: TerminalReporter) -> None:
    rows = terminalreporter.config.stash.get(_BROWSER_FAILURES, {})
    if not rows:
        return
    title = "ブラウザー試験の失敗"
    terminalreporter.write_sep("=", title)
    for line in rows.values():
        terminalreporter.write_line(line)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        try:
            with pathlib.Path(summary).open("a", encoding="utf-8") as output:
                output.write(f"### {title}\n\n" + "".join(f"- {line}\n" for line in rows.values()))
        except OSError as error:
            terminalreporter.write_line(f"ブラウザー試験のジョブ要約を書けない: {error}")


browser_evidence_root = _browser_evidence_root_fixture
shared_serve_browser = _shared_serve_browser_fixture
shared_notification_browser = _shared_notification_browser_fixture
notification_browser = _notification_browser_fixture
