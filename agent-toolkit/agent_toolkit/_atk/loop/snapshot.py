from __future__ import annotations

import datetime
import json
import os
import pathlib
import subprocess
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from agent_toolkit._atk import lane_records, lane_report, status_resources
from agent_toolkit._atk.loop import judgment as loop_judgment
from agent_toolkit._atk.loop import runner
from agent_toolkit._atk.serve import entry_index
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import readiness as wi_readiness
from agent_toolkit._atk.wi import uwi_scan as wi_uwi_scan
from agent_toolkit._common import private_notes as wi_private_notes
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

WINDOW_SHORT = 1800
WINDOW_LONG = 10800
TARGET_NON_MERGE_3H = 60
_HISTORY_LIMIT = 512


def _git_read(notes: pathlib.Path, args: list[str]) -> bytes | None:
    try:
        result = git.run(
            args,
            cwd=notes,
            capture_output=True,
            timeout=5,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            recover_stale_lock=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    return result.stdout if result.returncode == 0 else None


def _history(notes: pathlib.Path, now: float) -> tuple[dict[str, int], dict[str, int]] | None:
    if not (notes / ".git").exists():
        return None
    args = [
        "log",
        f"--since=@{int(now - WINDOW_LONG)}",
        f"--max-count={_HISTORY_LIMIT + 1}",
        "--no-renames",
        "--diff-filter=AM",
        "--format=%x1e%ct%x00%s",
        "--name-status",
        "-z",
        "HEAD",
        "--",
    ]
    raw = _git_read(notes, args)
    if raw is None or len(raw) > 1024 * 1024 or raw.count(b"\x1e") > _HISTORY_LIMIT:
        return None
    added: dict[str, int] = {}
    adopted: dict[str, int] = {}
    for block in raw.split(b"\x1e")[1:]:
        raw_stamp, _, rest = block.partition(b"\0")
        title, _, paths = rest.partition(b"\0")
        fields = paths.strip(b"\n\0").split(b"\0") if paths.strip(b"\n\0") else []
        if not raw_stamp.isdigit() or len(fields) % 2:
            return None
        stamp = int(raw_stamp)
        if stamp > now:
            continue
        for change, raw_path in zip(fields[::2], fields[1::2], strict=True):
            name = pathlib.PurePosixPath(raw_path.decode("utf-8", errors="surrogateescape")).name
            if not DATED_NAME.fullmatch(name):
                continue
            if change == b"A":
                added[name] = min(stamp, added.get(name, stamp))
            if title.startswith(b"chore: process ") and title.endswith(b" (adopted)"):
                adopted[name] = max(stamp, adopted.get(name, stamp))
    return added, adopted


def _rotation_times(state: Mapping[str, Any] | None) -> list[float] | None:
    if state is None:
        return None
    rows = state.get("orchestrators")
    if not isinstance(rows, list):
        return []
    result: list[float] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        if row.get("predecessor"):
            stamp = row.get("started_at")
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                result.append(float(stamp))
    return result


def _count_window(times: Sequence[float] | None, now: float, window: int) -> int | None:
    return None if times is None else sum(now - window < stamp <= now for stamp in times)


def _age_seconds(timestamp: object, now: float) -> int | None:
    if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
        if float(timestamp) <= 0:
            return None
        return max(0, int(now - float(timestamp)))
    if isinstance(timestamp, str) and timestamp:
        try:
            parsed = datetime.datetime.fromisoformat(timestamp)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.UTC)
        return max(0, int(now - parsed.timestamp()))
    return None


