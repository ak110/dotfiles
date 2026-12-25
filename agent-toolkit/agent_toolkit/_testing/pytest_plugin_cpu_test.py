import collections
import concurrent.futures
import gc
import importlib
import pathlib
import sys
import threading
import time
import types
import xml.etree.ElementTree as ET
from typing import Any, Literal, cast

import pytest

from agent_toolkit._testing import cpu_accounting, pytest_cpu_budget, pytest_plugin
from agent_toolkit._testing.pytest_plugin_support import _run_child_pytest


@pytest.mark.windows
@pytest.mark.parametrize("workers", [0, 2])
def test_cpu_warning_summary_and_gross_failure(tmp_path: pathlib.Path, workers: int) -> None:
    (tmp_path / "conftest.py").write_text(
        "import pathlib, pytest\n"
        "from agent_toolkit._testing import pytest_cpu_budget as p\n"
        "@pytest.hookimpl(wrapper=True, tryfirst=True)\n"
        "def pytest_runtest_makereport(item, call):\n"
        "    if call.when == 'setup':\n"
        "        pathlib.Path(item.name + '.ran').touch(exist_ok=False)\n"
        "    if call.when == 'teardown':\n"
        "        total, excluded = {'test_within': (0.499, 0), 'test_default': (0.501, 0), "
        "'test_marked': (1.6, 0), 'test_gross': (10.0, 9.6), 'test_functional': (0.501, 0)}[item.name]\n"
        "        item.stash[p._CPU_TIMES] = {'call': total}\n"
        "        item.stash[p._CPU_EXCLUSIONS] = {'call': {'gc': excluded}}\n"
        "        item.stash[p._CPU_BUDGET] = p.cpu_accounting.CpuBudget()\n"
        "    return (yield)\n",
        encoding="utf-8",
    )
    (tmp_path / "probe_test.py").write_text(
        "import pytest\n"
        "def test_within(): pass\n"
        "def test_default(): pass\n"
        "@pytest.mark.cpu_limit(1.5, reason='first line\\nsecond line')\n"
        "def test_marked(): pass\n"
        "def test_gross(): pass\n"
        "def test_functional(): assert False, 'functional failure'\n",
        encoding="utf-8",
    )
    arguments = ["-p", "xdist.plugin", "-n", str(workers)] if workers else []
    result = _run_child_pytest(tmp_path, *arguments, "-W", "error", "--junitxml=result.xml", "probe_test.py")
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert "functional failure" in result.stdout
    assert "CPU gross上限: probe_test.py::test_gross: gross=10.000000s, limit=10s" in result.stdout
    summary = result.stdout.splitlines()
    index = next(i for i, line in enumerate(summary) if "CPU警告 (3件)" in line)
    assert summary[index + 1 : index + 4] == [
        "probe_test.py::test_default: net (test)=0.501000s, limit=0.5s, reason=通常上限",
        "probe_test.py::test_functional: net (test)=0.501000s, limit=0.5s, reason=通常上限",
        "probe_test.py::test_marked: net (test)=1.600000s, limit=1.5s, reason=first line second line",
    ]
    cases = {case.get("name"): case for case in ET.parse(tmp_path / "result.xml").iter("testcase")}
    assert {name for name, case in cases.items() if case.find("error") is not None} == {"test_gross"}
    assert {name for name, case in cases.items() if case.find("failure") is not None} == {"test_functional"}
    properties = {prop.attrib["name"]: prop.attrib["value"] for prop in cases["test_default"].findall("properties/property")}
    assert float(properties["cpu_budget_seconds"]) == pytest.approx(0.501)
    assert float(properties["cpu_limit_seconds"]) == 0.5


