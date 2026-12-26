"""起動時に登録する共通フィクスチャ。自動の差し替えは元のディレクトリ境界だけへ適用する。

package collectorが収集順で再生成されても、フィクスチャの登録を失わないようにする。
上流pytestの修正採用後の撤去条件はdocs/development/design-packages.md「テストの実行環境の隔離」に記す。
pyfltr: allow-comment(判断の理由)
"""

import ast
import asyncio
import contextlib
import datetime
import functools
import os
import pathlib
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterator
from multiprocessing import resource_tracker
from types import FrameType
from typing import Any, cast

import psutil
import pytest
import watchdog.observers
import watchdog.observers.polling
from _pytest.mark import KeywordMatcher
from _pytest.mark.expression import Expression
from _pytest.terminal import TerminalReporter
from pyfltr.command import execution_slot

import agent_toolkit
from agent_toolkit._agents_server import api_credits, child_environment, claude, claude_stream, launch_requests
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk import orchestrator as _orchestrator
from agent_toolkit._atk.managed_temp import sweep
from agent_toolkit._common import (
    codex_models,
    delegated_session,
    payg_budget,
    plugin_environment,
    process_scan,
    process_tree,
    short_pytest,
    slot_wait_notice,
)
from agent_toolkit._git import command as _git_command
from agent_toolkit._hooks import notice
from agent_toolkit._hooks import transcript_scan as _transcript_scan
from agent_toolkit._plan import creation_times as plan_creation_times
from agent_toolkit._testing import (
    agents_server_fixtures,
    browser_evidence,
    browser_fonts,
    cpu_accounting,
    file_shards,
    isolation,
    network_isolation,
    pytest_cpu_budget,
    pytest_timeout_floor,
    resource_diagnostics,
    session_evidence_support,
    timeout_delivery,
    worker_budget,
    worker_order,
    xdist_stop,
)
from agent_toolkit._testing import git_repository as _git_repository
from agent_toolkit._testing.logging_support import isolated_agents_server_logging
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules
from pytools._internal import pytest_verification_area

local_time_jst = session_evidence_support.local_time_jst

_SHORT_RUN = pytest.StashKey[bool]()
_NAMED_EXCLUDED = pytest.StashKey[dict[str, dict[str, int]]]()


def pytest_sessionstart(session: pytest.Session) -> None:
    cpu_accounting.start(session)


