"""常駐スケジューラーの作用の実行と、再起動時の照会。  pyfltr: allow-comment

段S2では報告・通知・処置の書き込みだけを実行する。レーン・判断の起動・公開の作用はS3〜S5で加え、
それまでは失敗として記録し、状態機械の失敗時の遷移に任せる。
"""

from __future__ import annotations

import subprocess

from agent_toolkit._atk.config_resolution import resolve_mutable_setting
from agent_toolkit._atk.config_settings import parse_progress_report_argv
from agent_toolkit._atk.loop import judgment_runs, lanes, observe, reports
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop.store import Store
from agent_toolkit._common import process_tree

Outcome = tuple[bool, str]
DEFAULT_REPORT_MINUTES = 60
_NOTIFY_TIMEOUT = 60


def report_interval() -> float:
    try:
        minutes = int(resolve_mutable_setting("progress_report_minutes"))
    except OSError, ValueError:
        minutes = 0
    return (minutes if minutes > 0 else DEFAULT_REPORT_MINUTES) * 60.0


def execute(effect: m.Effect, store: Store) -> Outcome:
    if isinstance(effect, m.PublishReport):
        report = reports.build_report(
            store.state, report_id=effect.report_id, kind=effect.report_kind, since=effect.since, now=effect.at
        )
        return True, str(store.write_report(report))
    if isinstance(effect, m.WriteResponse):
        return True, str(store.write_response(effect.response))
    if isinstance(effect, m.Notify):
        return _notify(effect, store)
    if isinstance(effect, m.StartJudgment):
        return judgment_runs.start(effect, store.state)
    if isinstance(effect, m.StopJudgment):
        return judgment_runs.stop(effect)
    return lanes.execute(effect, store.state)


def reconcile(effect: m.Effect, store: Store) -> Outcome | None:
    """再起動時に終了の記録が無い作用の結果を実物から決める。Noneは「実行し直す」を表す。  pyfltr: allow-comment"""
    if isinstance(effect, m.Notify):
        return False, "送信の途中で止まったため、重複を避けて再送しない"
    if isinstance(effect, m.StartJudgment):
        return judgment_runs.reconcile_start(effect)
    if isinstance(effect, m.AcquireLease):
        held = {row.file for row in observe.read_queue().processing() if row.owner == store.state.scheduler_id}
        return (True, "リースを取得済み") if set(effect.wis) <= held else None
    if isinstance(effect, (m.StartWorker, m.SendToLane)):
        return lanes.reconcile(effect, store.state)
    return None


def _notify(effect: m.Notify, store: Store) -> Outcome:
    try:
        argv = parse_progress_report_argv(resolve_mutable_setting("progress_report_argv"))
    except (OSError, ValueError) as error:
        return False, f"送信操作の設定を読めない: {error}"
    if not argv:
        return True, "送信操作（progress_report_argv）が未設定のため送らない"
    path = store.reports / f"{effect.report_id}.json"
    try:
        body = reports.render_markdown(m.Report.model_validate_json(path.read_bytes()))
    except OSError, ValueError:
        body = effect.title
    try:
        result = process_tree.run_with_timeout(
            [*argv, body],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_NOTIFY_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return False, f"送信操作を起動できない: {error}"
    if result.returncode != 0:
        return False, f"送信操作が終了{result.returncode}: {(result.stderr or result.stdout).strip()[:300]}"
    return True, "送信した"
