"""判断（`atk run-skill`の子プロセス）の起動と回収。  pyfltr: allow-comment

起動は待たずに戻り、`judgments/<ID>/launch.json`にPID・起動時刻・起動の識別を残し、起動の識別を
環境変数`AGENT_TOOLKIT_LOOP_LAUNCH`で`atk run-skill`へ渡す。回収は周期ごとに終了を確かめ、
run-skillが自分の実行の結果を検証した時だけ書く完了記録（`confirmed.json`）のうち、起動の識別が一致するものだけを
`JudgmentFinished`の成功にする。完了記録が無い終了は、`result.json`があっても失敗とする。
スケジューラーが起動し直した後も、`launch.json`のPIDで実行中かを確かめ、終了していれば同じように回収する。
判断が失効した（相が進んだ）時は、作用`StopJudgment`で子を止める。
起動した子は、プロセス識別を`launch.json`へ原子的に公開してから専用のスレッドへ渡し、そのスレッドが終了を待って回収する。
即時に終わった子も公開までは回収されない（ゾンビとして識別を読める）ので、通常の判断の結果として回収する。
記録を公開できなければ子を止めて回収し、起動の失敗にする。生死と停止は`launch.json`のプロセス識別だけで決め、
起動の仕事と周期の間で子のハンドルを共有しない。
"""

from __future__ import annotations

import json
import pathlib
import secrets
import subprocess
import sys
import threading
import time
from typing import Any

import psutil

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import children, judgments, lanes
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop.store import Store
from agent_toolkit._common import atomic_file, process_scan, process_tree, skill_modes, windows_job
from agent_toolkit._git import command as git_command
from agent_toolkit._plan.locations import private_notes_root

PLUGIN_ROOT = children.PLUGIN_ROOT
TIMEOUT_SECONDS = 900
_GRACE_SECONDS = 120
_STOP_SECONDS = 1.0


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
        # ACCEPTはレーンの差分を読むので、レーンの作業ツリーを読む対象にする。  pyfltr: allow-comment
        source = source.model_copy(update={"diff_stat": _diff_stat(lane, source.report)})
        target = lanes.read_record(lane).get("worktree") or target
    # 判断の子は専用のディレクトリで動かし、private-notesとレーンの作業ツリーは入力として読ませる。  # pyfltr: allow-comment
    # 子が作業ディレクトリへ残したファイル（結果の下書きなど）がWIの採用や統合を止めないようにする。  # pyfltr: allow-comment
    source = source.model_copy(update={"sources": [str(target)]})
    work = judgments.directory(judgment_id) / "work"
    work.mkdir(parents=True, exist_ok=True)
    if not (work / ".git").exists():
        # Codexは信頼済みのGit作業ツリーの外で起動しない。独立受付と同じく空のリポジトリにする。  # pyfltr: allow-comment
        git_command.run(["init", "--quiet", "--template="], work, check=True, capture_output=True)
    if not judgments.input_path(judgment_id).exists():
        judgments.write_input(source)
    argv = children.argv(
        [
            "run-skill",
            "--target-repo",
            str(target),
            "--work-dir",
            str(work),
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
    try:
        started = _creation_time(process)
        record = {"pid": process.pid, "create_time": started, "at": time.time(), "launch": token}
        atomic_file.atomic_write(launch_path(judgment_id), json.dumps(record))
    except BaseException as error:
        # 記録が無ければ周期は子を見つけられない。ここで子孫ごと止めて回収してから失敗にする。  # pyfltr: allow-comment
        failure = process_tree.stop_owned_process(process, context="judgment-launch")
        if failure is not None:
            error.add_note(f"判断の子を回収できない: {failure}")
        raise
    threading.Thread(target=process.wait, name=f"judgment-reaper {judgment_id}", daemon=True).start()
    return f"PID {process.pid}で起動した"


def _creation_time(process: subprocess.Popen[bytes]) -> float | None:
    """起動した子の作成時刻を返す。Windowsは終了した子をPIDで開けないため、保持中のhandleから読む。  pyfltr: allow-comment

    POSIXで子が既に終わって読めない時はNoneを返す。記録の識別が一致しないので、周期は生存とみなさず結果だけを回収し、
    PIDの再利用先を止めることも無い。
    """
    if sys.platform == "win32":
        owned: Any = process
        return process_scan.windows_creation_time(int(owned._handle))  # pylint: disable=protected-access
    try:
        return psutil.Process(process.pid).create_time()
    except psutil.Error:
        return None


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
    launch = _launch(judgment_id)
    try:
        process = psutil.Process(int(launch["pid"]))
        return process.create_time() == launch.get("create_time") and process.status() != psutil.STATUS_ZOMBIE
    except KeyError, TypeError, ValueError, psutil.Error:
        return False


def _kill(judgment_id: str) -> None:
    launch = _launch(judgment_id)
    try:
        root = psutil.Process(int(launch["pid"]))
        if root.create_time() != launch.get("create_time"):
            return
    except KeyError, TypeError, ValueError, psutil.Error:
        return
    # 期限切れの回収は周期のスレッドで動くので、待ちを`jobs.CYCLE_CALL_SECONDS`に収める。  # pyfltr: allow-comment
    # 終了した子の回収は起動時のスレッドが行う。  # pyfltr: allow-comment
    process_tree.stop_tree(root, timeout=_STOP_SECONDS)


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