def test_cpu_limit_scale_adjusts_net_and_gross_without_disabling_detection(tmp_path: pathlib.Path) -> None:
    (tmp_path / "conftest.py").write_text(
        "import pytest\n"
        "from agent_toolkit._testing import pytest_cpu_budget as p\n"
        "@pytest.hookimpl(wrapper=True, tryfirst=True)\n"
        "def pytest_runtest_makereport(item, call):\n"
        "    if call.when == 'teardown':\n"
        "        total, excluded = {'test_within': (0.69, 0), 'test_net': (0.71, 0), "
        "'test_gross': (14.01, 13.4)}[item.name]\n"
        "        item.stash[p._CPU_TIMES] = {'call': total}\n"
        "        item.stash[p._CPU_EXCLUSIONS] = {'call': {'gc': excluded, 'import': 0}}\n"
        "        item.stash[p._CPU_BUDGET] = p.cpu_accounting.CpuBudget()\n"
        "    return (yield)\n",
        encoding="utf-8",
    )
    (tmp_path / "probe_test.py").write_text(
        "def test_within(): pass\ndef test_net(): pass\ndef test_gross(): pass\n", encoding="utf-8"
    )
    result = _run_child_pytest(tmp_path, "--cpu-limit-scale=1.4", "--junitxml=result.xml", "probe_test.py")
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    cases = {case.get("name"): case for case in ET.parse(tmp_path / "result.xml").iter("testcase")}
    assert {name for name, case in cases.items() if case.find("error") is not None} == {"test_gross"}
    assert "probe_test.py::test_net: net (test)=0.710000s, limit=0.7s" in result.stdout
    properties = {prop.attrib["name"]: prop.attrib["value"] for prop in cases["test_within"].findall("properties/property")}
    assert float(properties["cpu_budget_seconds"]) == pytest.approx(0.69)
    assert float(properties["cpu_limit_seconds"]) == pytest.approx(0.7)
    assert float(properties["cpu_gross_limit_seconds"]) == pytest.approx(14.0)


def test_call_only_keeps_body_and_total_limits_separate(tmp_path: pathlib.Path) -> None:
    (tmp_path / "conftest.py").write_text(
        "import pytest\n"
        "from agent_toolkit._testing import cpu_accounting, pytest_cpu_budget as p\n"
        "@pytest.hookimpl(wrapper=True, tryfirst=True)\n"
        "def pytest_runtest_makereport(item, call):\n"
        "    if call.when == 'teardown':\n"
        "        outside, worker = {'test_outside': (0.8, 0.1), 'test_worker': (0.8, 0.2), "
        "'test_gross': (14.6, 0.1), 'test_failure': (0.8, 0.1), 'test_default': (0.8, 0.1)}[item.name]\n"
        "        item.stash[p._CPU_TIMES] = {'call': 0.35, 'teardown': outside}\n"
        "        item.stash[p._CPU_EXCLUSIONS] = {}\n"
        "        item.stash[p._CPU_BUDGET] = cpu_accounting.CpuBudget()\n"
        "        if item.name != 'test_default':\n"
        "            item.stash[p._CALL_CPU_BUDGET] = cpu_accounting.CpuBudget()\n"
        "            item.stash[p._CALL_CPU_BUDGET].completed['worker'] = worker\n"
        "        else:\n"
        "            item.stash[p._CPU_BUDGET].completed['worker'] = worker\n"
        "    return (yield)\n",
        encoding="utf-8",
    )
    mark = "@pytest.mark.cpu_limit(1.5, reason='fixture teardown is separate', call_limit=0.5)\n"
    (tmp_path / "probe_test.py").write_text(
        "import pytest\n"
        + "".join(f"{mark}def test_{name}(): pass\n" for name in ("outside", "worker", "gross"))
        + f"{mark}def test_failure(): assert False, 'function still fails'\n"
        + "def test_default(): pass\n",
        encoding="utf-8",
    )
    result = _run_child_pytest(tmp_path, "--junitxml=result.xml", "probe_test.py")
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert "function still fails" in result.stdout
    cases = {case.get("name"): case for case in ET.parse(tmp_path / "result.xml").iter("testcase")}
    assert {name for name, case in cases.items() if case.find("error") is not None} == {"test_gross"}
    assert "probe_test.py::test_worker: net (call)=0.550000s, limit=0.5s" in result.stdout
    assert "probe_test.py::test_default: net (test)=1.250000s, limit=0.5s" in result.stdout
    assert cases["test_failure"].find("failure") is not None
    properties = {prop.attrib["name"]: prop.attrib["value"] for prop in cases["test_outside"].findall("properties/property")}
    assert properties["cpu_limit_scope"] == "call"
    assert float(properties["cpu_budget_seconds"]) == pytest.approx(0.45)
    assert float(properties["cpu_non_target_seconds"]) == pytest.approx(0.8)
    assert float(properties["cpu_limit_seconds"]) == pytest.approx(0.5)
    assert float(properties["cpu_gross_limit_seconds"]) == pytest.approx(15.0)


