"""起動時に登録する共通フィクスチャ。自動の差し替えは元のディレクトリ境界だけへ適用する。

package collectorが収集順で再生成されても、フィクスチャの登録を失わないようにする。
上流pytestの修正採用後の撤去条件はdocs/development/design-packages.md「テストの実行環境の隔離」に記す。
pyfltr: allow-comment(判断の理由)
"""

import asyncio
import contextlib
import datetime
import functools
import os
import pathlib
import signal
import sys
import time
from collections.abc import Callable, Generator
from multiprocessing import resource_tracker
from types import FrameType
from typing import Any, cast

import psutil
import pytest
from _pytest.mark.expression import Expression
from _pytest.terminal import TerminalReporter
from pyfltr.command import execution_slot

import agent_toolkit
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import sweep
from agent_toolkit._common import (
    delegated_session,
    plugin_environment,
    process_scan,
    process_tree,
    short_pytest,
    slot_wait_notice,
)
from agent_toolkit._testing import (
    browser_evidence,
    browser_fonts,
    browser_install,
    cpu_accounting,
    file_shards,
    isolation,
    network_isolation,
    pytest_cpu_budget,
    pytest_timeout_floor,
    resource_diagnostics,
    screen_order,
    screen_test_selection,
    session_evidence_support,
    shared_fixtures,
    timeout_delivery,
    worker_budget,
    worker_order,
    xdist_stop,
)
from pytools._internal import pytest_verification_area

local_time_jst = session_evidence_support.local_time_jst

_SHORT_RUN = pytest.StashKey[bool]()
_COUNT_LANE_TESTS = pytest.StashKey[bool]()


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
    timeout_delivery.deliver()
    browser_install.fail_browser_test(item)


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


def _is_short_run(config: pytest.Config) -> bool:
    return (
        not hasattr(config, "workerinput")
        and not config.option.collectonly
        and config.args_source is pytest.Config.ArgsSource.ARGS
        and config.getoption("markexpr") == screen_test_selection.configured_markexpr(config)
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
    ):
        return
    if config.option.markexpr == "browser":
        browser_install.ensure()
    else:
        browser_install.ensure_or_remember()
    prefix = network_isolation.prefix()
    if (
        sys.platform.startswith("linux")
        and config.option.markexpr == "browser"
        and getattr(config.option, "numprocesses", None)
    ):
        browser_fonts.ensure(browser_evidence.fonts_root())
    elif prefix:
        # 混在・直列実行ではブラウザーを使う試験がある時だけ起動時に失敗させる。 pyfltr: allow-comment(判断の理由)
        with contextlib.suppress(browser_fonts.FontFetchError, OSError):
            browser_fonts.ensure(browser_evidence.fonts_root())
    if not prefix:
        return
    if (capture := config.pluginmanager.getplugin("capturemanager")) is not None:
        capture.stop_global_capturing()
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(prefix[0], [*prefix, sys.executable, *sys.orig_argv[1:]])


@pytest.hookimpl(wrapper=True)
def pytest_cmdline_main(config: pytest.Config) -> Generator[None, object, object]:
    screen_test_selection.select_named_screen_tests(config)
    screen_test_selection.choose_orders(config)
    _isolate_browser_run(config)
    launched = not hasattr(config, "workerinput") and short_pytest.take_launch_mark()
    short = launched or _is_short_run(config)
    config.stash[_SHORT_RUN] = short
    parallel = short_pytest.take_exhaustive_parallel_mark()
    if short or (short_pytest.exhaustive_requested(os.environ) and not parallel):
        config.option.numprocesses = 0
    # xdistの親プロセスは試験を集めないため、件数で判定する実行は分割しない。 pyfltr: allow-comment(外部制約)
    if screen_test_selection.counts_lane_tests(config):
        config.stash[_COUNT_LANE_TESTS] = True
        config.option.numprocesses = 0
    nested = timeout_delivery.in_phase()
    code = yield
    if not nested:
        timeout_delivery.leave_waiting_threads(cast(int, code))
    return code


def _start_after_slot(config: pytest.Config, take_slot: Callable[[], object]) -> None:
    take_slot()
    # xdistは枠を待つ前に-nをtxへ展開し、試験の開始時にtxから子を起動する。
    # 待つ間に変わった負荷を反映するため、展開済みの一覧をここで制限する。 pyfltr: allow-comment(外部制約)
    option = config.option
    if not getattr(option, "numprocesses", None) or not getattr(option, "tx", None) or option.maxprocesses is not None:
        return
    limit = worker_budget.host_worker_limit(browser=option.markexpr == "browser")
    if limit is not None:
        option.maxprocesses = limit
        option.tx = option.tx[:limit]


def _fix_time_zone() -> None:
    """ホストの時刻帯のまま実行すると、日本時間を前提にした期待値が手元では成功し、プッシュ後のCIで初めて失敗する。
    pyfltr: allow-comment(判断の理由)
    """
    if hasattr(time, "tzset"):
        os.environ["TZ"] = "UTC"
        time.tzset()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    _fix_time_zone()
    _validate_import_root(config)
    screen_test_selection.check_lane_targets(config)
    pytest_timeout_floor.apply_lane_default(config)
    pytest_cpu_budget.configure(config)
    # リポジトリの外の試験は、`-c`でこのプラグインを読み込んでも`conftest.py`を読まない。 pyfltr: allow-comment(外部制約)
    if not config.pluginmanager.is_registered(shared_fixtures):
        config.pluginmanager.register(shared_fixtures, "dotfiles-shared-fixtures")
    if not config.pluginmanager.is_registered(screen_test_selection):
        config.pluginmanager.register(screen_test_selection, "dotfiles-screen-test-selection")
    if not config.pluginmanager.is_registered(screen_order):
        config.pluginmanager.register(screen_order, "dotfiles-screen-order")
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
    file_shards.configure(config, pathlib.Path(__file__).with_name("test_durations.json"))
    os.environ.setdefault(plugin_environment.RUNTIME_DATA_ENV, str(plugin_environment.runtime_data(os.environ)))
    os.environ.setdefault(sweep.MIN_FREE_RATIO_ENV, "0")
    stack = contextlib.ExitStack()
    config.add_cleanup(stack.close)
    # 後始末は登録の逆順に動くため、後から取る場合も実行枠は資源の回収が終わるまで持つ。 pyfltr: allow-comment(外部制約)
    slot = stack.enter_context(contextlib.ExitStack())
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
        take_slot = functools.partial(
            slot.enter_context,
            hold(
                label="pytest",
                on_wait=_notify_slot_wait,
                priority=delegated_session.slot_priority(os.environ),
            ),
        )
        # 件数で断る実行は、共有枠を待たせずに断るため、件数を確かめてから枠を取る。 pyfltr: allow-comment(判断の理由)
        if config.stash.get(_COUNT_LANE_TESTS, False):
            config.stash[screen_test_selection.SLOT_AFTER_COUNT] = take_slot
        else:
            _start_after_slot(config, take_slot)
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
    screen_order.add_options(parser)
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
        result = yield
    screen_test_selection.take_slot_after_count(session)
    return result
