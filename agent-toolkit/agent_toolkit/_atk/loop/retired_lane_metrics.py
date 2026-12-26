from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import math
import os
import pathlib
import re
from typing import Any, NamedTuple, get_args

import yaml

from agent_toolkit._atk import lane_records, lane_result
from agent_toolkit._atk.loop import lane_review_rounds, lane_timeline
from agent_toolkit._common import atomic_file, state_paths

RETENTION_SECONDS = 24 * 3600
_HEX = r"[0-9a-f]"
_KEY = re.compile(rf"{_HEX}{{64}}\.json")
_GENERATION = re.compile(rf"{_HEX}{{64}}")
_OID = re.compile(rf"{_HEX}{{40}}(?:{_HEX}{{24}})?")
DELIVERED_PHASES = frozenset(get_args(lane_result.LaneResult.model_fields["phase"].annotation))


@dataclasses.dataclass(frozen=True)
class Metrics:
    captured_at: float
    started_at: float | None
    wi_count: int | None
    verification_runs: int | None
    verification_failures: list[float] | None
    review_count: int | None


@dataclasses.dataclass(frozen=True)
class Capture:
    generation: str
    report_key: str
    report_at: float
    metrics: Metrics


def _directory() -> pathlib.Path:
    return state_paths.state_dir() / "retired-lane-metrics"


def _key(path: pathlib.Path) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest() + ".json"


def _retry(record: pathlib.Path) -> pathlib.Path:
    return _directory() / f"retry-{_key(record)}"


def _staged(key: str) -> pathlib.Path:
    return _directory() / f"pending-{key}"


def _receipt(key: str) -> pathlib.Path:
    return _directory() / f"receipt-{key}"


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 and math.isfinite(value)


def _count(value: object) -> bool:
    return value is None or (type(value) is int and value >= 0)


def _parse(value: Any) -> Metrics | None:
    if not isinstance(value, dict) or value.keys() != set(Metrics.__dataclass_fields__):
        return None
    if not _number(value["captured_at"]) or (value["started_at"] is not None and not _number(value["started_at"])):
        return None
    if not all(_count(value[key]) for key in ("wi_count", "verification_runs", "review_count")):
        return None
    failed = value["verification_failures"]
    if failed is not None and (not isinstance(failed, list) or not all(_number(stamp) for stamp in failed)):
        return None
    runs = value["verification_runs"]
    if (failed is None) != (runs is None) or (failed is not None and len(failed) > runs):
        return None
    return Metrics(**value)


def _read(path: pathlib.Path) -> Capture | None:
    try:
        if path.parent.is_symlink() or not path.is_file() or path.is_symlink():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.keys() != set(Capture.__dataclass_fields__):
            return None
        generation, key, at = value["generation"], value["report_key"], value["report_at"]
        if not isinstance(generation, str) or not _GENERATION.fullmatch(generation):
            return None
        if not isinstance(key, str) or not _KEY.fullmatch(key) or not _number(at):
            return None
        metrics = _parse(value["metrics"])
        if metrics is None or at > metrics.captured_at or (metrics.started_at is not None and metrics.started_at > at):
            return None
        return Capture(generation, key, at, metrics)
    except OSError, ValueError, OverflowError:
        return None


def _latest_report(entries: list[tuple[float, str, pathlib.Path]]) -> tuple[float, pathlib.Path] | None:
    delivered = [(stamp, report) for stamp, phase, report in entries if phase in DELIVERED_PHASES]
    if not delivered:
        return None
    newest = max(stamp for stamp, _ in delivered)
    reports = {report for stamp, report in delivered if stamp == newest}
    return (newest, reports.pop()) if len(reports) == 1 else None


def _fresh(capture: Capture, now: float) -> bool:
    return now - RETENTION_SECONDS < capture.metrics.captured_at <= now


def read(entries: list[tuple[float, str, pathlib.Path]], now: float) -> tuple[Metrics, pathlib.Path] | None:
    if (latest := _latest_report(entries)) is None or (stored := _saved(*latest, now)) is None:
        return None
    return stored.metrics, latest[1]


