"""起動時に登録する共通fixture。自動の差し替えは元のディレクトリ境界だけへ適用する。

package collectorが収集順で再生成されても、fixtureの登録を失わないようにする。
上流pytestの修正採用後の撤去条件はdocs/development/design-packages-test-isolation.mdに記す。
"""

import asyncio
import contextlib
import datetime
import json
import math
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Iterator
from multiprocessing import resource_tracker
from types import FrameType
from typing import Any

import playwright.async_api
import psutil
import pytest
import pytest_asyncio
import watchdog.observers
import watchdog.observers.polling
from _pytest.terminal import TerminalReporter
from pyfltr.colloquial import check as _colloquial_check
from pyfltr.command import execution_slot

import agent_toolkit
from agent_toolkit._agents_server import api_credits, claude, claude_stream, launch_requests
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import managed_temp, usage_refresh
from agent_toolkit._atk import orchestrator as _orchestrator
from agent_toolkit._atk.managed_temp import sweep
from agent_toolkit._common import codex_models, payg_budget, plugin_environment, process_scan, process_tree, short_pytest
from agent_toolkit._common import wait_schedule as _wait_schedule
from agent_toolkit._git import command as _git_command
from agent_toolkit._hooks import notice
from agent_toolkit._hooks import transcript_scan as _transcript_scan
from agent_toolkit._plan import creation_times as plan_creation_times
from agent_toolkit._testing import (
    agents_server_fixtures,
    cpu_accounting,
    isolation,
    pytest_cpu_budget,
    pytest_timeout_floor,
    resource_diagnostics,
    session_evidence_support,
    xdist_stop,
)
from agent_toolkit._testing import git_repository as _git_repository
from agent_toolkit._testing.logging_support import isolated_agents_server_logging
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules
from agent_toolkit._testing.wi_mutations_support import _AGENT_ENVIRONMENT_VARIABLES
from pytools._internal import pytest_verification_area

local_time_jst = session_evidence_support.local_time_jst

_BROWSER_REPORTS = pytest.StashKey[dict[str, pytest.TestReport]]()
_BROWSER_EVIDENCE = pytest.StashKey[pathlib.Path]()
_BROWSER_CONTEXTS = pytest.StashKey[int]()
_BROWSER_SAVE_ERRORS = pytest.StashKey[dict[str, str]]()
_BROWSER_FAILURES = pytest.StashKey[dict[str, str]]()
_SHORT_RUN = pytest.StashKey[bool]()
_BROWSER_PHASES = {"setup": "準備", "call": "試験中", "teardown": "後始末"}


def pytest_sessionstart(session: pytest.Session) -> None:
    cpu_accounting.start(session)


def pytest_sessionfinish(session: pytest.Session) -> None:
    cpu_accounting.stop(session)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, object, object]:
    if _BROWSER_EVIDENCE in item.stash:
        del item.stash[_BROWSER_EVIDENCE]
    if _BROWSER_CONTEXTS in item.stash:
        del item.stash[_BROWSER_CONTEXTS]
    if _BROWSER_SAVE_ERRORS in item.stash:
        del item.stash[_BROWSER_SAVE_ERRORS]
    return (yield from pytest_cpu_budget.measure(item, "setup"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, object, object]:
    """待機時間や子プロセスCPUを含めず本体を計測する。"""
    return (yield from pytest_cpu_budget.measure(item, "call"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, object, object]:
    return (yield from pytest_cpu_budget.measure(item, "teardown"))


@pytest.hookimpl(wrapper=True, optionalhook=True)
def pytest_timeout_set_timer(item: pytest.Item, settings: Any) -> Generator[None, object, object]:
    """包んだハンドラーは外さない。pytest-timeoutの`cancel`が試験の終わりにSIGALRMのハンドラーを既定へ戻す。

    pyfltr: allow-comment
    """
    del item
    result = yield
    if settings.method == "signal":
        _report_awaited_tasks_on_timeout()
        cpu_accounting.defer_timeout_alarm_outside_gc()
    return result


def _report_awaited_tasks_on_timeout() -> None:
    """時間切れの時、主threadで動くイベントループの各タスクが待っている箇所を標準エラーへ出す。

    pytest-timeoutのstack出力は、非同期の試験ではイベントループのselect待ちしか示さない。
    試験の中で個別の短い期限を掛けずに、時間切れの報告から何を待っていたかを読めるようにする。

    pyfltr: allow-comment
    """
    handler = signal.getsignal(signal.SIGALRM)
    if not callable(handler):
        return
    original: Callable[[int, FrameType | None], Any] = handler

    def reporting(signum: int, frame: FrameType | None) -> Any:
        loop = asyncio._get_running_loop()  # pylint: disable=protected-access
        if loop is not None:
            for task in asyncio.all_tasks(loop):
                sys.stderr.write(asyncio.format_call_graph(task))
        return original(signum, frame)

    signal.signal(signal.SIGALRM, reporting)


def _tracker_state() -> tuple[int | None, float | None, bool]:
    pid = getattr(resource_tracker._resource_tracker, "_pid", None)  # pylint: disable=protected-access
    if pid is None:
        return None, None, False
    try:
        process = psutil.Process(pid)
        return (
            pid,
            process.create_time(),
            process.is_running() and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD),
        )
    except psutil.NoSuchProcess:
        return pid, None, False


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None, object, object]:
    del nextitem
    before = _tracker_state()
    result = yield
    after = _tracker_state()
    tracker_failure = None
    if (before[2] and (before[:2] != after[:2] or not after[2])) or (
        after[0] is not None and not after[2] and before[:2] != after[:2]
    ):
        tracker_failure = pytest.TestReport(
            nodeid=item.nodeid,
            location=item.location,
            keywords={},
            outcome="failed",
            longrepr=f"resource_tracker生存検査: {item.nodeid}: before={before}, after={after}",
            when="teardown",
            sections=(),
            duration=0,
        )
        item.ihook.pytest_runtest_logreport(report=tracker_failure)
    if "browser" in getattr(item, "fixturenames", ()):
        reports = item.stash.get(_BROWSER_REPORTS, {})
        if tracker_failure is not None:
            _collect_browser_failure(item, tracker_failure)
        elif not any(report.failed for report in reports.values()):
            item.config.stash.setdefault(_BROWSER_FAILURES, {}).pop(item.nodeid, None)
            if (evidence := item.stash.get(_BROWSER_EVIDENCE, None)) is not None:
                shutil.rmtree(evidence, ignore_errors=True)
    return result


