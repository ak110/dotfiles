from __future__ import annotations

import dataclasses
import pathlib
import time
from collections.abc import Iterable

from agent_toolkit._atk import config_resolution, lane_records, lane_stage
from agent_toolkit._atk.loop import surplus
from agent_toolkit._atk.loop.supervisor_records import Expiring
from agent_toolkit._atk.wi import assignments
from agent_toolkit._common import (
    agents_db,
    antigravity_cli,
    codex_reserve,
    display_time,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common.claude_connection import API_KINDS

WITHIN_SECONDS = 3 * 3600.0
"""提出は検証とCIを含めて45分ほどかかり、直しと再レビューも要る。
キューの再判定は30分ごとなので、これより短いと、知らせが届いた時には提出が間に合わない。 pyfltr: allow-comment(判断の理由)
"""
_STEP_SECONDS = 600.0


@dataclasses.dataclass(frozen=True)
class Deadline:
    window: usage_observation.DisplayWindow
    at: float
    resets_at: float
    exhausted: bool

    @property
    def text(self) -> str:
        engine = self.window["engine"]
        name = surplus.NAMES[engine]
        if engine == "agy":
            name += f"（{antigravity_cli.quota_family(self.window['window_id'])}系統）"
        when = "尽きている" if self.exhausted else f"{display_time.format_display_time(self.at)}ごろに尽きる見込み"
        return f"{name}の週の枠が{when}（{display_time.format_display_time(self.resets_at)}に解除の予定）"


@dataclasses.dataclass(frozen=True)
class Worker:
    """`engine`は、サブスクリプションで動く時だけ入る。 pyfltr: allow-comment(判断の理由)"""

    agent: str | None
    engine: str | None
    model: str | None
    running: bool

    def deadline(self, deadlines: Iterable[Deadline]) -> Deadline | None:
        """agyの枠はモデルの組ごとに分かれ、片方が尽きてももう片方は使える。 pyfltr: allow-comment(外部制約)"""
        own = [
            item
            for item in deadlines
            if item.window["engine"] == self.engine
            and (self.engine != "agy" or antigravity_cli.in_group(self.model, item.window))
        ]
        return min(own, key=lambda item: item.at, default=None)


def find(now: float | None = None) -> list[Deadline]:
    """5時間枠は、数時間で戻って担当が自分で再開するため含めない。 pyfltr: allow-comment(判断の理由)"""
    current = time.time() if now is None else now
    windows, history = surplus.observed_windows(current, tuple(surplus.NAMES))
    found = []
    for window in windows:
        engine, resets_at = window["engine"], window["resets_at"]
        if engine not in surplus.NAMES or not surplus.is_weekly(window) or resets_at is None:
            continue
        if (at := _exhausted_at(window, history, current)) is not None:
            found.append(Deadline(window, at, resets_at, at <= current))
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


def lane_worker(record: dict, wis: list[str]) -> Worker:
    for agent_id in lane_records.delegate_agents(wis):
        if (row := agents_db.read(agent_id)) is not None:
            engine = None if row.get("connection") in API_KINDS else row.get("engine")
            return Worker(agent_id, engine, row.get("model"), row.get("status") == "running")
    return Worker(None, record.get("subscription_only"), None, False)


def unsubmitted(supervisor_id: str, now: float | None = None) -> list[Expiring]:
    current = time.time() if now is None else now
    deadlines = [item for item in find(current) if not item.exhausted]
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
        worker = lane_worker(record, wis)
        if worker.agent is None or not worker.running or (deadline := worker.deadline(deadlines)) is None:
            continue
        found.append(
            {
                "lane": f"{path}:{record.get('created_at') or record.get('lane_started_at') or ''}",
                "title": lane_records.display_lane(dict(record)),
                "agent": worker.agent,
                "engine": deadline.window["engine"],
                "resets_at": deadline.resets_at,
                "text": deadline.text,
            }
        )
    return found
