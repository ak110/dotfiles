from __future__ import annotations

import sys

if __name__ == "__main__":
    # 起動元の配布物は、会話の終了・更新・掃引の回収で掃引中にも消えるため、使うコードを始めに全部読み込む。
    # pyfltr: allow-comment(判断の理由)
    sys.set_lazy_imports_filter(lambda *_: False)

import contextlib
import datetime
import io
import os
import pathlib
import threading
import traceback

from agent_toolkit._atk import outcome, trial_worktree
from agent_toolkit._atk.managed_temp import paths, sweep
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import environment_usage, module_launch, plugin_environment, plugin_manifest
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.display_time import format_display_time_with_offset
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.windows_job import start_detached_process

_DIAGNOSTICS_NAME = ".sweep/last-auto-sweep.log"
_FAILURES_NAME = ".sweep/auto-sweep-failures.log"
_FAILURE_RUNS = 5
_FAILED_TARGETS = 20
_RUN_MARK = "## "
_ROOT = pathlib.Path(__file__).resolve().parents[3]
DISABLE_AUTOMATIC_SWEEP_ENV = "AGENT_TOOLKIT_DISABLE_AUTOMATIC_SWEEP"


def schedule(now: datetime.datetime) -> None:
    if os.environ.get(DISABLE_AUTOMATIC_SWEEP_ENV) == "1":
        return
    try:
        due, low = sweep.automatic_sweep_status(now)
        if not due:
            return
        diagnostic = paths.state_root_path() / _DIAGNOSTICS_NAME
        _start_worker()
    except (OSError, ManagedTempError) as error:
        outcome.report_warning(
            f"managed-tempの自動掃引を起動できなかった: {error}",
            next_action="次のatk起動でも失敗する場合は、update-dotfilesで依存環境を確認してください",
        )
        return
    if low:
        outcome.report_warning(
            "一時ルートを含むディスクの空きが下限を割ったため、自動掃引をバックグラウンドで開始した",
            next_action=f"空き不足が続く場合は {diagnostic} の回収結果、{diagnostic.with_name(pathlib.PurePath(_FAILURES_NAME).name)} の失敗の記録、一時ルート内外の使用量を確認してください",
        )


def _start_worker() -> None:
    worker, _ = start_detached_process(
        module_launch.command(_ROOT, "agent_toolkit._atk.managed_temp.auto_sweep"),
        windows=os.name == "nt",
    )
    threading.Thread(target=worker.wait, daemon=True).start()


def _interruption(error: Exception) -> str:
    stream = io.StringIO()
    with contextlib.redirect_stderr(stream):
        outcome.report_warning(
            f"managed-tempの自動掃引が途中で止まった: {type(error).__name__}: {error}",
            next_action=for_error(
                error, known="下の呼び出し履歴と上の実行元から原因を調べてください。掃引は次のatkの起動でやり直されます"
            ),
        )
    return stream.getvalue() + "".join(traceback.format_tb(error.__traceback__, limit=-5))


def _collect_diagnostics() -> tuple[str, str]:
    failures, report = io.StringIO(), io.StringIO()
    try:
        result = sweep.sweep_managed_temp(now=datetime.datetime.now().astimezone(), retry_trials=trial_worktree.retry_for_sweep)
    except Exception as error:  # noqa: BLE001  # CLIから切り離した自動掃引の例外も診断に残す
        return _interruption(error), ""
    if result.interrupted is not None:
        return _interruption(result.interrupted), ""
    with contextlib.redirect_stderr(failures):
        for path, reason in result.failed[:_FAILED_TARGETS]:
            outcome.report_warning(
                f"managed-tempの対象を自動削除できなかった: {path}: {reason}",
                next_action="表示された所有者と権限を確認してください。Dockerなど別の所有者で作った対象は、作成した手段で回収してください",
            )
        if (omitted := len(result.failed) - _FAILED_TARGETS) > 0:
            print(f"ほかに{omitted}件の対象を自動削除できなかった", file=failures)
    with contextlib.redirect_stderr(report):
        for path, reason in dict.fromkeys(result.path_limited):
            print(f"managed-tempの対象をパス長の上限で保持: {path}: {reason}", file=report)
        if result.pressure is not None:
            _report_space_pressure(result.pressure)
    return failures.getvalue(), report.getvalue()


def _run_header() -> str:
    version = plugin_manifest.text(plugin_manifest.load(_ROOT), "version") or "不明"
    now = datetime.datetime.now().astimezone()
    return f"{_RUN_MARK}{format_display_time_with_offset(now)} バージョン: {version} 実行元: {_ROOT}（{sys.executable}）\n"


def _keep_failure(path: pathlib.Path, entry: str) -> None:
    """続く掃引の結果で失敗の手掛かりが消えないよう、回収の報告とは別のファイルに直近の分を残す。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        previous = path.read_text(encoding="utf-8")
    except OSError, ValueError:
        previous = ""
    runs = [_RUN_MARK + run for run in f"\n{previous}".split(f"\n{_RUN_MARK}")[1:]]
    atomic_write(path, "\n".join([entry.rstrip("\n"), *(run.rstrip("\n") for run in runs)][:_FAILURE_RUNS]) + "\n")


def _run_worker() -> None:
    header = _run_header()
    prefix = pathlib.Path(sys.prefix).resolve()
    shared = prefix.parent == (plugin_environment.runtime_data(os.environ) / "environments").resolve()
    with environment_usage.lock(prefix) if shared else contextlib.nullcontext():
        failures, report = _collect_diagnostics()
        with contextlib.suppress(OSError, ManagedTempError):
            if failures:
                _keep_failure(paths.state_root() / _FAILURES_NAME, header + failures)
            if report:
                atomic_write(paths.state_root() / _DIAGNOSTICS_NAME, header + report)


def _report_space_pressure(pressure: sweep.SpacePressure) -> None:
    gib = 1024**3
    if pressure.reclaimed_bytes:
        top = ", ".join(f"{name}={size / gib:.2f}GiB" for name, size in pressure.top_reclaimed)
        outcome.report_warning(
            f"managed-tempの空きが下限（容量の10%）を割ったため、使用中でない対象を古い順に回収した: "
            f"空き {pressure.free_before / gib:.1f}GiB→{pressure.free_after / gib:.1f}GiB"
            f"（回収 {pressure.reclaimed_bytes / gib:.2f}GiB）。回収量の上位: {top}",
            next_action="回収量の上位の対象を作成した作業が参照後に回収していたかを確かめると、再発を防げる",
        )
    if pressure.still_low:
        held = "、".join(f"{name}={size / gib:.2f}GiB（{reason}）" for name, size, reason in pressure.top_retained)
        outcome.report_warning(
            f"一時ルートを含むディスクの空きが下限（容量の10%）を割っており、自動掃引後も空きが不足している: "
            f"空き {pressure.free_after / gib:.1f}GiB / 容量 {pressure.total / gib:.1f}GiB"
            + (f"。保持した主な対象: {held}" if held else ""),
            next_action="この会話が作った作業用ディレクトリを確認し、利用が終わった複製を回収する。一時ルート内外の使用量も確認してください",
        )


if __name__ == "__main__":
    _run_worker()
