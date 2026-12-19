"""実ブラウザーの試験の、共有のブラウザーと失敗の証拠。hookは`pytest_plugin`が呼ぶ。  pyfltr: allow-comment"""

import os
import pathlib
import shutil
import sys
from typing import Any

import playwright.async_api
import pytest
import pytest_asyncio
from _pytest.terminal import TerminalReporter

from agent_toolkit._atk import managed_temp
from agent_toolkit._common import storage_locations
from agent_toolkit._testing import browser_fonts, isolation

_BROWSER_REPORTS = pytest.StashKey[dict[str, pytest.TestReport]]()
_BROWSER_EVIDENCE = pytest.StashKey[pathlib.Path]()
_BROWSER_EVIDENCE_ROOT = pytest.StashKey[pathlib.Path]()
_BROWSER_CONTEXTS = pytest.StashKey[int]()
_BROWSER_SAVE_ERRORS = pytest.StashKey[dict[str, str]]()
_BROWSER_FAILURES = pytest.StashKey[dict[str, str]]()
_BROWSER_PHASES = {"setup": "準備", "call": "試験中", "teardown": "後始末"}


def configure(config: pytest.Config) -> None:
    # 失敗の証拠は試験の後に人が読むため、実ユーザーのmanaged-tempへ置く。  # pyfltr: allow-comment
    # 試験の実行中は実ユーザーの保存先の解決が拒否されるため、試験用の一時領域と同じく開始時に求める。  # pyfltr: allow-comment
    runner_temp = os.environ.get("RUNNER_TEMP") if os.environ.get("CI") else None
    config.stash[_BROWSER_EVIDENCE_ROOT] = pathlib.Path(runner_temp) if runner_temp else managed_temp.temp_root_path()


def clear(item: pytest.Item) -> None:
    if _BROWSER_EVIDENCE in item.stash:
        del item.stash[_BROWSER_EVIDENCE]
    if _BROWSER_CONTEXTS in item.stash:
        del item.stash[_BROWSER_CONTEXTS]
    if _BROWSER_SAVE_ERRORS in item.stash:
        del item.stash[_BROWSER_SAVE_ERRORS]


def finish(item: pytest.Item, tracker_failure: pytest.TestReport | None) -> None:
    if "browser" in getattr(item, "fixturenames", ()):
        reports = item.stash.get(_BROWSER_REPORTS, {})
        if tracker_failure is not None:
            _collect_browser_failure(item, tracker_failure)
        elif not any(report.failed for report in reports.values()):
            item.config.stash.setdefault(_BROWSER_FAILURES, {}).pop(item.nodeid, None)
            if (evidence := item.stash.get(_BROWSER_EVIDENCE, None)) is not None:
                shutil.rmtree(evidence, ignore_errors=True)


@pytest.fixture(scope="session", name="browser_evidence_root")
def _browser_evidence_root_fixture(request: pytest.FixtureRequest) -> pathlib.Path:
    root = request.config.stash[_BROWSER_EVIDENCE_ROOT]
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest_asyncio.fixture(scope="session", loop_scope="session", name="shared_serve_browser")
async def _shared_serve_browser_fixture() -> Any:
    launch: dict[str, Any] = {}
    if sys.platform.startswith("linux"):
        # pyfltr: allow-comment 文字幅に依存する判定を手元とCIで同じにするため、固定したフォントだけで描く。
        fonts = browser_fonts.cache_root(
            storage_locations.user_directory("XDG_CACHE_HOME", ".cache", isolation.build_host_environ())
        )
        browser_fonts.ensure(fonts)
        launch["env"] = browser_fonts.chromium_environment(fonts)
    async with playwright.async_api.async_playwright() as instance:
        browser = await instance.chromium.launch(**launch)
        try:
            yield browser
        finally:
            await browser.close()


def record(item: pytest.Item, report: pytest.TestReport) -> None:
    assert isinstance(report.when, str)
    reports = item.stash.setdefault(_BROWSER_REPORTS, {})
    reports[report.when] = report
    if (
        report.when == "teardown"
        and "browser" in getattr(item, "fixturenames", ())
        and any(phase_report.failed for phase_report in reports.values())
    ):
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
        rows[item.nodeid] = f"{prefix} / 証拠なし（保存先の作成前に失敗）"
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
            terminalreporter.write_line(f"ブラウザー試験のjob要約を書けない: {error}")


browser_evidence_root = _browser_evidence_root_fixture
shared_serve_browser = _shared_serve_browser_fixture
