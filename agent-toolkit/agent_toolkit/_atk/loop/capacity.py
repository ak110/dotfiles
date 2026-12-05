"""並行レーン数をQCDの観測から決める。時計と外部の観測を引数で受け取る純関数だけを置く。  pyfltr: allow-comment

ユーザーに尋ねず、直近の窓（`WINDOW_SECONDS`）の統合待ち・処理時間・手戻り・競合と、CPUと利用枠の余裕から1ずつ増減する。
増やすのは、どのレーンにも割り当てていない処理可能なWIがあり、今の枠が埋まっている時である。
CPUの負荷を観測できない窓では増やさない（負荷0と見なさない）。利用枠を観測できない時は利用枠を理由に増減しない。
閾値は初期値で、変えた理由と窓の値は容量の`reason`と`window`として毎回の報告に出る。
"""

from __future__ import annotations

import statistics

from agent_toolkit._atk.loop import model as m

WINDOW_SECONDS = 2 * 3600
EVALUATE_SECONDS = 1800
MAX_LANES = 6
CPU_LIMIT = 0.9
USAGE_FLOOR = 0.15
WAIT_LIMIT = 1800
CONFLICT_LIMIT = 2
CALM_WINDOWS = 2


def window(state: m.LoopState, now: float, *, cpu_pressure: float | None, usage_headroom: float | None) -> m.QcdWindow:
    since = now - WINDOW_SECONDS
    closed = [lane for lane in state.closed_lanes if lane.at >= since]
    waits = [lane.integration_wait for lane in closed if lane.integration_wait is not None]
    # 統合枠を待っているレーンの待ちも数える。待ちが伸びている間に容量を増やさないため。  # pyfltr: allow-comment
    waits += [now - lane.accepted_at for lane in state.lanes.values() if lane.accepted and lane.accepted_at is not None]
    leads = [lane.at - lane.created_at for lane in closed if lane.outcome == "adopted" and lane.created_at]
    accepts = [
        line for line in state.recent_decisions if line.kind == "accept" and line.at >= since and line.outcome != "stale"
    ]
    revised = sum(1 for line in accepts if line.outcome == "revise")
    return m.QcdWindow(
        integration_wait_p50=statistics.median(waits) if waits else 0,
        lead_time_p50=statistics.median(leads) if leads else 0,
        rework_rate=revised / len(accepts) if accepts else 0,
        conflicts=sum(1 for at in state.conflicts_at if at >= since),
        cpu_pressure=cpu_pressure,
        usage_headroom=usage_headroom,
        ready_in_queue=len(_unassigned(state)),
        active_lanes=len(state.lanes),
        selecting=state.mode == "running" and not state.selection_paused,
    )


def _unassigned(state: m.LoopState) -> list[m.QueueRow]:
    held = {(lane.repo, wi) for lane in state.lanes.values() for wi in lane.wis}
    return [row for row in (state.queue.ready() if state.queue else ()) if (row.repo, row.file) not in held]


def next_capacity(prev: m.Capacity, observed: m.QcdWindow, now: float) -> m.Capacity:
    pressures = [
        reason
        for hit, reason in (
            (
                observed.cpu_pressure is not None and observed.cpu_pressure > CPU_LIMIT,
                f"CPUの負荷{observed.cpu_pressure or 0:.2f}が{CPU_LIMIT}を超えた",
            ),
            (
                observed.usage_headroom is not None and observed.usage_headroom < USAGE_FLOOR,
                f"利用枠の残り{observed.usage_headroom or 0:.0%}が{USAGE_FLOOR:.0%}未満",
            ),
            (
                observed.integration_wait_p50 > WAIT_LIMIT,
                f"統合待ちの中央値{observed.integration_wait_p50 / 60:.0f}分が{WAIT_LIMIT // 60}分を超えた",
            ),
            (observed.conflicts >= CONFLICT_LIMIT, f"競合の報告が{observed.conflicts}件"),
        )
        if hit
    ]
    common = {"window": observed, "evaluated_at": now}
    if pressures:
        lanes = max(1, prev.lanes - 1)
        verb = f"{prev.lanes}から{lanes}へ減らした" if lanes != prev.lanes else f"{lanes}のまま"
        return prev.model_copy(
            update={
                **common,
                "lanes": lanes,
                "calm": 0,
                "changed_at": now if lanes != prev.lanes else prev.changed_at,
                "reason": f"{verb}（{'、'.join(pressures)}）",
            }
        )
    calm = prev.calm + 1
    ceiling = MAX_LANES if prev.cap is None else min(MAX_LANES, prev.cap)
    # 選定が止まっている間に増やすと、再開した時に観測の裏付けの無い本数を一度に起こす。  # pyfltr: allow-comment
    full = observed.active_lanes >= prev.limit()
    grows = observed.selecting and observed.ready_in_queue > 0 and full and observed.cpu_pressure is not None
    if calm >= CALM_WINDOWS and grows and prev.lanes < ceiling:
        return prev.model_copy(
            update={
                **common,
                "lanes": prev.lanes + 1,
                "calm": 0,
                "changed_at": now,
                "reason": f"{prev.lanes}から{prev.lanes + 1}へ増やした（減らす条件に当たらない窓が{calm}回続き、"
                f"未割当の処理可能{observed.ready_in_queue}件があり、枠{prev.limit()}本が埋まっている）",
            }
        )
    if calm < CALM_WINDOWS:
        why = f"減らす条件に当たらない窓が{calm}回（増やすには{CALM_WINDOWS}回）"
    elif prev.lanes >= ceiling:
        why = f"上限{ceiling}に達している"
    elif not observed.selecting:
        why = "選定が止まっている"
    elif observed.cpu_pressure is None:
        why = "CPUの負荷を観測できない"
    elif not observed.ready_in_queue:
        why = "未割当の処理可能なWIが無い"
    else:
        why = f"枠{prev.limit()}本に空きがある（稼働中{observed.active_lanes}本）"
    return prev.model_copy(update={**common, "calm": calm, "reason": f"{prev.lanes}のまま（{why}）"})