@pytest.mark.parametrize("elapsed", [0.499, 0.5])
@pytest.mark.parametrize("phase", ["setup", "call", "teardown"])
def test_cpu_clock_boundary(monkeypatch: pytest.MonkeyPatch, elapsed: float, phase: str) -> None:

    class Item:
        stash = pytest.Stash()
        nodeid = "cpu_test.py::test_cpu"

    item = cast(pytest.Item, Item())
    clock = iter([0.0, elapsed])
    with monkeypatch.context() as patch:
        patch.setattr(pytest_cpu_budget.time, "thread_time", lambda: next(clock))
        patch.setattr(cpu_accounting, "main_snapshot", lambda: {"gc": 0.0, "import": 0.0})
        hook = getattr(pytest_plugin, f"pytest_runtest_{phase}")(item)
        next(hook)
        with pytest.raises(StopIteration):
            hook.send(None)
    report = pytest.TestReport(item.nodeid, ("cpu_test.py", 0, "test_cpu"), {}, "passed", None, "teardown")
    reporting = pytest_plugin.pytest_runtest_makereport(item, cast(Any, None))
    next(reporting)
    with pytest.raises(StopIteration):
        reporting.send(report)
    assert report.passed
    assert any(name == "CPU警告" for name, _ in report.sections) == (elapsed >= 0.5)


