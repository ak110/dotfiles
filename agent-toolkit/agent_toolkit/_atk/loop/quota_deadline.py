from __future__ import annotations

import dataclasses
import pathlib
import time

from agent_toolkit._atk import config_resolution, lane_records, lane_stage
from agent_toolkit._atk.loop import surplus
from agent_toolkit._atk.loop.supervisor_records import Expiring
from agent_toolkit._atk.wi import assignments
from agent_toolkit._common import agents_db, codex_reserve, display_time, usage_forecast, usage_observation, usage_settings
from agent_toolkit._common.claude_connection import API_KINDS

WITHIN_SECONDS = 3 * 3600.0
"""提出は検証とCIを含めて45分ほどかかり、直しと再レビューも要る。
キューの再判定は30分ごとなので、これより短いと、知らせが届いた時には提出が間に合わない。 pyfltr: allow-comment(判断の理由)
"""
_STEP_SECONDS = 600.0
_ENGINES = ("claude", "codex")


@dataclasses.dataclass(frozen=True)
class Deadline:
    engine: str
    at: float
    resets_at: float
    exhausted: bool

    @property
    def text(self) -> str:
        when = "尽きている" if self.exhausted else f"{display_time.format_display_time(self.at)}ごろに尽きる見込み"
        return f"{surplus.NAMES[self.engine]}の週の枠が{when}（{display_time.format_display_time(self.resets_at)}に解除の予定）"


def find(now: float | None = None) -> dict[str, Deadline]:
    """5時間枠は、数時間で戻って担当が自分で再開するため含めない。 pyfltr: allow-comment(判断の理由)"""
    current = time.time() if now is None else now
    windows, history = surplus.observed_windows(current, _ENGINES)
    found: dict[str, Deadline] = {}
    for window in windows:
        engine, resets_at = window["engine"], window["resets_at"]
        if engine not in _ENGINES or not surplus.is_weekly(window) or resets_at is None:
            continue
        at = _exhausted_at(window, history, current)
        if at is not None and (engine not in found or at < found[engine].at):
            found[engine] = Deadline(engine, at, resets_at, at <= current)
    return found


def _exhausted_at(
    window: usage_observation.DisplayWindow, history: list[usage_observation.StoredWindow], now: float
) -> float | None:
    used, resets_at, observed_at = window["used_percent"], window["resets_at"], window["usage_observed_at"]
    if resets_at is None or resets_at <= now or (window["engine"] == "codex" and _resets_by_itself()):
        return None
    if window["rejected"] or (used is not None and used >= 100):
        return now
    if used is None or now - observed_at > surplus.STALE_SECONDS:
        return None
    rate = surplus.recent_rate(window, history, now)
    if rate is None:
        start = usage_forecast.window_start(window)
        if start is None or observed_at - start < (resets_at - start) * 0.01:
            return None
        rate = used / (observed_at - start)
    at = now
    while at <= min(now + WITHIN_SECONDS, resets_at):
        if used + rate * (at - observed_at) >= _stops_at(window, at):
            return at
        at += _STEP_SECONDS
    return None


def _resets_by_itself() -> bool:
    if not config_resolution.codex_auto_reset_enabled():
        return False
    count = usage_settings.read_metadata("codex").get("reset_available_count")
    return isinstance(count, (int, float)) and count > 0


def _stops_at(window: usage_observation.DisplayWindow, at: float) -> float:
    """Codexは、ユーザーのチャット用に残す分に達すると、起動も追送も断る。 pyfltr: allow-comment(外部制約)"""
    margin = config_resolution.codex_reserve_margin() if window["engine"] == "codex" else None
    if margin is None:
        return 100.0
    return codex_reserve.effective_threshold(codex_reserve.threshold(window["contract"], margin), window, now=at)


def lane_worker(record: dict, wis: list[str]) -> tuple[str | None, str | None, bool]:
    """レーンの担当の、ID・サブスクリプションで動く製品・動作中か。 pyfltr: allow-comment(判断の理由)"""
    for agent_id in lane_records.delegate_agents(wis):
        if (row := agents_db.read(agent_id)) is not None:
            engine = None if row.get("connection") in API_KINDS else row.get("engine")
            return agent_id, engine, row.get("status") == "running"
    return None, record.get("subscription_only"), False


def unsubmitted(supervisor_id: str, now: float | None = None) -> list[Expiring]:
    current = time.time() if now is None else now
    deadlines = {engine: item for engine, item in find(current).items() if not item.exhausted}
    if not deadlines:
        return []
    found: list[Expiring] = []
    for entry in lane_records.list_resources()["records"]:
        record, path = entry["record"], pathlib.Path(entry["record_path"])
        if record.get("ready") is not True or lane_records.recovered(record):
            continue
        owner, wis = lane_records.lane_wi_ownership(record, frozenset({supervisor_id}))
        if owner != "owned" or supervisor_id not in record.get(lane_records.ASSIGNED_BY, ()):
            continue
        if assignments.submitting_since(path) is not None or lane_stage.stage(record) not in (
            lane_stage.Stage.WORKING,
            lane_stage.Stage.RETURNED,
        ):
            continue
        agent, engine, running = lane_worker(record, wis)
        if agent is None or not running or engine is None or (deadline := deadlines.get(engine)) is None:
            continue
        found.append(
            {
                "lane": f"{path}:{record.get('created_at') or record.get('lane_started_at') or ''}",
                "title": lane_records.display_lane(dict(record)),
                "agent": agent,
                "engine": engine,
                "resets_at": deadline.resets_at,
                "text": deadline.text,
            }
        )
    return found
