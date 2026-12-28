from __future__ import annotations

import datetime
import os
import pathlib
import time
import tomllib
import typing

from agent_toolkit._common.rejection import Check

_DAY_MINUTES = 24 * 60


class Settings(typing.NamedTuple):
    slots: tuple[datetime.time, ...]
    cutoff_minutes: int
    guide: str
    source: str
    target: str
    branch: str

    def last_cutoff(self, now: float) -> tuple[float, float]:
        day = time.localtime(now)
        lead = self.cutoff_minutes * 60
        candidates = (
            time.mktime((day.tm_year, day.tm_mon, day.tm_mday + offset, slot.hour, slot.minute, 0, 0, 0, -1))
            for offset in (-1, 0, 1)
            for slot in self.slots
        )
        latest = max(slot for slot in candidates if slot - lead <= now)
        return latest - lead, latest


def settings(repo: pathlib.Path) -> Settings | None:
    if "pyproject.toml" not in os.listdir(repo):
        return None
    path = repo / "pyproject.toml"
    tables = tomllib.loads(path.read_text(encoding="utf-8"))
    table = tables.get("tool", {}).get("agent-toolkit", {}).get("scheduled-release")
    if table is None:
        return None
    slots, minutes = table.get("slots"), table.get("cutoff-minutes")
    texts = [table.get(name) for name in ("guide", "source", "target", "branch")]
    if (
        not isinstance(slots, list)
        or not slots
        or not all(isinstance(slot, datetime.time) for slot in slots)
        or type(minutes) is not int
        or not 0 <= minutes <= _DAY_MINUTES
        or not all(isinstance(text, str) and text for text in texts)
    ):
        raise ValueError(
            Check.MISTAKE.explain(
                f"{path}の[tool.agent-toolkit.scheduled-release]には、slots（便の時刻の配列。例: [08:00:00]）、"
                "cutoff-minutes（便の何分前に締め切るか。0から1440）、guide（手順書のパス）、source（候補を選ぶブランチ）、"
                "target（リリース先のブランチ）、branch（便のブランチ名。日時はstrftimeの書式）が要る"
            )
        )
    return Settings(tuple(slots), minutes, *texts)
