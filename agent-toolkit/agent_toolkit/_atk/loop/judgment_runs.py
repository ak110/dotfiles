"""判断の子プロセス（`atk run-skill ... --result-file`）の起動・停止・回収。  pyfltr: allow-comment

判断はスケジューラーと独立したプロセスとして動き、スケジューラーが強制終了されても続く。
起動したプロセスの識別を`judgments/<ID>/process.json`へ書き、回収はその生死と`result.json`だけから決める。
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import time
from collections.abc import Iterator
from typing import Any

from agent_toolkit._atk.loop import children, judgments, lanes
from agent_toolkit._atk.loop import model as m
from agent_toolkit._common.atomic_file import atomic_write

TIMEOUT_SECONDS = 900
_GRACE_SECONDS = 300
Outcome = tuple[bool, str]


def _process_path(judgment_id: str) -> pathlib.Path:
    return judgments.directory(judgment_id) / "process.json"


def _read_process(judgment_id: str) -> dict[str, Any] | None:
    try:
        value = json.loads(_process_path(judgment_id).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def start(effect: m.StartJudgment, state: m.LoopState) -> Outcome:
    source = effect.input
    lane = state.lanes.get(source.lane.lane_id) if isinstance(source, m.AcceptInput) else None
    if isinstance(source, m.AcceptInput) and lane is not None:
        source = source.model_copy(update={"diff_stat": _diff_stat(lane, source.report)})
    if not judgments.input_path(source.judgment_id).exists():
        judgments.write_input(source)
    target = lanes.repository(lane.repo).worktree if lane else lanes.default_worktree(state)
    args = ["run-skill", "--timeout", str(TIMEOUT_SECONDS), "--args", f"{source.kind} {source.judgment_id}"]
    args += ["--result-file", str(judgments.result_path(source.judgment_id))]
    if target is not None:
        args += ["--target-repo", str(target)]
    directory = judgments.directory(source.judgment_id)
    process = children.spawn([*args, "agent-toolkit:process-loop"], session_id=None, log=directory / "run.log", cwd=target)
    atomic_write(_process_path(source.judgment_id), json.dumps({"process": process, "started_at": time.time()}))
    return True, f"判断の子を起動した（PID {process.get('pid')}）"


def reconcile_start(effect: m.StartJudgment) -> Outcome | None:
    return (True, "起動の記録がある") if _read_process(effect.input.judgment_id) else None


def stop(effect: m.StopJudgment) -> Outcome:
    record = _read_process(effect.judgment_id)
    if record is not None:
        children.stop(record.get("process"))
    return True, "失効した判断の子を止めた" if record else "起動の記録が無い"


def any_ended(state: m.LoopState) -> bool:
    for pending in state.judgments.values():
        record = _read_process(pending.judgment_id)
        if record is not None and not children.alive(record.get("process")):
            return True
    return False


def collect(state: m.LoopState, now: float) -> Iterator[m.JudgmentFinished]:
    starting = {
        effect.input.judgment_id
        for effect in (*state.outbox.values(), *state.inflight.values())
        if isinstance(effect, m.StartJudgment)
    }
    for pending in state.judgments.values():
        record = None if pending.judgment_id in starting else _read_process(pending.judgment_id)
        if record is None:
            continue
        if children.alive(record.get("process")):
            if now - float(record.get("started_at", now)) > TIMEOUT_SECONDS + _GRACE_SECONDS:
                children.stop(record.get("process"))
                yield m.JudgmentFinished(
                    judgment_id=pending.judgment_id, outcome="timeout", detail="判断の子が上限を過ぎても終わらない"
                )
            continue
        try:
            result = judgments.read_result(pending.judgment_id, run_id=None)
        except judgments.DecisionError as error:
            yield m.JudgmentFinished(
                judgment_id=pending.judgment_id, outcome="failed", detail=f"{error}\n{_log_tail(pending.judgment_id)}"[:2000]
            )
            continue
        yield m.JudgmentFinished(judgment_id=pending.judgment_id, outcome="ok", result=result.model_dump(mode="json"))


def _log_tail(judgment_id: str) -> str:
    try:
        return (judgments.directory(judgment_id) / "run.log").read_text(encoding="utf-8", errors="replace")[-600:]
    except OSError:
        return ""


def _diff_stat(lane: m.Lane, report: m.LaneReport) -> str:
    try:
        record = lanes.read_record(lane)
    except (OSError, ValueError) as error:
        return f"差分の統計を取れない: {error}"
    result = subprocess.run(
        ["git", "-C", record["repo"], "diff", "--stat", record.get("initial_head") or record["base_branch"], report.head],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return (result.stdout if result.returncode == 0 else result.stderr).strip()[-4000:]