@pytest.mark.parametrize(
    "mode",
    ["foreign", "thread", "pool", "exception", "nested", "spanning", "initializer", "initializer-child", "initializer-error"],
)
def test_cpu_budget_keeps_worker_ownership_across_phases(monkeypatch, mode) -> None:
    item = cast(pytest.Item, types.SimpleNamespace(stash=pytest.Stash(), nodeid="cpu_test.py::test_cpu"))
    clocks: collections.defaultdict[int, float] = collections.defaultdict(float)
    main = threading.get_ident()
    ready, proceed = threading.Event(), threading.Event()
    native_clocks: dict[int, int] = {}
    future: concurrent.futures.Future[None] | None = None

    def work():
        ident = threading.get_ident()
        native_clocks[threading.get_native_id()] = ident
        clocks[ident] += 0.3 if mode in {"nested", "spanning", "initializer-child"} else 0.6
        if mode == "spanning":
            ready.set()
            assert proceed.wait()
            clocks[ident] += 0.3
        elif mode in {"nested", "initializer-child"}:

            def child_work():
                clocks[threading.get_ident()] += 0.3

            child = threading.Thread(target=child_work)
            child.start()
            child.join()
            assert not child.is_alive()
        elif mode in {"exception", "initializer-error"}:
            raise ValueError("仕事は失敗してもCPUを所有する")

    def foreign_work():
        assert proceed.wait()
        work()

    def thread_clocks():
        return [
            types.SimpleNamespace(id=native, user_time=clocks[ident], system_time=0.0)
            for native, ident in native_clocks.items()
        ]

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(lambda: None).result()
        foreign = threading.Thread(target=foreign_work) if mode == "foreign" else None
        if foreign is not None:
            token = cpu_accounting._budget.set(None)
            try:
                foreign.start()
            finally:
                cpu_accounting._budget.reset(token)
        automatic = gc.isenabled()
        gc.disable()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(cpu_accounting, "_thread_cpu", lambda: clocks[threading.get_ident()])
                patch.setattr(pytest_cpu_budget.time, "thread_time", lambda: clocks[threading.get_ident()])
                patch.setattr(pytest_cpu_budget.time, "process_time", lambda: sum(clocks.values()))
                patch.setattr(cpu_accounting, "_active_thread_clock_id", lambda: None)
                patch.setattr(cpu_accounting, "_process_threads", thread_clocks)
                hook = pytest_plugin.pytest_runtest_setup(item)
                next(hook)
                clocks[main] += 0.01
                if foreign is not None:
                    proceed.set()
                    foreign.join()
                    assert not foreign.is_alive()
                elif mode.startswith("initializer"):
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1, initializer=work) as initialized:
                        initial = initialized.submit(lambda: None)
                        if mode == "initializer-error":
                            with pytest.raises(RuntimeError):
                                initial.result()
                        else:
                            initial.result()
                elif mode in {"pool", "exception", "spanning"}:
                    future = executor.submit(work)
                    if mode == "spanning":
                        assert ready.wait()
                    elif mode == "exception":
                        with pytest.raises(ValueError):
                            future.result()
                    else:
                        future.result()
                else:
                    thread = threading.Thread(target=work)
                    thread.start()
                    thread.join()
                    assert not thread.is_alive()
                with pytest.raises(StopIteration):
                    hook.send(None)
                if mode == "spanning":
                    assert future is not None
                    assert cpu_accounting.snapshot(item.stash[pytest_cpu_budget._CPU_BUDGET])["worker"] == pytest.approx(0.3)

                    proceed.set()
                    future.result()
                    hook = pytest_plugin.pytest_runtest_call(item)
                    next(hook)
                    with pytest.raises(StopIteration):
                        hook.send(None)
                report = pytest.TestReport(item.nodeid, ("cpu_test.py", 0, "test_cpu"), {}, "passed", None, "teardown")
                reporting = pytest_plugin.pytest_runtest_makereport(item, cast(Any, None))
                next(reporting)
                with pytest.raises(StopIteration):
                    reporting.send(report)
                assert report.passed
                assert any(name == "CPU警告" for name, _ in report.sections) is (mode != "foreign")
                properties = dict(report.user_properties)
                assert properties["cpu_total_seconds"] == pytest.approx(0.01 if mode == "foreign" else 0.61)
                assert properties["cpu_process_seconds"] == pytest.approx(0.61)
                assert properties["cpu_unattributed_seconds"] == pytest.approx(0.6 if mode == "foreign" else 0.0)
        finally:
            proceed.set()
            if automatic:
                gc.enable()


@pytest.mark.skipif(sys.platform != "linux", reason="LinuxのスレッドCPU時計を使う")
def test_active_worker_uses_the_same_clock_as_the_worker(monkeypatch) -> None:
    budget = cpu_accounting.CpuBudget()
    ready, proceed = threading.Event(), threading.Event()
    used_cpu = 0.0

    def work() -> None:
        nonlocal used_cpu
        started = time.thread_time()
        while time.thread_time() - started < 0.025:
            pass
        used_cpu = time.thread_time() - started
        ready.set()
        assert proceed.wait()

    thread = threading.Thread(name="worker (probe)", target=work)
    monkeypatch.setattr(
        cpu_accounting,
        "_process_threads",
        lambda: [types.SimpleNamespace(id=thread.native_id, user_time=0.53, system_time=0.0)],
    )
    with cpu_accounting.activate(budget):
        thread.start()
    try:
        assert ready.wait()
        observed = cpu_accounting.snapshot(budget)["worker"]
        assert observed == pytest.approx(used_cpu, abs=0.01)
    finally:
        proceed.set()
        thread.join()
    assert not thread.is_alive()
    assert cpu_accounting.snapshot(budget)["worker"] >= observed


