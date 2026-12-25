from __future__ import annotations

import dataclasses
import datetime
from collections.abc import Iterable

from agent_toolkit._atk import config_resolution, config_stage_models
from agent_toolkit._atk.loop import supervisor_payg
from agent_toolkit._common.stop_reasons import PAYG, SUBSCRIPTION, USAGE_LIMIT, ConnectionStop


@dataclasses.dataclass(frozen=True)
class Admission:
    candidate: tuple[str, str, str]
    payment: str
    reason: str | None = None
    retry_at: datetime.datetime | None = None


class LaunchStops:
    """起動の判定のうち、停止の表と候補列と従量課金の可否だけを当てる代用（実際の判定は`launch_admission.evaluate`）。
    pyfltr: allow-comment(判断の理由)
    """

    stops: list[ConnectionStop]
    codex_refreshes: int = 0

    def refresh_codex(self) -> None:
        self.codex_refreshes += 1

    def connection_stops(self, now: float) -> list[ConnectionStop]:
        self.stops = [stop for stop in self.stops if stop.until > now]
        return list(self.stops)

    def record_connection(self, stop: ConnectionStop) -> None:
        key = (stop.engine, stop.connection, stop.model, stop.effort, stop.waits)
        rest = []
        for kept in self.connection_stops(stop.recorded_at):
            if (kept.engine, kept.connection, kept.model, kept.effort, kept.waits) == key:
                stop = stop._replace(until=max(stop.until, kept.until))
            else:
                rest.append(kept)
        self.stops = [*rest, stop]

    def clear_connections(self, engine: str | None, connections: Iterable[str], now: float) -> None:
        chosen = set(connections)
        self.stops = [
            stop for stop in self.connection_stops(now) if stop.connection not in chosen or engine not in (None, stop.engine)
        ]

    def admissions(self, now: float) -> list[Admission]:
        value, _ = config_resolution.stage_model_candidates("orchestrate")
        stops = self.connection_stops(now)
        found = []
        for raw in value.split(","):
            engine, model, effort = config_stage_models.parse_stage_model(raw)
            candidate = (engine, model, effort or "medium")
            held = [stop for stop in stops if stop.stops(candidate, SUBSCRIPTION)]
            refused = any(stop.stops(candidate, PAYG) for stop in stops)
            metered = not refused and supervisor_payg.available(engine, "orchestrate")
            if not held:
                found.append(Admission(candidate, "exclude"))
            elif metered:
                found.append(Admission(candidate, "only"))
            else:
                last = max(held, key=lambda stop: stop.until)
                until = datetime.datetime.fromtimestamp(last.until, datetime.UTC)
                found.append(Admission(candidate, "exclude", last.describe(), until))
        return found

    def reject(self, engine: str, until: float, connection: str = SUBSCRIPTION, *, waits: bool = False, at: float = 0) -> None:
        self.record_connection(ConnectionStop(engine, connection, USAGE_LIMIT, until, at, waits=waits))

    def rejected(self, connection: str = SUBSCRIPTION) -> dict[str, float]:
        return supervisor_payg.engine_stops(self.stops, connection)

    def waits_until(self) -> float | None:
        return next((stop.until for stop in self.stops if stop.waits), None)

    def release(self) -> float | None:
        return min((stop.until for stop in self.stops), default=None)