@pytest.fixture(scope="session", name="browser_evidence_root")
def _browser_evidence_root() -> pathlib.Path:
    root = (
        pathlib.Path(os.environ["RUNNER_TEMP"])
        if os.environ.get("CI") and os.environ.get("RUNNER_TEMP")
        else managed_temp.temp_root_path()
    )
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest_asyncio.fixture(scope="session", loop_scope="session", name="shared_serve_browser")
async def _shared_serve_browser() -> Any:
    async with playwright.async_api.async_playwright() as instance:
        browser = await instance.chromium.launch()
        try:
            yield browser
        finally:
            await browser.close()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[Any]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """fixture終了時にも本体の失敗理由を参照できるようにする。"""
    del call
    report = yield
    pytest_cpu_budget.apply_report(item, report)
    assert isinstance(report.when, str)
    reports = item.stash.setdefault(_BROWSER_REPORTS, {})
    reports[report.when] = report
    if (
        report.when == "teardown"
        and "browser" in getattr(item, "fixturenames", ())
        and any(phase_report.failed for phase_report in reports.values())
    ):
        _collect_browser_failure(item)
    return report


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


def pytest_terminal_summary(terminalreporter: TerminalReporter) -> None:
    pytest_cpu_budget.summarize_warnings(terminalreporter)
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


_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]
_ORIGINAL_WAIT_FOR_END_TURN = _transcript_scan.wait_for_end_turn

_FIXED_TERMINAL_WIDTH = 200


class _StubPluginReloader:
    updated = False
    resource_root = None

    def __init__(self, options: dict[str, Any], _loop: asyncio.AbstractEventLoop) -> None:
        options.setdefault("plugins", [{"type": "local", "path": str(claude.plugin_roots.SERVER_PLUGIN_ROOT)}])
        # 外部CLIを起動しないため、所有タスクへ引き渡す未回収の子孫は無い。
        self.unreclaimed: list[Any] = []

    async def prepare(self) -> None:
        pass

    async def wait_for_change(self) -> None:
        await asyncio.Event().wait()

    async def reload_if_idle(self, _client: Any, _session: Any) -> None:
        pass

    def request_reload(self) -> None:
        pass

    async def close(self, *, retain_input: bool = False) -> None:
        del retain_input


@pytest.fixture(autouse=True)
def _isolate_claude_plugin_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    """実監視の試験はclaude_pluginsの実クラスを明示的に使う。"""
    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", _StubPluginReloader)


class _TestPollingObserver(watchdog.observers.polling.PollingObserver):
    def __init__(self, timeout: float = 0.05, **kwargs: Any) -> None:
        super().__init__(timeout=timeout, **kwargs)