def _scan_queue(notes: pathlib.Path, now: float) -> tuple[dict[str, Any] | None, dict[str, bool] | None]:
    if not notes.is_dir():
        return None, None
    try:
        index = entry_index.EntryIndex(notes, cache_path=None)
        entries, warnings = index.scan(wi_constants.WI_STATES)
    except OSError, ValueError:
        return None, None
    non_merge_awi_by_name: dict[str, bool] = {
        row.path.name: row.kind == wi_constants.WI_TYPE_AWI and not bool(row.metadata.get("merge_branch")) for row in entries
    }
    if warnings:
        return None, non_merge_awi_by_name
    now_utc = datetime.datetime.fromtimestamp(now, tz=datetime.UTC)
    try:
        resolver_cache: dict[str, str | None] = {}
        readiness = wi_readiness.calculate_readiness(
            notes,
            None,
            now=now_utc,
            snapshot=wi_readiness.snapshot_from_index(entries, resolver_cache=resolver_cache),
            branch_settings=wi_branches.registry(),
            resolver_cache=resolver_cache,
        )
    except OSError, ValueError:
        return None, non_merge_awi_by_name
    ready_set = set(readiness.ready)
    merge_counts: Counter[str] = Counter()
    ready_count = 0
    hold_count = 0
    unanswered_uwi = 0
    for row in entries:
        if row.state not in wi_constants.WI_ACTIVE_STATES:
            continue
        is_ready = row.path.name in ready_set
        if is_ready:
            ready_count += 1
        if row.kind == wi_constants.WI_TYPE_AWI:
            if row.state == "hold":
                hold_count += 1
            if row.metadata.get("merge_branch"):
                if row.state == "inbox" and is_ready:
                    merge_counts["ready"] += 1
                elif row.state in {"hold", "processing"}:
                    merge_counts[row.state] += 1
        elif (
            row.kind == wi_constants.WI_TYPE_UWI
            and not wi_uwi_scan.is_report(row.text)
            and not wi_uwi_scan.is_uwi_answered(row.text)
        ):
            unanswered_uwi += 1
    return (
        {
            "ready": ready_count,
            "merge": {key: merge_counts[key] for key in ("ready", "hold", "processing")},
            "hold": hold_count,
            "cooldown": len(readiness.cooldown_pending),
            "unanswered_uwi": unanswered_uwi,
        },
        non_merge_awi_by_name,
    )


def _lane_reports_summary(record_path: pathlib.Path, lane_name: str, now: float) -> tuple[str | None, int | None, int]:
    reports_dir = lane_report.reports_directory(record_path)
    if not reports_dir.is_dir():
        return None, None, 0
    prefix = f"{lane_name}-"
    matched: list[tuple[float, str]] = []
    integration_ready_count = 0
    for item in reports_dir.iterdir():
        if not item.is_file() or not item.name.startswith(prefix) or item.suffix != ".json":
            continue
        stem = item.stem
        parts = stem.removeprefix(prefix).rsplit("-", 1)
        if len(parts) != 2:
            continue
        stamp_part, phase = parts
        if not stamp_part.isdigit():
            continue
        stamp = int(stamp_part) / 1_000_000_000
        matched.append((stamp, phase))
        if phase == "integration_ready":
            integration_ready_count += 1
    if not matched:
        return None, None, 0
    latest_stamp, latest_phase = max(matched, key=lambda pair: pair[0])
    return latest_phase, max(0, int(now - latest_stamp)), integration_ready_count