def pytest_sessionfinish(session: pytest.Session) -> None:
    cpu_accounting.stop(session)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, object, object]:
    browser_evidence.clear(item)
    with timeout_delivery.phase("setup"):
        return (yield from pytest_cpu_budget.measure(item, "setup"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, object, object]:
    with timeout_delivery.phase("call"):
        return (yield from pytest_cpu_budget.measure(item, "call"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, object, object]:
    timeout_delivery.restart_after_failure(item)
    with timeout_delivery.phase("teardown"):
        return (yield from pytest_cpu_budget.measure(item, "teardown"))


@pytest.hookimpl(tryfirst=True, specname="pytest_runtest_setup")
def pytest_deliver_timeout_before_setup(item: pytest.Item) -> None:
    del item
    timeout_delivery.deliver()


@pytest.hookimpl(tryfirst=True, specname="pytest_runtest_call")
def pytest_deliver_timeout_before_call(item: pytest.Item) -> None:
    del item
    timeout_delivery.deliver()


@pytest.hookimpl(wrapper=True, optionalhook=True)
def pytest_timeout_set_timer(item: pytest.Item, settings: Any) -> Generator[None, object, object]:
    timeout_delivery.remember(item, settings)
    result = yield
    if settings.method == "signal":
        _report_awaited_tasks_on_timeout()
        timeout_delivery.defer_outside_phases(settings.timeout)
        cpu_accounting.defer_timeout_alarm_outside_gc()
    return result


def pytest_exception_interact(node: pytest.Item | pytest.Collector) -> None:
    if isinstance(node, pytest.Item):
        timeout_delivery.stopped_by_failure(node)


def _report_awaited_tasks_on_timeout() -> None:
    handler = signal.getsignal(signal.SIGALRM)
    if not callable(handler):
        return
    original: Callable[[int, FrameType | None], Any] = handler

    def reporting(signum: int, frame: FrameType | None) -> Any:
        loop = asyncio._get_running_loop()
        if loop is not None:
            for task in asyncio.all_tasks(loop):
                sys.stderr.write(asyncio.format_call_graph(task))
        return original(signum, frame)

    signal.signal(signal.SIGALRM, reporting)


def _tracker_state() -> tuple[int | None, float | None, bool]:
    pid = getattr(resource_tracker._resource_tracker, "_pid", None)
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
    timeout_failure = timeout_delivery.report_pending(item)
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
    browser_evidence.finish(item, tracker_failure or timeout_failure)
    return result


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[Any]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    del call
    report = yield
    pytest_cpu_budget.apply_report(item, report)
    if report.failed and os.environ.get("PYTEST_REPORT_FAILURES_IMMEDIATELY") == "1":
        print(f"\n{report.nodeid} ({report.when})\n{report.longreprtext}", flush=True)
    browser_evidence.record(item, report)
    return report


def pytest_terminal_summary(terminalreporter: TerminalReporter) -> None:
    pytest_cpu_budget.summarize_warnings(terminalreporter)
    browser_evidence.summarize(terminalreporter)


_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]
_ORIGINAL_WAIT_FOR_END_TURN = _transcript_scan.wait_for_end_turn

_FIXED_TERMINAL_WIDTH = 200


class _StubPluginReloader:
    updated = False
    pending = False
    wants_reload = staticmethod(lambda _session: False)

    def __init__(self, options: dict[str, Any], _loop: asyncio.AbstractEventLoop) -> None:
        plugins = options.setdefault("plugins", [{"type": "local", "path": str(claude.plugin_roots.SERVER_PLUGIN_ROOT)}])
        self.plugin_path = pathlib.Path(plugins[0]["path"]) if plugins else None
        self.unreclaimed: list[Any] = []

    async def prepare(self) -> None:
        pass

    async def wait_for_change(self) -> None:
        await asyncio.Event().wait()

    async def reload_if_idle(self, _client: Any, _session: Any) -> None:
        pass

    async def reload_pending(self, _client: Any, _session_id: str) -> None:
        pass

    def request_reload(self) -> None:
        pass

    async def close(self, *, retain_input: bool = False) -> None:
        del retain_input


@pytest.fixture(autouse=True)
def _isolate_claude_plugin_watch(monkeypatch: pytest.MonkeyPatch) -> None:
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

            return subprocess.run(command, **kwargs)  # noqa: PLW1510

        return launch_or_patched_run

    for module in (_git_command, _orchestrator):
        monkeypatch.setattr(module, "_launch", follow(module._launch))


@pytest.fixture(autouse=True)
def _observer_without_inotify(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """試験が使う`watchdog.observers.Observer`を、inotifyなどOSの通知資源を使わないポーリング監視へ差し替える。
    ウォッチドッグが標準で選ぶObserver（Linuxでは`InotifyObserver`）は監視先ごとにinotifyのインスタンスを確保し、その上限は
    OSアカウント全体で並行レーンの検証や常駐の`atk serve`と共有される。
    ポーリング監視は更新時刻とサイズの差で変更を検知する。
    更新時刻が1秒単位のファイルシステム（ext3など）では、同じ秒の中で同じサイズのまま書き換えると検知しないため、変更
    を確かめる試験はサイズの異なる内容を書く。 pyfltr: allow-comment(外部制約)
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


_notify_slot_wait = slot_wait_notice.notifier("pytest", "試験を実行する", "待機時間は試験の処理時間に含まれない")


def pytest_ignore_collect(collection_path: pathlib.Path, config: pytest.Config) -> bool | None:
    """選ばれない試験モジュールにはPOSIX専用の値をインポート時に使うものがあり、Windowsでは読み込むだけで収集が失敗するた
    め、マーカーによる選択の前に、本文にマーカーの記述があるモジュールだけを読み込む。
    pyfltr: allow-comment(判断の理由)
    """
    if file_shards.belongs_to_other_shard(collection_path, config):
        return True
    marker = config.getoption("markexpr")
    if marker not in {"windows", "browser"} or not collection_path.name.endswith("_test.py"):
        return None
    return f"pytest.mark.{marker}" not in collection_path.read_text(encoding="utf-8")


def reclaim_stale_pytest_fixtures() -> list[pathlib.Path]:
    """識別の記録がない領域は、作成途中か従来形式の領域かを区別できないので期限の掃引へ任せる。
    pyfltr: allow-comment(判断の理由)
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


def _selects_browser(markexpr: str) -> bool:
    try:
        return Expression.compile(markexpr).evaluate(lambda name, /, **_kwargs: name == "browser")
    except SyntaxError:
        return False


def _names_only_screen_tests(config: pytest.Config) -> bool:
    if config.args_source is not pytest.Config.ArgsSource.ARGS or not config.args:
        return False
    for arg in config.args:
        path = config.invocation_params.dir / arg.partition("::")[0]
        if not path.is_file() or path.suffix != ".py":
            return False
        try:
            tree = ast.parse(path.read_bytes())
        except SyntaxError, ValueError:
            return False
        marks = [
            ast.unparse(node.value)
            for node in tree.body
            if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "pytestmark"
        ]
        if not any("pytest.mark.browser" in value for value in marks):
            return False
    return True


def _applies_default_marks(config: pytest.Config) -> bool:
    """`--collect-only`とpyfltrの起動は、既定の`-m`で外れる試験を結果から読み取るため、選び方も出力も変えない。
    pyfltr: allow-comment(判断の理由)
    """
    default = _configured_markexpr(config)
    return (
        bool(default)
        and config.option.markexpr == default
        and not config.option.collectonly
        and "_PYFLTR_PYTEST_MARK_REPORT" not in os.environ
    )


def _select_named_screen_tests(config: pytest.Config) -> None:
    if _applies_default_marks(config) and _names_only_screen_tests(config):
        config.option.markexpr = "browser"


def pytest_deselected(items: list[pytest.Item]) -> None:
    if not items or not _applies_default_marks(config := items[0].config):
        return
    default = Expression.compile(config.option.markexpr)
    keyword = Expression.compile(config.option.keyword) if config.option.keyword else None
    named = {(config.invocation_params.dir / arg.partition("::")[0]).resolve(): arg for arg in reversed(config.args)}
    excluded = config.stash.setdefault(_NAMED_EXCLUDED, {})
    for item in items:
        if (arg := named.get(item.path.resolve())) is None:
            continue
        if keyword is not None and not keyword.evaluate(KeywordMatcher.from_item(item)):
            continue
        for mark in {marker.name for marker in item.iter_markers()}:
            if not default.evaluate(lambda name, /, *, mark=mark, **_kwargs: name == mark):
                counts = excluded.setdefault(mark, {})
                counts[arg] = counts.get(arg, 0) + 1
    if hasattr(config, "workeroutput"):
        config.workeroutput["named_excluded"] = excluded  # type: ignore[attr-defined]


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: object) -> None:
    del error  # noqa
    node.config.stash.setdefault(_NAMED_EXCLUDED, {}).update(getattr(node, "workeroutput", {}).get("named_excluded", {}))


@pytest.hookimpl(wrapper=True, tryfirst=True, specname="pytest_sessionfinish")
def pytest_report_named_excluded(session: pytest.Session) -> Generator[None, object, object]:
    result = yield
    reporter = session.config.pluginmanager.getplugin("terminalreporter")
    if reporter is not None and not hasattr(session.config, "workerinput"):
        keyword = ["-k", session.config.option.keyword] if session.config.option.keyword else []
        for mark, counts in sorted(session.config.stash.get(_NAMED_EXCLUDED, {}).items()):
            command = shlex.join(["uv", "run", "--frozen", "pytest", "-m", mark, *keyword, *counts])
            reporter.write_line(
                f"指定した試験のうち、印{mark}の付いた{sum(counts.values())}件は動いていません。動かすコマンド: {command}"
            )
    return result


def _isolate_browser_run(config: pytest.Config) -> None:
    """起動の入口ごとに切り離すと、担当が直接起動したpytestに効かないため、共通プラグインで行う。
    `pytest.main`を呼ぶプログラムは、残りの処理を失うため置き換えない。 pyfltr: allow-comment(判断の理由)
    """
    if (
        hasattr(config, "workerinput")
        or config.option.collectonly
        or not _selects_browser(config.option.markexpr)
        or network_isolation.isolated()
        or list(config.invocation_params.args) != sys.argv[1:]
        or not (prefix := network_isolation.prefix())
    ):
        return
    # 切り離した中では取得できないため、先に取得する。 pyfltr: allow-comment(判断の理由)
    with contextlib.suppress(browser_fonts.FontFetchError, OSError):
        browser_fonts.ensure(browser_evidence.fonts_root())
    if (capture := config.pluginmanager.getplugin("capturemanager")) is not None:
        capture.stop_global_capturing()
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(prefix[0], [*prefix, sys.executable, *sys.orig_argv[1:]])


@pytest.hookimpl(wrapper=True)
def pytest_cmdline_main(config: pytest.Config) -> Generator[None, object, object]:
    _select_named_screen_tests(config)
    _isolate_browser_run(config)
    launched = not hasattr(config, "workerinput") and short_pytest.take_launch_mark()
    short = launched or _is_short_run(config)
    config.stash[_SHORT_RUN] = short
    if short or short_pytest.exhaustive_requested(os.environ):
        config.option.numprocesses = 0
    if getattr(config.option, "maxprocesses", "absent") is None:
        config.option.maxprocesses = worker_budget.host_worker_limit(browser=config.option.markexpr == "browser")
    nested = timeout_delivery.in_phase()
    code = yield
    if not nested:
        timeout_delivery.leave_waiting_threads(cast(int, code))
    return code


def _fix_time_zone() -> None:
    """ホストの時刻帯のまま実行すると、日本時間を前提にした期待値が手元では成功し、プッシュ後のCIで初めて失敗する。
    pyfltr: allow-comment(判断の理由)
    """
    if hasattr(time, "tzset"):
        os.environ["TZ"] = "UTC"
        time.tzset()


_CI_BROWSER_TESTS = "agent-toolkit/agent_toolkit/_atk/serve"
"""CIの`browser-e2e`が画面の試験を動かすディレクトリ。ほかの場所の画面の試験は手元でしか動かない。
pyfltr: allow-comment(判断の理由)
"""


def _runs_whole_browser_files(config: pytest.Config) -> bool:
    marks = config.option.markexpr
    if "browser" not in marks or "not browser" in marks or config.option.collectonly:
        return False
    ci_tests = config.rootpath / _CI_BROWSER_TESTS
    paths = [(config.invocation_params.dir / arg.partition("::")[0]).resolve() for arg in config.args]
    if not any(path.is_relative_to(ci_tests) or ci_tests.is_relative_to(path) for path in paths):
        return False
    named = bool(config.option.keyword) or all("::" in arg for arg in config.args)
    return not named or len(config.args) > short_pytest.MAX_TARGETS


def _check_lane_targets(config: pytest.Config) -> None:
    if os.environ.get("CI") or not delegated_session.is_delegated(os.environ) or hasattr(config, "workerinput"):
        return
    root = config.rootpath
    if config.args_source is pytest.Config.ArgsSource.ARGS:
        broad = {root, root / "agent-toolkit", root / "pytools", root / "scripts"}
        whole_browser_files = _runs_whole_browser_files(config)
        if not whole_browser_files and not any(
            (config.invocation_params.dir / arg.partition("::")[0]).resolve() in broad for arg in config.args
        ):
            return
    else:
        whole_browser_files = False
    branch = _git_command.optional_stdout(["branch", "--show-current"], root)
    if branch and branch.strip() not in {"develop", "master", "main"}:
        if whole_browser_files:
            raise pytest.UsageError(
                "画面の試験は、並んだ担当がファイルごと動かすとホストのCPUを使い切るため、手元では直している試験だけを動かします。"
                f"試験の名前（<ファイル>::<試験>）を{short_pytest.MAX_TARGETS}件まで指定するか、-kで絞ってください。"
                "ファイル全体は、実行レビューの後に`atk lane submit`がCIで確かめます。"
                "CIだけで起きる失敗を直していて、結果を見ないと次の直し方を決められない時だけ、"
                "レビューへ渡す前に、コミットして次のコマンドでCIに動かします: "
                "uv run --frozen python scripts/ci_candidate.py"
            )
        raise pytest.UsageError(
            "レーンで広い範囲の試験を実行すると、ほかの検査が共有枠を待ち続けます。"
            "変更した試験ファイルを指定してください。"
            "候補全体は、実行レビューの後に次のコマンドで確かめます: uv run --frozen python scripts/ci_candidate.py"
        )


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    _fix_time_zone()
    _validate_import_root(config)
    _check_lane_targets(config)
    pytest_timeout_floor.apply_lane_default(config)
    pytest_cpu_budget.configure(config)
    # リポジトリの外の試験は、`-c`でこのプラグインを読み込んでも`conftest.py`を読まない。 pyfltr: allow-comment(外部制約)
    if not config.pluginmanager.is_registered(isolation):
        config.pluginmanager.register(isolation, "dotfiles-isolation")
    if not config.pluginmanager.is_registered(xdist_stop):
        config.pluginmanager.register(xdist_stop, "dotfiles-xdist-stop")
    if not config.pluginmanager.is_registered(pytest_timeout_floor):
        config.pluginmanager.register(pytest_timeout_floor, "dotfiles-timeout-floor")
    if not config.pluginmanager.is_registered(file_shards):
        config.pluginmanager.register(file_shards, "dotfiles-file-shards")
    if not config.pluginmanager.is_registered(worker_order):
        config.pluginmanager.register(worker_order, "dotfiles-worker-order")
    file_shards.configure(config, pathlib.Path(__file__).with_name("test_file_seconds.json"))
    os.environ.setdefault(plugin_environment.RUNTIME_DATA_ENV, str(plugin_environment.runtime_data(os.environ)))
    os.environ.setdefault(sweep.MIN_FREE_RATIO_ENV, "0")
    stack = contextlib.ExitStack()
    config.add_cleanup(stack.close)
    worker = hasattr(config, "workerinput")
    if not worker and config.option.basetemp is not None:
        _claim_verification_basetemp(config)
    # 収集だけの実行（`--collect-only`）は試験を実行せず、枠が守る外部ツールも起動しないため、枠を取らない。
    # pyfltr: allow-comment(判断の理由)
    if not config.option.collectonly:
        hold: Callable[..., contextlib.AbstractContextManager[None]] = execution_slot.hold
        if short_pytest.uses_exhaustive_slot(short_pytest.exhaustive_requested(os.environ)):
            hold = functools.partial(short_pytest.hold, directory=short_pytest.exhaustive_lock_dir())
        elif short_pytest.uses_short_slot(config.stash.get(_SHORT_RUN, False)):
            hold = short_pytest.hold
        stack.enter_context(
            hold(
                label="pytest",
                on_wait=_notify_slot_wait,
                priority=delegated_session.slot_priority(os.environ),
            )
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
        # pyfltr: allow-comment(外部制約)
        config.option.basetemp = str(directory / "fixtures")

    def release_resources() -> None:
        # multiprocessingのresource_trackerは同じインタープリターが終了まで使う補助プロセスであり、pytestの終了で書込側
        # のパイプが閉じると自ら終了する。
        # 先に停止すると、終了時の資源解放がトラッカーの死亡を検出して再起動し、未解放の資源を報告する警告（
        # `process died unexpectedly, relaunching`）を出力する。 pyfltr: allow-comment(外部制約)
        tracker = getattr(resource_tracker._resource_tracker, "_pid", None)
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


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config, parser: pytest.Parser) -> None:
    # `pytest_addoption`は`-p no:xdist`の解釈より先に呼ばれ、xdistの有無を見分けられない。 pyfltr: allow-comment(外部制約)
    if not hasattr(early_config.known_args_namespace, "numprocesses"):
        group = parser.getgroup("xdist")
        group._addoption("-n", "--numprocesses", help="xdistがないため使わない")
        group.addoption("--dist", help="xdistがないため使わない")
        group.addoption("--maxprocesses", help="xdistがないため使わない")


def pytest_addoption(parser: pytest.Parser) -> None:
    pytest_cpu_budget.add_options(parser)
    parser.addoption(
        "--test-shard",
        metavar="INDEX/COUNT",
        default=None,
        help="試験ファイルを記録所要でCOUNT個へ均衡配分し、INDEX番目（1始まり）だけを読み込んで実行する",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    pytest_cpu_budget.set_limits(config, items)


@pytest.hookimpl(wrapper=True)
def pytest_collection(session: pytest.Session) -> Generator[None, object, object]:
    basetemp = session.config.option.basetemp
    if basetemp is None:
        raise pytest.UsageError("収集時のホームを隔離するbasetempが未設定です。--basetempを指定して再実行してください")
    with isolation.import_time_home(pathlib.Path(basetemp) / "import-time-home"):
        return (yield)


@pytest.fixture(autouse=True)
def _reclaim_agents_server_logging(request: pytest.FixtureRequest) -> Iterator[None]:
    """`configure_logging`の標準エラー向けハンドラーは構築時の`sys.stderr`（試験中はpytestの取り込み用ストリーム）を保持する。
    回収しないと、ストリームが閉じた後も後続のテストの警告がそのハンドラーへ届き、書込に失敗する。
    pyfltr: allow-comment(外部制約)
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
    monkeypatch.setenv("PYFLTR_EXECUTION_SLOTS", "1")


@pytest.fixture(autouse=True)
def _databases_without_disk_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    agents_server_fixtures.skip_database_sync(monkeypatch)


@pytest.fixture(autouse=True)
def _reset_warning_context(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(notice, "_warning_context", {"session_id": ""})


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
    """`codex`を導入していない継続的インテグレーションでは解決が失敗し、設定の解決を経由するprocess-loopなどのテストが対
    象外の理由で失敗する。 pyfltr: allow-comment(判断の理由)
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
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(_transcript_scan, "wait_for_end_turn", lambda *_args, **_kwargs: None)


@pytest.fixture(autouse=True)
def _fixed_terminal_size(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    fixed = os.terminal_size((_FIXED_TERMINAL_WIDTH, 24))
    monkeypatch.setattr("shutil.get_terminal_size", lambda *_a, **_kw: fixed)


_TEST_WHOLE_CONTRACT_SESSION = "test-whole-contract-session"


@pytest.fixture(autouse=True)
def _resolvable_whole_contract(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    original = launch_requests._conversation_temp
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
    if request.path.is_relative_to(_PACKAGE_ROOT):
        monkeypatch.setattr(_transcript_scan, "wait_for_end_turn", _ORIGINAL_WAIT_FOR_END_TURN)


@pytest.fixture(autouse=True)
def _roomy_disk_for_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_disk_usage", lambda _path: shutil._ntuple_diskusage(1000, 0, 1000))


@pytest.fixture(autouse=True)
def isolated_state_root(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT / "_atk" / "managed_temp"):
        return
    cache_root = tmp_path / "managed-temp"
    cache_root.mkdir(mode=0o700)
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    setattr_in_managed_temp_modules(monkeypatch, "_temp_root_path", lambda: cache_root)


async def _skipped_plugin_preflight(_cwd: str) -> None:
    pass


async def _forbidden_backend_process(*args: Any, **_kwargs: Any) -> Any:
    raise _backend_process_forbidden(args)


def _backend_process_forbidden(args: tuple[Any, ...]) -> AssertionError:
    return AssertionError(f"テストが実バックエンドの子プロセスを起動しようとしました: {args}")


def _forbidden_claude_client(*args: Any, **_kwargs: Any) -> Any:
    raise _backend_process_forbidden(args)


@pytest.fixture
def _skip_plugin_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch_requests, "check_plugin_commands", _skipped_plugin_preflight)


@pytest.fixture
def _forbid_backend_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """バックエンドを差し替えたエンジンが候補のエンジンと一致しないと、実バックエンドが`codex app-server`などを起動する。
    CLIを導入した開発機ではそれが成功して欠陥が隠れ、導入していないCIだけが失敗するため、起動そのものを失敗させて両環
    境の結果をそろえる。 pyfltr: allow-comment(判断の理由)
    """
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _forbidden_backend_process)
    monkeypatch.setattr(claude.ClaudeServerManager, "_default_client_factory", _forbidden_claude_client)


@pytest.fixture
def _short_start_availability_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.05)


@pytest.fixture
def _owner_session_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*isolation.inherited_session_names(), child_environment.CHECK_THREADS[0]):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def agents_server_isolation(
    monkeypatch: pytest.MonkeyPatch,
    _skip_plugin_preflight: None,
    _forbid_backend_process: None,
    _restore_session_listeners: None,
    _short_start_availability_timeout: None,
) -> None:
    agents_server_fixtures.supply_backend_credentials(monkeypatch)