@pytest.mark.skipif(sys.platform != "linux", reason="Linux固有の取得失敗を注入する")
@pytest.mark.parametrize("method", ["pthread_getcpuclockid", "clock_gettime"])
def test_unavailable_worker_clock_uses_the_existing_accounting(monkeypatch, method) -> None:
    budget = cpu_accounting.CpuBudget()
    ready, proceed = threading.Event(), threading.Event()
    finished = threading.Event()

    def unavailable(*_args):
        raise OSError("測定できないスレッドCPU時計")

    def work() -> None:
        ready.set()
        assert proceed.wait()
        finished.set()

    thread = threading.Thread(target=work)
    monkeypatch.setattr(time, method, unavailable)
    monkeypatch.setattr(cpu_accounting, "_thread_cpu", lambda: 0.25)
    monkeypatch.setattr(
        cpu_accounting,
        "_process_threads",
        lambda: [types.SimpleNamespace(id=thread.native_id, user_time=0.75, system_time=0.0)],
    )
    with cpu_accounting.activate(budget):
        thread.start()
    try:
        assert ready.wait()
        assert cpu_accounting.snapshot(budget)["worker"] == 0.5
    finally:
        proceed.set()
        thread.join()
    assert finished.is_set() and not thread.is_alive()


@pytest.mark.parametrize("outcome", ["passed", "failed", "skipped"])
@pytest.mark.parametrize("times", [{"setup": 0.125, "call": 0.125, "teardown": 0.25}, {"call": 0.125}])
def test_cpu_report_preserves_outcomes_and_records_total(
    outcome: Literal["passed", "failed", "skipped"], times: dict[str, float]
) -> None:
    class Item:
        def __init__(self) -> None:
            self.stash = pytest.Stash()
            self.nodeid = "cpu_test.py::test_cpu"

    for recorded in (times, {}):
        item = cast(pytest.Item, Item())
        item.stash[pytest_cpu_budget._CPU_TIMES] = recorded
        original = "元の診断" if outcome == "failed" else ("cpu_test.py", 1, "skip理由") if outcome == "skipped" else None
        report = pytest.TestReport(item.nodeid, ("cpu_test.py", 0, "test_cpu"), {}, outcome, original, "teardown")
        hook = pytest_plugin.pytest_runtest_makereport(item, cast(Any, None))
        next(hook)
        with pytest.raises(StopIteration):
            hook.send(report)
        expected_warning = sum(recorded.values()) >= 0.5
        assert report.outcome == outcome
        assert report.longrepr == original
        properties = dict(report.user_properties)
        assert properties["cpu_total_seconds"] == sum(recorded.values())
        assert properties["cpu_limit_seconds"] == 0.5
        assert any(name == "CPU警告" for name, _ in report.sections) == expected_warning


@pytest.mark.parametrize(
    "marker",
    [
        pytest.mark.cpu_limit(True, reason="理由"),
        pytest.mark.cpu_limit("1", reason="理由"),
        pytest.mark.cpu_limit(float("nan"), reason="理由"),
        pytest.mark.cpu_limit(float("inf"), reason="理由"),
        pytest.mark.cpu_limit(0, reason="理由"),
        pytest.mark.cpu_limit(-1, reason="理由"),
        pytest.mark.cpu_limit(1),
        pytest.mark.cpu_limit(1, reason=""),
        pytest.mark.cpu_limit(1, reason="  "),
        pytest.mark.cpu_limit(1, reason=None),
        pytest.mark.cpu_limit(1, 2, reason="理由"),
        pytest.mark.cpu_limit(1, reason="理由", call_limit=True),
        pytest.mark.cpu_limit(1, reason="理由", call_limit=0),
        pytest.mark.cpu_limit(1, reason="理由", call_limit=1.1),
    ],
)
def test_cpu_limit_rejects_invalid_declaration_at_collection(
    request: pytest.FixtureRequest, marker: pytest.MarkDecorator
) -> None:
    assert request.node.parent is not None
    item = pytest.Function.from_parent(request.node.parent, name="cpu_probe", callobj=lambda: None)
    item.add_marker(marker)
    with pytest.raises(pytest.UsageError, match="cpu_limit"):
        pytest_plugin.pytest_collection_modifyitems(request.config, [item])