def _collect_lanes(supervisor_id: object, now: float) -> list[dict[str, Any]] | None:
    if not isinstance(supervisor_id, str) or not supervisor_id:
        return []
    try:
        registrations = lane_records.list_resources(supervisor_id)
    except OSError, ValueError, AttributeError:
        return None
    if registrations.get("errors"):
        return None
    lanes: list[dict[str, Any]] = []
    for row in registrations.get("records", ()):
        record = row.get("record")
        record_path_raw = row.get("record_path")
        if not isinstance(record, dict) or not isinstance(record_path_raw, (str, pathlib.Path)):
            continue
        if record.get("ready") is not True or lane_records.recovered(record):
            continue
        integration = record.get("integration")
        if isinstance(integration, dict) and integration.get("phase") == "finalized":
            continue
        lane_name = str(record.get("lane") or "")
        repo_raw = str(record.get("repo") or "")
        repo_name = pathlib.Path(repo_raw).name if repo_raw else ""
        selection = record.get("selection")
        lane_wis = selection.get("lane_wis") if isinstance(selection, dict) else None
        wi_count = len(lane_wis) if isinstance(lane_wis, list) else None
        latest_phase, latest_age, ready_count = _lane_reports_summary(pathlib.Path(record_path_raw), lane_name, now)
        lanes.append(
            {
                "lane": lane_name,
                "repo": repo_name,
                "base_branch": record.get("base_branch"),
                "wi_count": wi_count,
                "age_seconds": _age_seconds(record.get("lane_started_at"), now),
                "latest_report_phase": latest_phase,
                "latest_report_age_seconds": latest_age,
                "integration_ready": latest_phase == "integration_ready",
                "integration_ready_count": ready_count,
            }
        )
    lanes.sort(key=lambda item: (item["age_seconds"] is None, -(item["age_seconds"] or 0), item["lane"]))
    return lanes


def _pending_item_timestamp(item: Mapping[str, Any]) -> float | None:
    raw_at = item.get("at")
    if isinstance(raw_at, (int, float)) and not isinstance(raw_at, bool) and float(raw_at) > 0:
        return float(raw_at)
    item_id = item.get("id")
    if isinstance(item_id, str) and item_id.startswith("msg-"):
        stamp_part = item_id.removeprefix("msg-").partition("-")[0]
        if stamp_part.isdigit():
            return int(stamp_part) / 1_000_000_000
    body = item.get("body")
    if isinstance(body, str) and body:
        try:
            return pathlib.Path(body).stat().st_mtime
        except OSError:
            return None
    return None


def _supervisor_summary(directory: pathlib.Path, state: Mapping[str, Any] | None, now: float) -> dict[str, Any]:
    pending = (state or {}).get("pending")
    pending_count = len(pending) if isinstance(pending, list) else 0
    pending_times = [
        stamp
        for item in (pending if isinstance(pending, list) else ())
        if isinstance(item, Mapping) and (stamp := _pending_item_timestamp(item)) is not None
    ]
    oldest_pending = max(0, int(now - min(pending_times))) if pending_times else None
    raw_wake = (state or {}).get("last_wake_at")
    last_wake = (
        float(raw_wake) if isinstance(raw_wake, (int, float)) and not isinstance(raw_wake, bool) and raw_wake > 0 else None
    )
    return {
        "running": runner.is_running(directory),
        "orchestrator": (state or {}).get("orchestrator"),
        "generation": (state or {}).get("generation"),
        "supervisor_id": (state or {}).get("supervisor_id"),
        "last_wake_at": last_wake,
        "last_wake_age_seconds": _age_seconds(last_wake, now),
        "pending_count": pending_count,
        "oldest_pending_age_seconds": oldest_pending,
    }


