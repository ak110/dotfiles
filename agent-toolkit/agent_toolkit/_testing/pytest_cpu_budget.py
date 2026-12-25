import math
import sys
import time
from collections.abc import Generator
from typing import Any

import pytest
from _pytest.terminal import TerminalReporter

from agent_toolkit._testing import cpu_accounting

_CPU_TIMES = pytest.StashKey[dict[str, float]]()
_CPU_LIMIT = pytest.StashKey[tuple[float, str]]()
_CPU_EXCLUSIONS = pytest.StashKey[dict[str, dict[str, float]]]()
_CPU_GROSS_LIMIT = pytest.StashKey[float]()
_CPU_BUDGET = pytest.StashKey[cpu_accounting.CpuBudget]()
_CALL_CPU_BUDGET = pytest.StashKey[cpu_accounting.CpuBudget]()
_CALL_ONLY = pytest.StashKey[bool]()
_CPU_PROCESS_STARTED = pytest.StashKey[float]()
_CPU_WARNING = "CPU警告"
_checked_sizes = {"count": 0}


def count_checked_size() -> None:
    _checked_sizes["count"] += 1


def measure(item: pytest.Item, phase: str) -> Generator[None, object, object]:
    budget_key = _CALL_CPU_BUDGET if phase == "call" and item.stash.get(_CALL_ONLY, False) else _CPU_BUDGET
    budget = item.stash.setdefault(budget_key, cpu_accounting.CpuBudget())
    if phase == "setup":
        _checked_sizes["count"] = 0
    with cpu_accounting.activate(budget):
        excluded = cpu_accounting.main_snapshot()
        if _CPU_PROCESS_STARTED not in item.stash:
            item.stash[_CPU_PROCESS_STARTED] = time.process_time()
        started = time.thread_time()
        try:
            return (yield)
        finally:
            finished = time.thread_time()
            after = cpu_accounting.main_snapshot()
            item.stash.setdefault(_CPU_TIMES, {})[phase] = finished - started
            item.stash.setdefault(_CPU_EXCLUSIONS, {})[phase] = {key: after[key] - excluded[key] for key in ("gc", "import")}


def _worker_times(owner: cpu_accounting.CpuBudget | None) -> dict[str, float]:
    return cpu_accounting.snapshot(owner) if owner is not None else {"worker": 0.0, "gc": 0.0, "import": 0.0}


def apply_report(item: pytest.Item, report: pytest.TestReport) -> None:
    if report.when == "teardown":
        recorded = item.stash.get(_CPU_TIMES, {})
        times = {phase: recorded.get(phase, 0.0) for phase in ("setup", "call", "teardown")}
        limit, reason = item.stash.get(_CPU_LIMIT, (0.5, "通常上限"))
        sizes = max(1, _checked_sizes["count"])
        limit *= sizes
        call_only = item.stash.get(_CALL_ONLY, False)
        shared_workers = _worker_times(item.stash.get(_CPU_BUDGET, None))
        call_workers = _worker_times(item.stash.get(_CALL_CPU_BUDGET, None))
        worker_total = shared_workers["worker"] + call_workers["worker"]
        total = sum(times.values()) + worker_total
        scope_total = times["call"] + call_workers["worker"] if call_only else total
        process_start = item.stash.get(_CPU_PROCESS_STARTED, None)
        process_total = time.process_time() - process_start if process_start is not None else 0.0
        excluded = item.stash.get(_CPU_EXCLUSIONS, {})
        workers = call_workers if call_only else shared_workers
        deductions = {
            kind: sum(excluded.get(phase, {}).get(kind, 0.0) for phase in (("call",) if call_only else times)) + workers[kind]
            for kind in ("gc", "import")
        }
        budget = max(0.0, scope_total - sum(deductions.values()))
        gross_limit = item.stash.get(_CPU_GROSS_LIMIT, 10.0) * sizes
        report.user_properties.extend(
            [(f"cpu_{phase}_seconds", times.get(phase, 0.0)) for phase in ("setup", "call", "teardown")]
            + [
                ("cpu_total_seconds", total),
                ("cpu_worker_seconds", worker_total),
                ("cpu_non_target_seconds", max(0.0, total - scope_total)),
                ("cpu_limit_scope", "call" if call_only else "test"),
                ("cpu_process_seconds", process_total),
                ("cpu_unattributed_seconds", max(0.0, process_total - total)),
                ("cpu_excluded_gc_seconds", deductions["gc"]),
                ("cpu_excluded_import_seconds", deductions["import"]),
                ("cpu_budget_seconds", budget),
                ("cpu_limit_seconds", limit),
                ("cpu_gross_limit_seconds", gross_limit),
                ("cpu_limit_reason", reason),
            ]
        )
        if budget >= limit:
            scope = "call" if call_only else "test"
            report.sections.append(
                (
                    _CPU_WARNING,
                    f"{item.nodeid}: net ({scope})={budget:.6f}s, limit={limit:g}s, reason={' '.join(reason.split())}",
                )
            )
        if total >= gross_limit:
            diagnostic = (
                f"CPU gross上限: {item.nodeid}: gross={total:.6f}s, limit={gross_limit:g}s, "
                f"phases={times}, worker={worker_total:.6f}s"
            )
            report.sections.append(("CPU gross上限", diagnostic))
            if report.passed:
                report.outcome = "failed"
                report.longrepr = diagnostic