@pytest.mark.parametrize("value", ["invalid", "0", "-1", "nan", "inf", True])
def test_cpu_limit_rejects_invalid_default(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, value: str | bool
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(request.config, "getini", lambda _name: value)
        with pytest.raises(pytest.UsageError, match="cpu_limit設定"):
            pytest_plugin.pytest_collection_modifyitems(request.config, [])


@pytest.mark.parametrize(
    ("gross", "gc_cpu", "import_cpu", "net_limit", "warned", "failed"),
    [
        (0.8, 0.2, 0.2, 0.5, False, False),
        (1.0, 0.25, 0.25, 0.5, True, False),
        (10.0, 9.75, 0.0, 0.5, False, True),
        (14.999, 13.75, 0.0, 1.5, False, False),
        (15.0, 13.75, 0.0, 1.5, False, True),
        (15.001, 13.75, 0.0, 1.5, False, True),
        (2.0, 0.5, 0.0, 1.5, True, False),
    ],
)
def test_exclusions_do_not_hide_budget_or_gross_overrun(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, gross, gc_cpu, import_cpu, net_limit, warned, failed
) -> None:
    assert request.node.parent is not None
    item = pytest.Function.from_parent(request.node.parent, name="cpu_probe", callobj=lambda: None)
    if net_limit != 0.5:
        item.add_marker(pytest.mark.cpu_limit(net_limit, reason="必要な境界の制御入力"))
    with monkeypatch.context() as patch:
        patch.setattr(request.config.option, "cpu_limit_scale", 1.0)
        pytest_plugin.pytest_collection_modifyitems(request.config, [item])
    item.stash[pytest_cpu_budget._CPU_TIMES] = {"call": gross}
    item.stash[pytest_cpu_budget._CPU_EXCLUSIONS] = {"call": {"gc": gc_cpu, "import": import_cpu}}
    report = pytest.TestReport(item.nodeid, ("cpu_test.py", 0, "test_cpu"), {}, "passed", None, "teardown")
    hook = pytest_plugin.pytest_runtest_makereport(item, cast(Any, None))
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(report)
    assert report.failed is failed
    properties = dict(report.user_properties)
    assert properties["cpu_total_seconds"] == gross
    assert properties["cpu_budget_seconds"] == pytest.approx(gross - gc_cpu - import_cpu)
    assert properties["cpu_excluded_gc_seconds"] == gc_cpu
    assert properties["cpu_excluded_import_seconds"] == import_cpu
    assert properties["cpu_limit_seconds"] == net_limit
    assert properties["cpu_gross_limit_seconds"] == max(10.0, 10 * net_limit)
    assert any(name == "CPU警告" for name, _ in report.sections) is warned


def test_limits_grow_with_the_screen_sizes_checked_in_one_test(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pytest_cpu_budget, "_checked_sizes", {"count": 0})
    assert request.node.parent is not None
    for sizes, limits in ((0, (0.5, 10.0)), (1, (0.5, 10.0)), (3, (1.5, 30.0)), (0, (0.5, 10.0))):
        item = pytest.Function.from_parent(request.node.parent, name="cpu_probe", callobj=lambda: None)
        for phase in ("setup", "call"):
            measured = pytest_cpu_budget.measure(item, phase)
            next(measured)
            if phase == "call":
                for _ in range(sizes):
                    pytest_cpu_budget.count_checked_size()
            with pytest.raises(StopIteration):
                measured.send(None)
        report = pytest.TestReport(item.nodeid, ("cpu_test.py", 0, "test_cpu"), {}, "passed", None, "teardown")
        pytest_cpu_budget.apply_report(item, report)
        properties = dict(report.user_properties)
        assert (properties["cpu_limit_seconds"], properties["cpu_gross_limit_seconds"]) == limits


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("initial", {"gc": 0.2, "import": 0.3}),
        ("explicit", {"gc": 0.0, "import": 0.0}),
        ("young", {"gc": 0.0, "import": 0.0}),
        ("explicit-import", {"gc": 0.0, "import": 0.3}),
        ("young-import", {"gc": 0.0, "import": 0.3}),
        ("worker-initial", {"gc": 0.2, "import": 0.0}),
        ("worker-explicit", {"gc": 0.0, "import": 0.0}),
        ("worker-young", {"gc": 0.0, "import": 0.0}),
        ("foreign-gc-import", {"gc": 0.2, "import": 0.3}),
    ],
)
def test_accounting_joins_import_gc_and_keeps_owned_collection(monkeypatch, mode, expected) -> None:
    clock: collections.defaultdict[int, float] = collections.defaultdict(float)
    worker = mode.startswith("worker-")
    operation = mode.removeprefix("worker-")
    name = "cpu_accounting_controlled_probe"
    original_import = cpu_accounting._state.original_import

    def collection(*_args, **_kwargs):
        info = {"generation": 0 if operation.startswith("young") else 2, "collected": 0, "uncollectable": 0}
        for callback in gc.callbacks:
            callback("start", info)
        clock[threading.get_ident()] += 0.2
        for callback in gc.callbacks:
            callback("stop", info)
        return 0

    def importing(module_name, *args, **kwargs):
        if module_name != name:
            return original_import(module_name, *args, **kwargs)
        if operation == "explicit-import":
            gc.collect()
        elif operation == "foreign-gc-import":
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(collection).result()
        else:
            collection()
        clock[threading.get_ident()] += 0.3
        module = types.ModuleType(name)
        sys.modules[name] = module
        return module

    def execute():
        if operation in {"initial", "explicit-import", "young-import", "foreign-gc-import"}:
            importlib.import_module(name)
        elif operation == "explicit":
            gc.collect()
        else:
            collection()

    automatic = gc.isenabled()

    gc.disable()
    # snapshotは全スレッドの自動GCを数えるため、止めてから基準を取り、
    # 他のスレッドの実時間の自動GCを差分へ入れない。 pyfltr: allow-comment(外部制約)
    before = cpu_accounting.snapshot()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(cpu_accounting, "_thread_cpu", lambda: clock[threading.get_ident()])
            patch.setattr(cpu_accounting._state, "original_import", importing)
            patch.setattr(cpu_accounting._state, "original_collect", collection)
            if worker:
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(execute).result()
            else:
                execute()
        after = cpu_accounting.snapshot()
        assert {key: after[key] - before[key] for key in expected} == pytest.approx(expected)
    finally:
        if automatic:
            gc.enable()
        sys.modules.pop(name, None)