@pytest.fixture
def subscription_only_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._atk import billing_connection
    from agent_toolkit._common import usage_settings
    from agent_toolkit._testing.config_support import zero_credit_cap

    def profile(engine: str) -> dict[str, object]:
        result = usage_settings.read_metadata(engine)
        account = result.get("account") or "fixture"
        return {
            **result,
            "account": account,
            "account_key": result.get("account_key") or account,
            "billing_account": account,
            "billing_observed_at": time.time(),
            "extra_usage_enabled": False,
            "individual_limit": zero_credit_cap(),
        }

    monkeypatch.setattr(billing_connection, "profile_for_launch", profile)


@pytest.fixture(name="index_path")
def _index_path(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    path = tmp_path / "cache" / "index.json"
    monkeypatch.setattr(plan_creation_times, "index_path", lambda: path)
    monkeypatch.setattr(plan_creation_times, "observed_creation_epoch", lambda st: float(st.st_mtime))
    return path


@pytest.fixture(name="make_clean_repo")
def _make_clean_repo() -> Callable[[pathlib.Path], pathlib.Path]:

    def _make(tmp_path: pathlib.Path, name: str = "clean") -> pathlib.Path:
        return _git_repository.init_repository(tmp_path / name, files={"file.txt": "clean"}, commit_message="init")

    return _make


session_environment = agents_server_fixtures.session_environment
browser_evidence_root = browser_evidence.browser_evidence_root
shared_serve_browser = browser_evidence.shared_serve_browser
shared_notification_browser = browser_evidence.shared_notification_browser
notification_browser = browser_evidence.notification_browser
diagnostic_log = agents_server_fixtures._diagnostic_log
codex_stable_plugin_roots = agents_server_fixtures._isolate_stable_plugin_roots
provider_environment = agents_server_fixtures._configure_provider_environment
_wait_environment = agents_server_fixtures._wait_environment
_restore_session_listeners = agents_server_fixtures._restore_session_listeners
recovered_previous_generations = agents_server_fixtures.recovered_previous_generations
leaf_git_commands = _git_repository.leaf_git_commands