def read_handoff(
    entries: list[tuple[float, str, pathlib.Path]], now: float, branch: str
) -> tuple[Metrics, pathlib.Path] | None:
    """作り直したレーンが次を渡した後に、前のレーンの変更が入ることもあるため、時刻ではなくブランチで選ぶ。
    pyfltr: allow-comment(判断の理由)
    """
    for stamp, phase, report in reversed(entries):
        if (
            phase == "submitted"
            and (stored := _saved(stamp, report, now)) is not None
            and stored.generation == _handoff_generation(branch, stored.metrics.started_at)
        ):
            return stored.metrics, report
    return None


def _saved(delivered: float, report: pathlib.Path, now: float) -> Capture | None:
    key = _key(report)
    stored = _archived(key) or _retired_capture(key) or _archived(key)
    if stored is None or stored.report_key != key or stored.report_at != delivered or not _fresh(stored, now):
        return None
    return stored


def _handoff_generation(branch: str, started: float | None) -> str:
    return hashlib.sha256(json.dumps([branch, started]).encode()).hexdigest()


def _stamp(value: object) -> float | None:
    with contextlib.suppress(OSError, ValueError, OverflowError):
        stamp = lane_timeline.stamp_of(value)
        if stamp is not None and _number(stamp):
            return stamp
    return None


class _Delivery(NamedTuple):
    generation: str
    phase: str
    head: str
    target: str
    completed: float | None
    started: float | None


def _deliveries(record: dict[str, Any]) -> list[_Delivery]:
    return [delivery for delivery in (_integration(record), _handoff(record)) if delivery is not None]


def _handoff(record: dict[str, Any]) -> _Delivery | None:
    handoff = record.get("handoff")
    if not isinstance(handoff, dict):
        return None
    head, branch, started = handoff.get("head"), handoff.get("merge_branch"), _stamp(record.get("lane_started_at"))
    if not isinstance(head, str) or not _OID.fullmatch(head) or not isinstance(branch, str):
        return None
    return _Delivery(_handoff_generation(branch, started), "submitted", head, branch, None, started)


def _integration(record: dict[str, Any]) -> _Delivery | None:
    state = record.get("integration")
    if not isinstance(state, dict) or state.get("phase") != "finalized":
        return None
    heads, values = (state.get("new_head"), state.get("integrated_head")), state.get("finalization_values")
    if not all(isinstance(head, str) and _OID.fullmatch(head) for head in heads) or not isinstance(values, dict):
        return None
    completed = _stamp(values.get("completed_at"))
    started = _stamp(record.get("lane_started_at"))
    if completed is None or (started is not None and started > completed):
        return None
    generation = hashlib.sha256(json.dumps([*heads, completed, started]).encode()).hexdigest()
    return _Delivery(generation, "integrated", *heads, completed, started)


def _matches_report(path: pathlib.Path, lane: str, delivery: _Delivery) -> bool:
    with contextlib.suppress(OSError, ValueError):
        report = lane_result.read_report(path)
        return (
            report.lane_id == lane
            and report.phase == delivery.phase
            and report.head == delivery.head
            and (report.integrated_head if report.phase == "integrated" else report.branch) == delivery.target
        )
    return False


def _prepare_record(
    path: pathlib.Path, record: dict[str, Any], now: float
) -> tuple[Capture | None, tuple[str, float, pathlib.Path, float | None, list[tuple[float, str, pathlib.Path]]] | None]:
    if not (deliveries := _deliveries(record)):
        return None, None
    lane = record["lane"]
    entries = [entry for entry in lane_timeline.report_entries(path, lane) if entry[0] <= now]
    latest = _latest_report(entries)
    prior = _read(_retry(path))
    if prior is not None and any(prior.generation == item.generation for item in deliveries) and _fresh(prior, now):
        if latest is None and not any(phase in DELIVERED_PHASES for _, phase, _ in entries):
            return prior, None
        if latest is not None and (
            latest[0] < prior.report_at or (latest[0] == prior.report_at and _key(latest[1]) == prior.report_key)
        ):
            return prior, None
    if latest is None:
        return None, None
    at, report = latest
    delivery = next((item for item in deliveries if _matches_report(report, lane, item)), None)
    if delivery is None or at <= now - RETENTION_SECONDS:
        return None, None
    completed, started = delivery.completed, delivery.started
    previous = record.get("previous_integration")
    if isinstance(previous, dict) and (previous.get("new_head"), previous.get("integrated_head")) == (
        delivery.head,
        delivery.target,
    ):
        return None, None
    # 渡した時刻は登録に残らないため、作り直す前の登録の報告は起動時刻で除く。 pyfltr: allow-comment(判断の理由)
    earliest = completed if completed is not None else started
    if earliest is not None and at < earliest:
        return None, None
    if (
        completed is not None
        and at < math.floor(completed) + 1
        and any(
            phase == delivery.phase and other != report and _matches_report(other, lane, delivery)
            for _, phase, other in entries
        )
    ):
        return None, None
    current = [entry for entry in entries if started is None or entry[0] >= started]
    return None, (delivery.generation, at, report, started, current)