@pytest.fixture(autouse=True)
def _launch_follows_patched_subprocess_run(monkeypatch: pytest.MonkeyPatch) -> None:
    original_run = subprocess.run

    def follow(launch: Callable[..., Any]) -> Callable[..., Any]:
        def launch_or_patched_run(command: list[str], **kwargs: Any) -> Any:
            if subprocess.run is original_run:
                return launch(command, **kwargs)

            return subprocess.run(command, **kwargs)  # noqa: PLW1510  # pylint: disable=subprocess-run-check

        return launch_or_patched_run

    for module in (_git_command, _orchestrator):
        monkeypatch.setattr(module, "_launch", follow(module._launch))  # pylint: disable=protected-access


@pytest.fixture(autouse=True)
def _observer_without_inotify(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """試験が使う`watchdog.observers.Observer`を、inotifyなどOSの通知資源を使わないポーリング監視へ差し替える。

    watchdogが標準で選ぶObserver（Linuxでは`InotifyObserver`）は監視先ごとにinotifyのインスタンスを確保し、
    その上限はOSアカウント全体で並行レーンの検証や常駐の`atk serve`と共有される。上限に達すると、
    変更と無関係な試験の合否が実行環境で変わる。OSの通知そのものや監視資源の解放を確かめる試験だけが
    `@pytest.mark.real_observer`を付けて実Observerを使い、その宣言が資源依存の一覧になる。
    ポーリング監視は更新時刻とサイズの差で変更を検知する。更新時刻が1秒単位のファイルシステム（ext3など）では、
    同じ秒の中で同じサイズのまま書き換えると検知しないため、変更を確かめる試験はサイズの異なる内容を書く。
    """
    if request.node.get_closest_marker("real_observer") is None:
        monkeypatch.setattr(watchdog.observers, "Observer", _TestPollingObserver)


def _target_plugin_root(config: pytest.Config) -> pathlib.Path | None:
    root = config.rootpath.resolve()
    if (root / "agent_toolkit" / "__init__.py").is_file():
        return root
    candidate = root / "agent-toolkit"
    return candidate if (candidate / "agent_toolkit" / "__init__.py").is_file() else None


def _validate_import_root(config: pytest.Config) -> None:
    target = _target_plugin_root(config)
    if target is None:
        return
    loaded = pathlib.Path(agent_toolkit.__file__).resolve().parent.parent
    if loaded != target:
        raise pytest.UsageError(
            "agent_toolkitの読込元が対象worktreeと異なる: "
            f"loaded={loaded}, target={target}。PYTHONPATH と UV_PYTHON を解除し、"
            "対象worktreeをカレントディレクトリにして "
            "`uv run --frozen pytest <対象試験>` を再実行する。"
        )


_WAIT_SCHEDULE_ENVIRONMENT_NAMES = (
    "FORCE_PROMPT_CACHING_5M",
    "CLAUDE_CODE_PROMPT_CACHE_TTL",
    "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL",
    "ENABLE_PROMPT_CACHING_1H",
    "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
)


def _notify_slot_wait(owner: execution_slot.SlotOwner | None) -> None:
    """実行枠の待機を始めたことを、保持者の情報とともに標準エラーへ1回出力する。

    出力が無いまま待つと、呼出元は待機と停止を区別できない。示す情報はpyfltrの`execution-slot`の警告とそろえる。
    """
    if owner is None:
        holder = "保持者の記録を読めない"
    else:
        holder = f"label={owner.label}、pid={owner.pid}、cwd={owner.cwd}、acquired_at={owner.acquired_at}"
    print(
        f"pytest: 同じOSアカウントで別の検証が実行枠を保持しているため（{holder}）、その解放を待ってから試験を実行する。"
        "待機時間は試験の処理時間に含まれない",
        file=sys.stderr,
        flush=True,
    )


def pytest_ignore_collect(collection_path: pathlib.Path, config: pytest.Config) -> bool | None:
    """`-m windows`の実行では、`windows` markerを書いていない試験モジュールを読み込まない。

    Windows CIの「Windows境界テスト」はリポジトリ全体から`windows` markerの試験を選ぶ。
    選ばれない試験モジュールにはPOSIX専用の値をimport時に使うものがあり、Windowsでは読み込むだけで収集が失敗するため、
    markerによる選択の前に、本文にmarkerの記述があるモジュールだけを読み込む。
    """
    if config.getoption("markexpr") != "windows" or not collection_path.name.endswith("_test.py"):
        return None
    return "pytest.mark.windows" not in collection_path.read_text(encoding="utf-8")


def reclaim_stale_pytest_fixtures() -> list[pathlib.Path]:
    """作成プロセスが終了した`pytest-fixtures-*`を回収し、回収したパスを返す。

    異常終了したpytestの領域は正常終了時の後始末が働かず、7日の期限まで残る。実行中のpytestの領域を
    消すと試験が壊れるため、作成プロセスの終了を確認できた領域に限る。識別の記録が無い領域は、
    作成途中か従来形式の領域かを区別できないので期限の掃引へ任せる。
    """
    try:
        root = managed_temp.temp_root_path()
        candidates = sorted(root.glob("pytest-fixtures-*"))
    except OSError, managed_temp.ManagedTempError:
        return []
    reclaimed: list[pathlib.Path] = []
    for area in candidates:
        try:
            if (
                area.is_symlink()
                or not area.is_dir()
                or sweep.owner_alive((area / sweep.OWNER_FILE).read_text(encoding="ascii"))
            ):
                continue
            managed_temp.cleanup_managed_temp(area)
            reclaimed.append(area)
        except OSError, managed_temp.ManagedTempError:
            continue
    return reclaimed


def _claim_verification_basetemp(config: pytest.Config) -> None:
    effective = config.option.basetemp or ""
    supplied = pytest_verification_area.basetemps(config.invocation_params.args)
    if not any(pytest_verification_area.reserved(value) for value in [effective, *supplied]):
        return
    if (
        supplied != [effective]
        or os.environ.get("PYTEST_ADDOPTS", "").strip()
        or pytest_verification_area.basetemps(config.getini("addopts"))
    ):
        raise pytest.UsageError("専用--basetempは設定やPYTEST_ADDOPTSで追加せず、起動引数に1回だけ指定する")
    try:
        pytest_verification_area.claim(pytest_verification_area.fixtures(effective))
    except (ValueError, OSError) as error:
        raise pytest.UsageError(f"pytestの専用領域を確保できない: {error}") from error


def _configured_markexpr(config: pytest.Config) -> str:
    addopts = config.getini("addopts")
    for index, token in enumerate(addopts):
        if token == "-m" and index + 1 < len(addopts):
            return addopts[index + 1]
    return ""


def _is_short_run(config: pytest.Config) -> bool:
    """少数の試験だけを指定した最外側の実行かを返す。判定の基準は`short_pytest`にある。  pyfltr: allow-comment"""
    return (
        not hasattr(config, "workerinput")
        and not config.option.collectonly
        and config.args_source is pytest.Config.ArgsSource.ARGS
        and config.getoption("markexpr") == _configured_markexpr(config)
        and not config.getoption("test_shard")
        and not config.getoption("override_ini")
        and not short_pytest.requests_workers(config.invocation_params.args)
        and short_pytest.targets_are_short(config.args, config.invocation_params.dir, config.rootpath)
        and short_pytest.ancestor_slot_directory() is None
    )


@pytest.hookimpl(wrapper=True)
def pytest_cmdline_main(config: pytest.Config) -> Generator[None, object, object]:
    """xdistがworker数を確定する前に、少数の試験の実行を判定し、workerを使わない設定にする。  pyfltr: allow-comment

    判定の結果は`pytest_configure`が取る枠の種類に使う。
    """
    # `atk run-command`が専用の枠で起動したpytestは枠を継承するため、判定によらずworkerを使わせない。  pyfltr: allow-comment
    launched = not hasattr(config, "workerinput") and short_pytest.take_launch_mark()
    short = launched or _is_short_run(config)
    config.stash[_SHORT_RUN] = short
    if short:
        config.option.numprocesses = 0
    return (yield)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """共有検証の所有と一時領域をpytestの寿命へ結び、配布CLIの依存環境の保存先を固定する。

    HOMEやキャッシュを一時ディレクトリへ向けたテストから起動すると、未指定ではテストごとに環境を構築し直す。
    保存先そのものを検証するテストは、明示した環境の辞書か`delenv`で上書きする。
    """
    _validate_import_root(config)
    pytest_cpu_budget.configure(config)
    if not config.pluginmanager.is_registered(xdist_stop):
        config.pluginmanager.register(xdist_stop, "dotfiles-xdist-stop")
    if not config.pluginmanager.is_registered(pytest_timeout_floor):
        config.pluginmanager.register(pytest_timeout_floor, "dotfiles-timeout-floor")
    # 不正な分割指定は、xdistのworkerが収集を始める前に1回だけ報告する。
    if (shard := config.getoption("test_shard")) is not None:
        _parse_test_shard(shard)
    os.environ.setdefault(plugin_environment.RUNTIME_DATA_ENV, str(plugin_environment.runtime_data(os.environ)))
    # 試験が起動する子プロセスの`atk`が、実ディスクの空き不足で他の試験の領域を回収しないよう、環境変数で継承させて止める。
    os.environ.setdefault(sweep.MIN_FREE_RATIO_ENV, "0")
    stack = contextlib.ExitStack()
    config.add_cleanup(stack.close)
    worker = hasattr(config, "workerinput")
    if not worker and config.option.basetemp is not None:
        _claim_verification_basetemp(config)
    # 最外側のpytestは開始から子孫の回収まで実行枠を保持し、試験の途中では待機者へ譲らない。
    # workerと入れ子の実行は、共有APIが祖先の所有を検証して継承する。
    # 収集だけの実行（`--collect-only`）は試験を実行せず、枠が守る外部ツールも起動しないため、枠を取らない。
    # 少数の試験だけを指定した実行は、共有実行枠ではなく専用の枠を取り、長い検証の終わりを待たない。  pyfltr: allow-comment
    if not config.option.collectonly:
        hold = short_pytest.hold if short_pytest.uses_short_slot(config.stash.get(_SHORT_RUN, False)) else execution_slot.hold
        stack.enter_context(
            hold(label="pytest", on_wait=_notify_slot_wait, should_abort=resource_diagnostics.slot_wait_probe())
        )
    previous_children = set(process_tree.collect_descendants(os.getpid()))
    resource_environment = {
        name: os.environ.get(name)
        for name in ("HOME", "USERPROFILE", "XDG_STATE_HOME", "XDG_CACHE_HOME", "LOCALAPPDATA", "APPDATA")
    }
    directory = None
    if not worker and config.option.basetemp is None:
        reclaim_stale_pytest_fixtures()
        directory = managed_temp.create_managed_temp("pytest-fixtures")
        (directory / sweep.OWNER_FILE).write_text(sweep.owner_token(), encoding="ascii")
        # pytestは開始時にbasetempを削除して作成し直すため、作成した領域の子を初期化対象にする。
        config.option.basetemp = str(directory / "fixtures")

    def release_resources() -> None:
        # multiprocessingのresource_trackerは同じインタープリターが終了まで使う補助プロセスであり、
        # pytestの終了で書込側のpipeが閉じると自ら終了する。先に停止すると、終了時の資源解放が
        # trackerの死亡を検出して再起動し、未解放の資源を報告する警告（`process died unexpectedly, relaunching`）を出力する。
        # 起動PIDは公開APIを持たないため、標準ライブラリの内部属性から読む。
        tracker = getattr(resource_tracker._resource_tracker, "_pid", None)  # pylint: disable=protected-access
        children = [
            child
            for child in process_tree.collect_descendants(os.getpid())
            if child not in previous_children and child.pid != tracker
        ]
        diagnostic_pids = [os.getpid(), *[child.pid for child in children]]
        before = [process_scan.identity(pid) for pid in diagnostic_pids] if sys.platform == "win32" else []
        if sys.platform == "win32":
            print(
                f"pytest資源回収開始: at={datetime.datetime.now(datetime.UTC).isoformat()} "
                f"pytest_pid={os.getpid()} owned={before}",
                file=sys.stderr,
                flush=True,
            )
        try:
            residual = process_tree.reclaim_descendants(children)
            if residual:
                raise pytest.UsageError(
                    "pytestの子孫を回収できない: " + "; ".join(residual) + "; 対象の終了を確認してから一時領域を回収する"
                )
            if directory is not None:
                with pytest.MonkeyPatch.context() as patch:
                    for name, value in resource_environment.items():
                        if value is None:
                            patch.delenv(name, raising=False)
                        else:
                            patch.setenv(name, value)
                    managed_temp.cleanup_managed_temp(directory)
        except Exception as error:
            # 診断の出力先が閉じている場合も、元の回収失敗をそのまま再送出する。
            with contextlib.suppress(Exception):
                resource_diagnostics.report_cleanup_failure(
                    error,
                    directory=directory,
                    before=before,
                    after=[process_scan.identity(pid) for pid in diagnostic_pids],
                )
            raise
        if sys.platform == "win32":
            print(
                f"pytest資源回収完了: at={datetime.datetime.now(datetime.UTC).isoformat()} pytest_pid={os.getpid()}",
                file=sys.stderr,
                flush=True,
            )

    stack.callback(release_resources)


def pytest_addoption(parser: pytest.Parser) -> None:
    pytest_cpu_budget.add_options(parser)
    parser.addoption(
        "--test-shard",
        metavar="INDEX/COUNT",
        default=None,
        help="収集した試験を記録所要でCOUNT個へ均衡配分し、INDEX番目（1始まり）だけを実行する",
    )


def _parse_test_shard(value: str) -> tuple[int, int]:
    index_text, separator, count_text = value.partition("/")
    if separator and index_text.isdecimal() and count_text.isdecimal():
        index, count = int(index_text), int(count_text)
        if 1 <= index <= count:
            return index - 1, count
    raise pytest.UsageError(
        f"--test-shardの値が不正です: {value!r}。1以上COUNT以下のINDEXを`--test-shard=INDEX/COUNT`の形で指定してください"
    )


def _assign_test_shards(nodeids: list[str], durations: dict[str, float], count: int) -> dict[str, int]:
    if not isinstance(durations, dict) or any(
        not isinstance(nodeid, str)
        or not nodeid
        or isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
        for nodeid, value in durations.items()
    ):
        raise pytest.UsageError("test_durations.jsonの所要が不正です。正の有限値で再生成してください")
    default = sum(durations.values()) / len(durations) if durations else 1.0
    totals = [0.0] * count
    assignments: dict[str, int] = {}
    for nodeid in sorted(nodeids, key=lambda nodeid: (-durations.get(nodeid, default), nodeid)):
        shard = min(range(count), key=lambda index: (totals[index], index))
        assignments[nodeid] = shard
        totals[shard] += durations.get(nodeid, default)
    return assignments


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    pytest_cpu_budget.set_limits(config, items)
    value = config.getoption("test_shard")
    if value is None:
        return
    index, count = _parse_test_shard(value)
    path = pathlib.Path(__file__).with_name("test_durations.json")
    durations = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    assignments = _assign_test_shards([item.nodeid for item in items], durations, count)
    selected: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    for item in items:
        shard = assignments[item.nodeid]
        (selected if shard == index else deselected).append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected


@pytest.hookimpl(wrapper=True)
def pytest_collection(session: pytest.Session) -> Generator[None, object, object]:
    basetemp = session.config.option.basetemp
    if basetemp is None:
        raise pytest.UsageError("収集時のホームを隔離するbasetempが未設定です。--basetempを指定して再実行してください")
    with isolation.import_time_home(pathlib.Path(basetemp) / "import-time-home"):
        return (yield)


@pytest.fixture(autouse=True)
def _reclaim_agents_server_logging(request: pytest.FixtureRequest) -> Iterator[None]:
    """診断ログ設定を呼んだテストのhandlerを、そのテストの終了時に回収してloggerの設定を戻す。

    `configure_logging`の標準エラー向けhandlerは構築時の`sys.stderr`（試験中はpytestの取り込み用stream）を保持する。
    回収しないと、streamが閉じた後も後続のテストの警告がそのhandlerへ届き、書込に失敗する。
    """
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        yield
        return
    with isolated_agents_server_logging():
        yield


@pytest.fixture(autouse=True)
def _clear_wait_schedule_environment(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    for name in _WAIT_SCHEDULE_ENVIRONMENT_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _single_execution_slot_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """試験が起動する検証を、実行枠1つの構成で動かす。

    pyfltr 3.30.0以降は、環境変数の指定が無ければ枠が2つあり、保持者1件の間にもう1件が待たずに実行枠を取る。
    実行枠の待ちと区間の直列を確かめる試験は、一時の保存先で保持者1件の後ろに後続が並ぶ構成を前提にする。
    外側のpytest自身の枠の取得は、試験より前の`pytest_configure`で済んでいるため、この指定の影響を受けない。
    """
    monkeypatch.setenv("PYFLTR_EXECUTION_SLOTS", "1")


@pytest.fixture(autouse=True)
def _reset_warning_context(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(notice, "_warning_context", {"session_id": "", "blocks": []})


@pytest.fixture(autouse=True)
def _reset_api_credit_observations(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(api_credits, "_observations", {})


@pytest.fixture(autouse=True)
def _reset_payg_spend_cache(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(payg_budget, "_spend_cache", {})


@pytest.fixture(autouse=True)
def _fixed_codex_model_catalog(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codexの利用可能モデル一覧を固定値へ差し替え、実行環境の`codex` CLIの有無によらず同じ結果にする。

    工程別モデル設定で値を省略した場合の候補にはCodexの系列名が含まれ、系列の解決は`codex app-server`を起動して一覧を取得する。
    `codex`を導入していない継続的インテグレーションでは解決が失敗し、設定の解決を経由する
    process-loopなどのテストが対象外の理由で失敗する。一覧の内容や取得失敗を検証するテストは、
    モジュール側のfixtureやテスト内で改めて差し替える。子プロセスへは本差し替えが及ばないため、
    `atk`を別プロセスで起動するテストは系列名を含まない値を`AGENT_TOOLKIT_CONFIG_<キー>`で与える。
    """
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    catalog = [
        {
            "model": f"gpt-6-{family}",
            "supportedReasoningEfforts": [{"reasoningEffort": effort} for effort in ("low", "medium", "high", "xhigh")],
        }
        for family in sorted(codex_models.FAMILIES)
    ]
    monkeypatch.setattr(codex_models, "list_models", lambda **_: catalog)


@pytest.fixture(autouse=True)
def _skip_end_turn_wait(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop判定が終了を許可する`transcript_scan.wait_for_end_turn`を、待たずに戻る関数へ差し替える。

    本番の待機はtranscriptの最新のassistantエントリが`stop_reason`の`end_turn`になるまで最大0.3秒ポーリングする。
    テストが組み立てるtranscriptの多くは末尾を`end_turn`で終えないため、待機を検証しないテストでも上限まで待つ。
    待機そのものを検証するテストは`real_end_turn_wait`を要求して実物へ戻す。
    子プロセスで起動するStopフックへは本差し替えが及ばないため、そのテストでは末尾を`end_turn`で終えるtranscriptを渡す。
    """
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(_transcript_scan, "wait_for_end_turn", lambda *_args, **_kwargs: None)


@pytest.fixture(autouse=True)
def _fixed_terminal_size(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """`shutil.get_terminal_size`を固定幅へ差し替え、実行環境の端末幅によらず同じ結果にする。

    `_atk/wi/listing.py`は`shutil.get_terminal_size()`から表示幅を算出し、
    `atk wi list`の出力を切り詰める。`shutil`モジュール自体を差し替えることで、
    このディレクトリ配下の全テストファイルへ一括で適用する
    （テストファイルごとに同じフィクスチャを定義しないため）。
    """
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    fixed = os.terminal_size((_FIXED_TERMINAL_WIDTH, 24))
    monkeypatch.setattr("shutil.get_terminal_size", lambda *_a, **_kw: fixed)


_TEST_WHOLE_CONTRACT_SESSION = "test-whole-contract-session"


@pytest.fixture(autouse=True)
def _resolvable_whole_contract(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """公開`start`の通常起動が、テスト用の会話の全体作業契約へ解決できる状態から始める。

    通常起動は全体作業契約を解決できなければ起動前に拒否する。隔離下では実行環境の会話の保存領域へ届かないため、
    起動時に保持する会話をテスト用の値へ固定し、その会話の保存領域と契約を最初の参照時に一時領域へ作成する。
    実行環境の`CLAUDE_CODE_SESSION_ID`などが結果を変えないようにする効果もある。
    解決順や拒否を検証するテストは、`launch_requests._HANDOFF_SESSION`か保存領域の解決を改めて差し替える。
    """
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    original = launch_requests._conversation_temp  # pylint: disable=protected-access
    created: list[pathlib.Path] = []

    def conversation_temp(session_id: str) -> pathlib.Path | None:
        if session_id != _TEST_WHOLE_CONTRACT_SESSION:
            return original(session_id)
        if not created:
            directory = tmp_path_factory.mktemp("whole-contract")
            (directory / "work-contract.md").write_text("目的: テスト用の全体要求\n", encoding="utf-8")
            created.append(directory)
        return created[0]

    monkeypatch.setattr(launch_requests, "_HANDOFF_SESSION", (_TEST_WHOLE_CONTRACT_SESSION,))
    monkeypatch.setattr(launch_requests, "_conversation_temp", conversation_temp)


@pytest.fixture(name="real_end_turn_wait")
def _real_end_turn_wait(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """自動fixtureの差し替えを外し、対象内で実物の待機を使わせる。"""
    if request.path.is_relative_to(_PACKAGE_ROOT):
        monkeypatch.setattr(_transcript_scan, "wait_for_end_turn", _ORIGINAL_WAIT_FOR_END_TURN)


@pytest.fixture(autouse=True)
def _no_real_usage_refresh(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI終了時の利用枠の取り直しが、テスト中に`codex app-server`などの実CLIを起動しないようにする。  pyfltr: allow-comment

    取り直しの実装を確かめる`usage_refresh_test.py`だけは実物の`refresh`を使う。
    """
    if request.path.name == "usage_refresh_test.py":
        return
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: [])


@pytest.fixture(autouse=True)
def _roomy_disk_for_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_disk_usage", lambda _path: shutil._ntuple_diskusage(1000, 0, 1000))  # pylint: disable=protected-access


@pytest.fixture(autouse=True)
def isolated_state_root(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT / "_atk" / "managed_temp"):
        return
    cache_root = tmp_path / "managed-temp"
    cache_root.mkdir(mode=0o700)
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    setattr_in_managed_temp_modules(monkeypatch, "_temp_root_path", lambda: cache_root)


@pytest.fixture(autouse=True)
def _isolate_environment(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT / "_atk" / "wi" / "mutations"):
        return
    for name in _AGENT_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_root))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


async def _skipped_plugin_preflight(_cwd: str) -> None:
    pass


async def _no_codex_usage_refresh() -> None:
    return None


def _no_claude_usage_refresh(_role: str) -> None:
    return None


async def _forbidden_backend_process(*args: Any, **_kwargs: Any) -> Any:
    """実backendの子プロセス起動を拒否し、差し替えていない呼び出しを実行環境によらず失敗させる。"""
    raise _backend_process_forbidden(args)


def _backend_process_forbidden(args: tuple[Any, ...]) -> AssertionError:
    return AssertionError(f"テストが実backendの子プロセスを起動しようとしました: {args}")


def _forbidden_claude_client(*args: Any, **_kwargs: Any) -> Any:
    """同期factoryからClaude SDK clientを返さず、実backend起動を拒否する。"""
    raise _backend_process_forbidden(args)


@pytest.fixture
def _skip_plugin_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """起動と再開の事前確認を通常は省き、実コマンドの所要時間とスレッド切替を各テストの時間制約へ持ち込まない。

    事前確認そのものを確かめるテストは`_use_real_plugin_preflight`で実装へ戻す。
    """
    monkeypatch.setattr(launch_requests, "check_plugin_commands", _skipped_plugin_preflight)


@pytest.fixture
def _forbid_backend_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """全engineの実backendが実CLIを起動する処理を通常は拒否する。

    backendを差し替えたengineが候補のengineと一致しないと、実backendが`codex app-server`などを起動する。
    CLIを導入した開発機ではそれが成功して欠陥が隠れ、導入していないCIだけが失敗するため、
    起動そのものを失敗させて両環境の結果をそろえる。起動引数を確かめるテストはテスト内で改めて差し替える。
    """
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _forbidden_backend_process)
    monkeypatch.setattr(claude.ClaudeServerManager, "_default_client_factory", _forbidden_claude_client)
    # Codexの週次枠の確認は利用枠を読むため`codex app-server`を起動する。  # pyfltr: allow-comment
    # 起動前の確認で実CLIへ触れないよう読まない。  # pyfltr: allow-comment
    monkeypatch.setattr("agent_toolkit._agents_server.codex_weekly_reserve.refresh", _no_codex_usage_refresh)
    monkeypatch.setattr("agent_toolkit._agents_server.manager_start._refresh_claude_quota", _no_claude_usage_refresh)


@pytest.fixture
def _short_start_availability_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.05)


@pytest.fixture
def _immediate_wait_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """待機上限の導出を省き、未終了sessionの待機でテストを待たせない。

    `wait`は待機上限を入力として受け取らないため、上限の導出だけをテスト用の値へ差し替える。
    """
    monkeypatch.setattr(_wait_schedule, "get_wait_timeout", lambda request_bucket: 0.0)


@pytest.fixture
def _owner_session_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in isolation.DEVELOPMENT_SESSION_ENVIRONMENT_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def agents_server_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    _skip_plugin_preflight: None,
    _forbid_backend_process: None,
    _restore_session_listeners: None,
    _short_start_availability_timeout: None,
    _immediate_wait_timeout: None,
) -> None:
    """agents_serverのmanagerとMCPツールのテストを、事前確認・子プロセス・共有リスナー・待機時間から切り離す。"""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-subscription")
    # Claudeの週次枠の保護は常に働くため、実行ホストの利用枠の観測で起動の可否が変わらないよう、  # pyfltr: allow-comment
    # 観測の置き場所を空にする。  # pyfltr: allow-comment
    monkeypatch.setattr("agent_toolkit._common.usage_observation.state_dir", lambda: tmp_path / "usage-observation-state")


@pytest.fixture(name="index_path")
def _index_path(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    path = tmp_path / "cache" / "index.json"
    monkeypatch.setattr(plan_creation_times, "_CREATION_TIME_INDEX_PATH", path)
    monkeypatch.setattr(plan_creation_times, "observed_creation_epoch", lambda st: float(st.st_mtime))
    return path


@pytest.fixture(name="deny_substring")
def _deny_substring_fixture() -> str:
    deny_patterns = [pattern for pattern, _ in _colloquial_check.load_patterns(_colloquial_check.DENY_PATH)]
    for raw in _colloquial_check.ALLOW_PATH.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        sample = re.sub(r"\[([^\]]+)\]", lambda m: m.group(1)[0], stripped)
        for pattern in deny_patterns:
            match = pattern.search(sample)
            if match:
                return match.group(0)
    pytest.skip("no overlap between denylist and allowlist; cannot generate test sample")
    return ""


@pytest.fixture(name="make_clean_repo")
def _make_clean_repo() -> Callable[[pathlib.Path], pathlib.Path]:

    def _make(tmp_path: pathlib.Path, name: str = "clean") -> pathlib.Path:
        return _git_repository.init_repository(tmp_path / name, files={"file.txt": "clean"}, commit_message="init")

    return _make


# fixture定義を起動時の名前空間へ登録するため、実装名を参照する。
# pylint: disable=protected-access
session_environment = agents_server_fixtures.session_environment
diagnostic_log = agents_server_fixtures._diagnostic_log
codex_stable_plugin_roots = agents_server_fixtures._isolate_stable_plugin_roots
provider_environment = agents_server_fixtures._configure_provider_environment
_wait_environment = agents_server_fixtures._wait_environment
_restore_session_listeners = agents_server_fixtures._restore_session_listeners
leaf_git_commands = _git_repository.leaf_git_commands
