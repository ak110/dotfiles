from __future__ import annotations

import datetime
import pathlib
from typing import Any, NamedTuple

from agent_toolkit._common import agy_records, record_rows


def read_record(path: pathlib.Path) -> tuple[list[dict[str, Any]], bool]:
    skipped: list[record_rows.Skipped] = []
    try:
        with path.open("rb") as stream:
            entries = [row.entry for row in record_rows.rows(stream, skipped=skipped)]
    except OSError:
        return [], False
    return entries, not record_rows.lost(skipped)


class RecordModels(NamedTuple):
    names: list[str] | None


def usage_models(entries: list[dict[str, Any]]) -> set[str] | None:
    models: set[str] = set()
    for entry in entries:
        body = entry.get("step_update", entry)
        if not isinstance(body, dict) or body.get("type", body.get("step_type")) not in ("agent_response", "PLANNER_RESPONSE"):
            continue
        model = agy_records.response_model(entry)
        stamp = agy_records.recorded_at(entry)
        usage = body.get("usage", body)
        if (
            model is None
            or not model.startswith("gemini-")
            or not isinstance(usage, dict)
            or not all(type(usage.get(key)) is int and usage[key] >= 0 for key in ("input_tokens", "output_tokens"))
            or type(usage.get("cache_read_tokens", 0)) is not int
            or usage.get("cache_read_tokens", 0) < 0
            or not isinstance(stamp, str)
        ):
            return None
        try:
            datetime.datetime.fromisoformat(stamp)
        except ValueError:
            return None
        models.add(model)
    return models


def record_models(path: pathlib.Path) -> RecordModels | None:
    entries, complete = read_record(path)
    if not complete:
        return RecordModels([]) if entries else None
    models = usage_models(entries)
    return RecordModels(None if models is None else sorted(models))