@pytest.mark.skipif(sys.platform == "win32", reason="pytest-timeoutのsignal方式はPOSIXだけで使われる")
def test_timeout_during_gc_accounting_still_stops_test(tmp_path: pathlib.Path) -> None:
    (tmp_path / "gc_timeout_test.py").write_text(
        "import time\n"
        "from agent_toolkit._testing import cpu_accounting\n"
        "def test_body(monkeypatch):\n"
        "    def slow_clock():\n"
        "        monkeypatch.setattr(cpu_accounting, '_thread_cpu', time.thread_time)\n"
        "        time.sleep(1)\n"
        "        return time.thread_time()\n"
        "    monkeypatch.setattr(cpu_accounting, '_thread_cpu', slow_clock)\n"
        "    cpu_accounting._state.original_collect()\n"
        "    time.sleep(3)\n",
        encoding="utf-8",
    )
    result = _run_child_pytest(
        tmp_path,
        "-p",
        "pytest_timeout",
        "--timeout=0.5",
        "-W",
        "error::pytest.PytestUnraisableExceptionWarning",
        "--junitxml=result.xml",
        "gc_timeout_test.py",
    )
    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, output
    assert "Failed: Timeout (>0.5s)" in output
    assert "PytestUnraisableExceptionWarning" not in output
    (case,) = ET.parse(tmp_path / "result.xml").iter("testcase")
    assert float(case.attrib["time"]) < 3.0, output