def collect(
    directory: pathlib.Path | None = None,
    private_notes: pathlib.Path | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    resolved_now = time.time() if now is None else float(now)
    resolved_dir = runner.root() if directory is None else directory
    resolved_notes = wi_private_notes.default_private_notes(pathlib.Path.home()) if private_notes is None else private_notes
    state = loop_judgment.read_object(resolved_dir / "state.json")
    supervisor = _supervisor_summary(resolved_dir, state, resolved_now)
    queue, non_merge_awi_by_name = _scan_queue(resolved_notes, resolved_now)
    history = _history(resolved_notes, resolved_now)
    rotations = _rotation_times(state)
    added_times: list[float] | None = None
    adopted_all_times: list[float] | None = None
    adopted_non_merge_times: list[float] | None = None
    if history is not None:
        added_map, adopted_map = history
        added_times = [float(stamp) for stamp in added_map.values()]
        adopted_all_times = [float(stamp) for stamp in adopted_map.values()]
        if non_merge_awi_by_name is not None:
            adopted_non_merge_times = [
                float(stamp) for name, stamp in adopted_map.items() if non_merge_awi_by_name.get(name, False)
            ]

    windows = {
        label: {
            "adopted_total": _count_window(adopted_all_times, resolved_now, duration),
            "adopted_non_merge": _count_window(adopted_non_merge_times, resolved_now, duration),
            "added": _count_window(added_times, resolved_now, duration),
            "rotations": _count_window(rotations, resolved_now, duration),
        }
        for label, duration in (("30m", WINDOW_SHORT), ("3h", WINDOW_LONG))
    }

    pressure = status_resources.queue_pressure(resolved_now)
    load = status_resources.load_pressure()
    return {
        "at": resolved_now,
        "target_non_merge_3h": TARGET_NON_MERGE_3H,
        "supervisor": supervisor,
        "windows": windows,
        "queue": queue,
        "lanes": _collect_lanes(supervisor["supervisor_id"], resolved_now),
        "resources": {
            "verification_queue": (
                None
                if pressure is None
                else {"capacity": pressure[0], "waiting": pressure[1], "oldest_wait_seconds": int(pressure[2])}
            ),
            "cpu_load": None if load is None else {"load1": load[0], "cpus": load[1]},
        },
    }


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


def format_text(data: Mapping[str, Any]) -> str:
    sup = data["supervisor"]
    win30 = data["windows"]["30m"]
    win3h = data["windows"]["3h"]
    target = data["target_non_merge_3h"]
    status_label = "稼働中" if sup["running"] else "停止"
    gen = sup["generation"] if sup["generation"] is not None else "?"
    wake_age = _fmt_age(sup["last_wake_age_seconds"])
    pending_text = f"{sup['pending_count']}件"
    if sup["pending_count"] and sup["oldest_pending_age_seconds"] is not None:
        pending_text += f"（最古 {_fmt_age(sup['oldest_pending_age_seconds'])}）"

    w3_nm = _fmt_count(win3h["adopted_non_merge"], "件")
    w3_all = _fmt_count(win3h["adopted_total"], "件")
    w3_add = _fmt_count(win3h["added"], "件")
    w3_rot = _fmt_count(win3h["rotations"], "回")
    w30_nm = _fmt_count(win30["adopted_non_merge"], "件")
    w30_all = _fmt_count(win30["adopted_total"], "件")
    w30_add = _fmt_count(win30["added"], "件")
    w30_rot = _fmt_count(win30["rotations"], "回")

    lines = [
        f"スーパーバイザー: {status_label}（第{gen}世代、最終起こし {wake_age}、未達積残 {pending_text}）",
        f"処理量(3時間): 非マージ採用 {w3_nm} / 目標{target}件（全採用 {w3_all}、新規 {w3_add}、交代 {w3_rot}）",
        f"処理量(30分): 非マージ採用 {w30_nm}（全採用 {w30_all}、新規 {w30_add}、交代 {w30_rot}）",
    ]
    queue = data["queue"]
    if queue is None:
        lines.append("キュー: 取得不能")
    else:
        merge = queue["merge"]
        merge_text = f"ready {merge['ready']}・hold {merge['hold']}・processing {merge['processing']}"
        lines.append(
            f"キュー: ready {queue['ready']}件 / マージ用({merge_text})"
            f" / hold {queue['hold']}件 / cooldown {queue['cooldown']}件 / 未回答UWI {queue['unanswered_uwi']}件"
        )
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

    lanes = data["lanes"]
    if lanes is None:
        lines.append("レーン: 取得不能")
    elif not lanes:
        lines.append("レーン: 0本")
    else:
        lines.append(f"レーン({len(lanes)}本):")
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
    return "\n".join(lines)


def dumps_json(data: Mapping[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)