def summarize_warnings(terminalreporter: TerminalReporter) -> None:
    rows = sorted(
        line
        for reports in terminalreporter.stats.values()
        for report in reports
        if isinstance(report, pytest.TestReport) and report.when == "teardown"
        for name, line in report.sections
        if name == _CPU_WARNING
    )
    if rows:
        terminalreporter.write_sep("=", f"{_CPU_WARNING} ({len(rows)}件)")
        for line in rows:
            terminalreporter.write_line(line)


def configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "cpu_limit(seconds, reason, call_limit=None): 理由付き所有CPU警告ライン。"
        "call_limitを指定すると警告は試験本体だけで判定し、grossエラーラインはsecondsから決める",
    )


def add_options(parser: pytest.Parser) -> None:
    parser.addini("cpu_limit", "試験が所有するnet CPUの警告ライン（秒）", default="0.5")
    parser.addoption(
        "--cpu-limit-scale",
        type=float,
        default=1.0,
        help="試験が所有するCPUのnetとgrossの上限に適用する係数",
    )


# 画面の試験は同じプロセスのサーバーで全部の要求を暗号化し、復号する。 pyfltr: allow-comment(判断の理由)
_ENCRYPTED_SCREEN_FACTOR = 2


def _valid_seconds(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and 0 < value <= sys.float_info.max


def set_limits(config: pytest.Config, items: list[pytest.Item]) -> None:
    try:
        configured_limit = config.getini("cpu_limit")
        if isinstance(configured_limit, bool):
            raise ValueError("真偽値はCPU秒数でない")
        default_limit = float(configured_limit)
    except (TypeError, ValueError, OverflowError) as error:
        raise pytest.UsageError("cpu_limit設定には正の有限秒数を指定してください") from error
    if not math.isfinite(default_limit) or default_limit <= 0:
        raise pytest.UsageError("cpu_limit設定には正の有限秒数を指定してください")
    scale = config.getoption("cpu_limit_scale")
    if not isinstance(scale, float) or not math.isfinite(scale) or scale <= 0:
        raise pytest.UsageError("--cpu-limit-scaleには正の有限値を指定してください")
    for item in items:
        marker = item.get_closest_marker("cpu_limit")
        seconds: Any = default_limit
        reason = "通常上限"
        call_limit = None
        if item.get_closest_marker("browser") and not item.get_closest_marker("plain_transport"):
            seconds, reason = _ENCRYPTED_SCREEN_FACTOR * default_limit, "暗号化した通信で動かす画面試験の上限"
        if marker is not None:
            if len(marker.args) != 1 or "reason" not in marker.kwargs or marker.kwargs.keys() - {"reason", "call_limit"}:
                raise pytest.UsageError(f"{item.nodeid}: cpu_limit(seconds, reason=..., call_limit=None) が必要")
            seconds, reason = marker.args[0], marker.kwargs["reason"]
            call_limit = marker.kwargs.get("call_limit")
        if not (_valid_seconds(seconds) and isinstance(reason, str) and reason.strip()):
            raise pytest.UsageError(f"{item.nodeid}: cpu_limitには正有限値と非空のreasonを指定してください")
        if call_limit is not None and (not _valid_seconds(call_limit) or call_limit > seconds):
            raise pytest.UsageError(f"{item.nodeid}: cpu_limitのcall_limitにはseconds以下の正有限値を指定してください")

        gross = max(10.0, 10 * float(seconds))
        if not math.isfinite(gross * scale):
            raise pytest.UsageError(
                f"{item.nodeid}: 係数適用後のCPU上限が有限値ではありません。"
                "--cpu-limit-scaleまたはcpu_limitを下げて再実行してください"
            )
        item.stash[_CALL_ONLY] = call_limit is not None
        item.stash[_CPU_LIMIT] = (float(seconds if call_limit is None else call_limit) * scale, reason)
        item.stash[_CPU_GROSS_LIMIT] = gross * scale