def prepare(records: list[tuple[pathlib.Path, dict[str, Any]]], now: float) -> dict[pathlib.Path, Capture]:
    candidates = []
    pending = {}
    for path, record in records:
        with contextlib.suppress(OSError, ValueError, OverflowError):
            prior, current = _prepare_record(path, record, now)
            if prior is not None:
                pending[path] = prior
            elif current is not None:
                candidates.append((path, record, record["lane"], current))
    reviews = None
    with contextlib.suppress(OSError):
        reviews = lane_review_rounds.collect_sessions(state_paths.state_dir(), {row[2] for row in candidates}, None).reviews
    for path, record, lane, (generation, at, report, started, entries) in candidates:
        wi_count = None
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError, yaml.YAMLError):
            copy = dict(record)
            wis = lane_records.allocation(copy)["lane_wis"]
            if "wis" in copy:
                wi_count = len(wis)
        timeline = lane_timeline.collect(
            {"lane": lane, "record_path": path, "lane_started_at": started},
            path,
            now,
            entries,
            review_sessions=reviews.get(lane, []) if reviews is not None else None,
        )
        metrics = Metrics(
            now, started, wi_count, timeline["verification_runs"], timeline["verification_failures"], timeline["review_count"]
        )
        pending[path] = Capture(generation, _key(report), at, metrics)
    return pending


def stage(record: pathlib.Path, capture: Capture | None) -> pathlib.Path | None:
    if capture is None:
        return None
    staged, retry, receipt = _staged(capture.report_key), _retry(record), _receipt(capture.report_key)
    if staged.parent.is_symlink() or any(path.is_symlink() for path in (staged, retry, receipt)):
        raise ValueError("回収済みレーンの集計を正規の保存先へ書けない")
    text = json.dumps(dataclasses.asdict(capture), allow_nan=False) + "\n"
    for path in (staged, retry):
        if _read(path) != capture:
            atomic_file.atomic_write(path, text)
    return receipt


def _retired_capture(key: str) -> Capture | None:
    staged = _read(_staged(key))
    if staged is None or staged.report_key != key:
        return None
    receipt = _receipt(key)
    if receipt.parent.is_symlink() or not receipt.is_file() or receipt.is_symlink():
        return None
    with contextlib.suppress(OSError, ValueError, OverflowError):
        record = json.loads(receipt.read_text(encoding="utf-8"))
        if isinstance(record, dict) and any(staged.generation == item.generation for item in _deliveries(record)):
            return staged
    return None


def _archived(key: str) -> Capture | None:
    stored = _read(_directory() / key)
    return stored if stored is not None and stored.report_key == key else None


def _publish(key: str) -> None:
    if _archived(key) is None:
        if _retired_capture(key) is not None:
            try:
                _staged(key).replace(_directory() / key)
            except FileNotFoundError:
                if _archived(key) is None:
                    raise
        elif _archived(key) is None:
            raise ValueError("同じ登録の回収済みの証跡を確認できない")
    _receipt(key).unlink(missing_ok=True)


def complete(record: pathlib.Path, capture: Capture | None) -> None:
    if capture is not None:
        _publish(capture.report_key)
        _retry(record).unlink(missing_ok=True)


def prune(now: float) -> None:
    directory = _directory()
    if directory.is_symlink():
        return
    with contextlib.suppress(OSError):
        for path in directory.iterdir():
            if path.is_symlink():
                continue
            if path.name.startswith("receipt-") and _KEY.fullmatch(key := path.name.removeprefix("receipt-")):
                backup = _retired_capture(key)
                if backup is not None and _fresh(backup, now):
                    with contextlib.suppress(OSError, ValueError):
                        _publish(key)
                    continue
            name = re.sub(r"^(?:pending|retry|receipt)-", "", path.name)
            if _KEY.fullmatch(name):
                with contextlib.suppress(OSError):
                    if path.stat().st_mtime <= now - RETENTION_SECONDS:
                        path.unlink()
