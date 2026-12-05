"""判断（`atk run-skill`の子プロセス）の起動と回収。  pyfltr: allow-comment

起動は待たずに戻り、`judgments/<ID>/launch.json`にPID・起動時刻・起動の識別を残し、起動の識別を
環境変数`AGENT_TOOLKIT_LOOP_LAUNCH`で`atk run-skill`へ渡す。回収は周期ごとに終了を確かめ、
run-skillが自分の実行の結果を検証した時だけ書く完了記録（`confirmed.json`）のうち、起動の識別が一致するものだけを
`JudgmentFinished`の成功にする。完了記録が無い終了は、`result.json`があっても失敗とする。
スケジューラーが起動し直した後も、`launch.json`のPIDで実行中かを確かめ、終了していれば同じように回収する。
判断が失効した（相が進んだ）時は、作用`StopJudgment`で子を止める。
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import secrets
import subprocess
import sys
import time
from typing import Any

import psutil

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import children, judgments, lanes
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop.store import Store
from agent_toolkit._common import process_tree, skill_modes, windows_job
from agent_toolkit._git import command as git_command
from agent_toolkit._plan.locations import private_notes_root

PLUGIN_ROOT = children.PLUGIN_ROOT
TIMEOUT_SECONDS = 900
_GRACE_SECONDS = 120
_STOP_SECONDS = 1.0
_REAP_SECONDS = 1.0
_handles: dict[str, subprocess.Popen[bytes]] = {}


def launch_path(judgment_id: str) -> pathlib.Path:
    return judgments.directory(judgment_id) / "launch.json"


def log_path(judgment_id: str) -> pathlib.Path:
    return judgments.directory(judgment_id) / "run.log"


def launched(judgment_id: str) -> bool:
    return launch_path(judgment_id).is_file()


def launch(source: m.SelectInput | m.AcceptInput | m.CommentInput | m.EscalateInput, store: Store) -> str:
    judgment_id = source.judgment_id
    target = private_notes_root()
    if isinstance(source, m.CommentInput):
        report = _report(store, source.request.report_id) if source.request.report_id else None
        source = source.model_copy(update={"report": report, "repos": _repos()})
    if isinstance(source, m.AcceptInput) and (lane := store.state.lanes.get(source.lane.lane_id)) is not None:
        # ACCEPTはレーンの差分を読むので、レーンの作業ツリーで動かす。  pyfltr: allow-comment
        source = source.model_copy(update={"diff_stat": _diff_stat(lane, source.report)})
        target = lanes.read_record(lane).get("worktree") or target
    if not judgments.input_path(judgment_id).exists():
        judgments.write_input(source)
    argv = children.argv(
        [
            "run-skill",
            "--target-repo",
            str(target),
            "--timeout",
            str(TIMEOUT_SECONDS),
            "--args",
            f"{source.kind} {judgment_id}",
            "--result-file",
            str(judgments.result_path(judgment_id)),
            "agent-toolkit:process-loop",
        ]
    )
    env = children.environment(None)
    token = secrets.token_hex(16)
    env[skill_modes.PROCESS_LOOP_LAUNCH_ENV] = token
    with log_path(judgment_id).open("ab") as log:
        process = windows_job.start_independent_process(
            argv,
            cwd=PLUGIN_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            windows=sys.platform == "win32",
        )
    _handles[judgment_id] = process
    started = psutil.Process(process.pid).create_time()
    launch_path(judgment_id).write_text(
        json.dumps({"pid": process.pid, "create_time": started, "at": time.time(), "launch": token}), encoding="utf-8"
    )
    return f"PID {process.pid}で起動した"


def stop(judgment_id: str) -> str:
    if not launched(judgment_id):
        return "起動の記録が無い"
    _kill(judgment_id)
    return "失効した判断の子を止めた"


def finished(state: m.LoopState, now: float) -> list[m.JudgmentFinished]:
    results = []
    for pending in state.judgments.values():
        if launched(pending.judgment_id) and (result := _collect(pending.judgment_id, now)) is not None:
            results.append(result)
    return results


def any_finished(state: m.LoopState) -> bool:
    return any(launched(judgment_id) and not _alive(judgment_id) for judgment_id in state.judgments)


def _collect(judgment_id: str, now: float) -> m.JudgmentFinished | None:
    if _alive(judgment_id):
        launch = _launch(judgment_id)
        if now - float(launch.get("at", now)) <= TIMEOUT_SECONDS + _GRACE_SECONDS:
            return None
        _kill(judgment_id)
        return m.JudgmentFinished(judgment_id=judgment_id, outcome="timeout", detail=f"{TIMEOUT_SECONDS}秒を超えた")
    _handles.pop(judgment_id, None)
    try:
        result = judgments.read_confirmed(judgment_id, launch=str(_launch(judgment_id).get("launch", "")))
    except judgments.DecisionError as error:
        return m.JudgmentFinished(judgment_id=judgment_id, outcome="failed", detail=f"{error}\n{_log_tail(judgment_id)}"[:800])
    return m.JudgmentFinished(judgment_id=judgment_id, outcome="ok", result=result.model_dump(mode="json"))


def _launch(judgment_id: str) -> dict[str, Any]:
    try:
        value = json.loads(launch_path(judgment_id).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _alive(judgment_id: str) -> bool:
    handle = _handles.get(judgment_id)
    if handle is not None:
        return handle.poll() is None
    launch = _launch(judgment_id)
    try:
        process = psutil.Process(int(launch["pid"]))
        return process.create_time() == launch.get("create_time") and process.status() != psutil.STATUS_ZOMBIE
    except KeyError, TypeError, ValueError, psutil.Error:
        return False


def _kill(judgment_id: str) -> None:
    handle = _handles.pop(judgment_id, None)
    launch = _launch(judgment_id)
    try:
        root = psutil.Process(handle.pid if handle is not None else int(launch["pid"]))
        if handle is None and root.create_time() != launch.get("create_time"):
            return
    except KeyError, TypeError, ValueError, psutil.Error:
        return
    # 期限切れの回収は周期のスレッドで動くので、待ちを`jobs.CYCLE_CALL_SECONDS`に収める。  # pyfltr: allow-comment
    process_tree.stop_tree(root, timeout=_STOP_SECONDS)
    if handle is not None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            handle.wait(timeout=_REAP_SECONDS)


def _log_tail(judgment_id: str) -> str:
    try:
        data = log_path(judgment_id).read_bytes()[-600:]
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace").strip()


def _repos() -> list[str]:
    try:
        return [repository.repo_id for repository in config_settings.resolve_configured_repositories()]
    except OSError, ValueError:
        return []


def _report(store: Store, report_id: str) -> m.Report | None:
    path = store.reports / f"{pathlib.PurePath(report_id).name}.json"
    try:
        return m.Report.model_validate_json(path.read_bytes())
    except OSError, ValueError:
        return None


def _diff_stat(lane: m.Lane, report: m.LaneReport) -> str:
    try:
        record = lanes.read_record(lane)
    except (OSError, ValueError) as error:
        return f"差分の統計を取れない: {error}"
    base = record.get("initial_head") or record["base_branch"]
    result = git_command.run(["diff", "--stat", base, report.head], record["repo"], capture_output=True, text=True)
    return (result.stdout if result.returncode == 0 else result.stderr).strip()[-4000:]
