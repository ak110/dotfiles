"""process-loopのsnapshotの本文の整形。  pyfltr: allow-comment"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agent_toolkit._atk.loop import (
    drain,
    lane_timeline,
    neglect,
)
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._common import display_time

if TYPE_CHECKING:
    from agent_toolkit._atk.loop.snapshot import Snapshot


def _fmt_duration(seconds: int | None) -> str:
    if seconds is None:
        return "不明"
    if seconds < 60:
        return f"{seconds}秒"
    minutes, rem = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}分{rem}秒" if rem else f"{minutes}分"
    hours, rem_min = divmod(minutes, 60)
    return f"{hours}時間{rem_min}分" if rem_min else f"{hours}時間"


def _fmt_age(seconds: int | None) -> str:
    return "不明" if seconds is None else f"{_fmt_duration(seconds)}前"


def _fmt_count(value: int | None, unit: str) -> str:
    return "不明" if value is None else f"{value}{unit}"


UNRECORDED = "未記録"
_PHASE_LABELS = {"started": "起動"}


def _fmt_clock(stamp: float | None) -> str:
    return display_time.format_display_time(stamp, unknown=UNRECORDED)


def _fmt_or_unrecorded(seconds: int | None) -> str:
    return UNRECORDED if seconds is None else _fmt_duration(seconds)


def _timeline_lines(timeline: lane_timeline.Timeline) -> list[str]:
    steps = []
    for index, stage in enumerate(timeline["stages"]):
        label = _PHASE_LABELS.get(stage["phase"], stage["phase"])
        if kind := stage.get("blocker_kind"):
            label = f"{label} ({kind})"
        text = f"{label} {_fmt_clock(stage['at'])}"
        if index:
            text += f"(+{_fmt_or_unrecorded(stage['since_previous_seconds'])})"
        steps.append(text)
    if len(steps) == 1:
        steps.append(f"報告 {UNRECORDED}")
    wait = timeline["ready_to_integrated_seconds"]
    if wait is None:
        wait_text = f"統合準備から統合まで {UNRECORDED}（統合準備の報告なし）"
    elif timeline["ready_to_integrated_running"]:
        wait_text = f"統合準備から現在まで {_fmt_duration(wait)}（未統合）"
    else:
        wait_text = f"統合準備から統合まで {_fmt_duration(wait)}"
    runs = timeline["verification_runs"]
    failures = timeline["verification_failures"]
    if runs is None or failures is None:
        verify_text = f"統合時検証 {UNRECORDED}"
    else:
        failure_times = "・".join(_fmt_clock(stamp) for stamp in failures)
        verify_text = f"統合時検証 {runs}回・失敗 {len(failures)}回" + (f"（{failure_times}）" if failures else "")
    reviews = timeline["review_count"]
    review_text = f"実行レビュー {UNRECORDED}" if reviews is None else f"実行レビュー {reviews}回"
    ready = timeline["integration_ready_count"]
    ready_text = f"統合準備 {UNRECORDED}" if ready is None else f"統合準備 {ready}回"
    counts = f"{ready_text} / {verify_text} / {review_text}"
    return [f"  段階: {' → '.join(steps)}", f"  {wait_text} / {counts}"]


def _throughput_lines(data: Snapshot) -> list[str]:
    win30 = data["windows"]["30m"]
    win3h = data["windows"]["3h"]
    kinds = process_loop_status.kinds_text(win3h["adopted_kinds"])
    w3_adopted = _fmt_count(win3h["adopted_regular"], "件")
    w3_all = _fmt_count(win3h["adopted_total"], "件")
    w3_add = _fmt_count(win3h["added"], "件")
    w3_rot = _fmt_count(win3h["rotations"], "回")
    w30_adopted = _fmt_count(win30["adopted_regular"], "件")
    w30_all = _fmt_count(win30["adopted_total"], "件")
    w30_add = _fmt_count(win30["added"], "件")
    w30_rot = _fmt_count(win30["rotations"], "回")
    return [
        f"処理量(3時間): 採用 {w3_adopted}（{kinds}、束ねた代表と公開後の確認を含めて {w3_all}、新規 {w3_add}、交代 {w3_rot}）",
        f"処理量(30分): 採用 {w30_adopted}（束ねた代表と公開後の確認を含めて {w30_all}、新規 {w30_add}、交代 {w30_rot}）",
        *([] if data["supervisor"].get("drain") else [neglect.line(neglect.from_json(data["neglect"]))]),
    ]


def _capacity_lines(data: Snapshot) -> list[str]:
    lines = []
    queue = data["queue"]
    if queue is None:
        lines.append("キュー: 取得不能")
    else:
        merge = queue["merge"]
        merge_text = f"ready {merge['ready']}・hold {merge['hold']}・processing {merge['processing']}"
        lines.append(
            f"キュー: マージ用({merge_text})"
            f" / hold {queue['hold']}件 / cooldown {queue['cooldown']}件 / 未回答UWI {queue['unanswered_uwi']}件"
        )
        lines += [f"- {row['line']}" for row in queue["repositories"] or []]
        if elsewhere := queue.get("merge_elsewhere", {}).get("count"):
            oldest = queue["merge_elsewhere"]["oldest"]
            lines.append(f"公開担当の取り込み待ち: マージ用 {elsewhere}件（最古 {oldest}）。公開担当の場所が取り込む")
    res = data["resources"]
    vq = res["verification_queue"]
    cpu = res["cpu_load"]
    vq_text = (
        f"枠{vq['capacity']}・待機{vq['waiting']}件（最古 {_fmt_duration(vq['oldest_wait_seconds'])}）"
        if vq is not None
        else "不明"
    )
    cpu_text = f"load1 {cpu['load1']:.2f} / {cpu['cpus']}コア" if cpu is not None else "不明"
    lines.append(f"資源: 検証 {vq_text} / CPU {cpu_text}")
    return lines


def summary_lines(data: Snapshot) -> list[str]:
    """処理量・キュー・資源の行。レーンの工程ごとの所要は含めない。  pyfltr: allow-comment"""
    waiting = data["supervisor"].get("drain")
    return [*([drain.line(waiting)] if waiting else []), *_throughput_lines(data), *_capacity_lines(data)]


def format_text(data: Snapshot) -> str:
    sup = data["supervisor"]
    host = sup.get("host") or "?"
    status_label = f"このホスト（{host}）で{'稼働中' if sup['running'] else '停止'}"
    gen = sup["generation"] if sup["generation"] is not None else "?"
    wake_age = _fmt_age(sup["last_wake_age_seconds"])
    pending_text = f"{sup['pending_count']}件"
    if sup["pending_count"] and sup["oldest_pending_age_seconds"] is not None:
        pending_text += f"（最古 {_fmt_age(sup['oldest_pending_age_seconds'])}）"
    if held := sup.get("held_wakes"):
        pending_text += f"、受理・未配送の確証待ち {len(held)}配送"
    if sup.get("overdue_periodic") is None:
        pending_text += "、定期の期限超過 未確認（状態か実施の記録を読めない）"
    elif overdue := sup["overdue_periodic"]:
        oldest = max(item["overdue_seconds"] for item in overdue)
        delivered = sum(1 for item in overdue if item["delivered_unperformed"])
        pending_text += f"、定期の期限超過 {len(overdue)}件（最古 {_fmt_age(oldest)}、うち配送済み未実施 {delivered}件）"

    waiting = sup.get("drain")
    lines = [
        f"スーパーバイザー: {status_label}（第{gen}世代、最終起こし {wake_age}、未達積残 {pending_text}）",
        *([drain.line(waiting)] if waiting else []),
        *_throughput_lines(data),
    ]
    for row in sup.get("held_wakes", []):
        lines.append(
            f"配送保留: 宛先 {row['session']} / 配送ID {row['delivery_id']} / 項目 "
            f"{', '.join(map(str, row['items'])) or '項目なし'}"
        )
    releases = data.get("next_release")
    if releases is None:
        lines.append("次のリリース: 取得できない")
    elif not releases:
        lines.append("次のリリース: 対象リポジトリなし")
    else:
        for repo, items in releases.items():
            lines.append(f"次のリリース（{repo}）: {len(items)}件")
            lines.extend(f"  {item['filename']} {item['title']}" for item in items)
    lines += _capacity_lines(data)

    lanes = data["lanes"]
    if lanes is None:
        lines.append("レーンごとの工程: 取得不能")
    elif not lanes:
        lines.append("レーンごとの工程: このスーパーバイザーのレーンなし")
    else:
        # レーン数は対象ごとの「レーン 使用中N/上限M」に出し、ここでは本数を数えない。  # pyfltr: allow-comment
        lines.append("レーンごとの工程:")
        for lane in lanes:
            wi_text = f"{lane['wi_count']}件" if lane["wi_count"] is not None else "?件"
            report_text = (
                f"{lane['latest_report_phase']}({_fmt_age(lane['latest_report_age_seconds'])})"
                if lane["latest_report_phase"]
                else "報告なし"
            )
            waiting_tag = "・統合待ち" if lane["integration_ready"] else ""
            retry_text = f"、統合準備{lane['integration_ready_count']}回" if lane["integration_ready_count"] else ""
            age_text = _fmt_duration(lane["age_seconds"])
            head = f"- {lane['lane']} [{lane['repo']}:{lane['base_branch']}]"
            lines.append(f"{head} WI {wi_text} / 経過 {age_text} / {report_text}{waiting_tag}{retry_text}")
            lines.extend(_timeline_lines(lane["timeline"]))
    recent = data["recent_integrated_lanes"]
    if recent is None:
        lines.append("直近3時間に統合したレーン: 取得不能")
    elif not recent:
        lines.append("直近3時間に統合したレーン: 0本")
    else:
        lines.append(f"直近3時間に統合したレーン({len(recent)}本):")
        for lane in recent:
            wi_text = f"{lane['wi_count']}件" if lane["wi_count"] is not None else "?件"
            timeline = lane["timeline"]
            started, finished = timeline["stages"][0]["at"], timeline["integrated_at"]
            total = None if started is None or finished is None else max(0, int(finished - started))
            place = "登録回収済み" if lane.get("registration") == "retired" else f"{lane['repo']}:{lane['base_branch']}"
            head = f"- {lane['lane']} [{place}]"
            lines.append(f"{head} WI {wi_text} / 統合 {_fmt_clock(finished)} / 起動から統合まで {_fmt_or_unrecorded(total)}")
            lines.extend(_timeline_lines(lane["timeline"]))
    return "\n".join(lines)
